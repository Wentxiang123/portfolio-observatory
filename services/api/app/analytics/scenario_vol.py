"""A5 multi-asset scenario simulation & 250-valid-trading-day volatility percentile engine.

Strict guarantees:
- Multi-asset scenario runs mutually exclusively in `'actual'` OR `'lookthrough'` mode.
- Every unit of portfolio principal belongs to exactly ONE disjoint bucket and is shocked at
  most once (`single_shock_per_principal=True`); cash is untouched by default.
- 250-valid-trading-day volatility background is strictly read-only, lists exact window and
  sample size, and when sample size is insufficient returns facts only with zero buy/sell hints.
"""
from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP, localcontext
import math
from typing import Any

from fastapi import HTTPException
from sqlalchemy import select

from .. import daily_pnl_repo, db, manual_holdings, pnl_calendar, portfolio_insights
from . import lookthrough as lt_mod, price_evidence as pe
from .schemas import (
    MultiAssetScenarioRequest,
    MultiAssetScenarioResponse,
    ScenarioBucketResult,
    VolatilityResponse,
    VolatilitySeriesItem,
)
from .snapshot import run_readonly_analytics_session

MIN_SHOCK_PCT = Decimal('-100')
MAX_SHOCK_PCT = Decimal('500')
ROLLING_VOL_WINDOW = 20
DEFAULT_VOL_WINDOW_DAYS = 250
MIN_PERCENTILE_SAMPLES = 60


def _fmt_dec(val: Decimal | None, places: int | None = None) -> str | None:
    if val is None:
        return None
    if places is not None:
        q = Decimal('1').scaleb(-places)
        val = val.quantize(q, rounding=ROUND_HALF_UP)
    if val == 0:
        return '0'
    return format(val.normalize(), 'f')


def _parse_shock_pct(raw: str) -> Decimal:
    try:
        d = Decimal(str(raw).strip())
    except InvalidOperation as exc:
        raise HTTPException(status_code=422, detail=f'涨跌幅格式无效：{raw!r}') from exc
    if not d.is_finite() or d < MIN_SHOCK_PCT or d > MAX_SHOCK_PCT:
        raise HTTPException(
            status_code=422,
            detail=f'涨跌幅百分比必须位于 [{MIN_SHOCK_PCT}%, +{MAX_SHOCK_PCT}%]，收到：{raw!r}',
        )
    return d


def compute_multi_asset_scenario(
    owner: str,
    body: MultiAssetScenarioRequest,
) -> MultiAssetScenarioResponse:
    """Compute multi-asset shock impact strictly read-only, shocking each principal slice at most once."""
    cur = body.currency.upper()
    shock_map: dict[str, Decimal] = {}
    for item in body.shocks:
        k = lt_mod.normalize_instrument_key(item.target_key)
        if k in shock_map:
            raise HTTPException(status_code=422, detail=f'情景模拟包含重复冲击目标：{k}（同一本金不可重复冲击）。')
        shock_map[k] = _parse_shock_pct(item.shock_pct)

    def _run(session) -> MultiAssetScenarioResponse:
        h_res = lt_mod.resolve_holdings_for_as_of(session, owner, currency=cur, as_of=body.as_of)
        holdings = h_res.holdings
        cash = h_res.cash
        warnings: list[str] = list(h_res.warnings)
        as_of_str = body.as_of.isoformat() if body.as_of else h_res.holdings_as_of

        if not h_res.available:
            return MultiAssetScenarioResponse(
                currency=cur,
                mode=body.mode,
                as_of=as_of_str,
                holdings_as_of=h_res.holdings_as_of,
                holdings_source=h_res.holdings_source,
                historical_holdings_available=False,
                historical_holdings_reason=h_res.reason,
                cash_untouched=True,
                principal_conservation_ok=True,
                base_valued_market_value='0',
                base_cash='0',
                base_total_with_cash='0',
                total_delta='0',
                post_valued_market_value='0',
                post_total_with_cash='0',
                portfolio_impact_pct=None,
                total_with_cash_impact_pct=None,
                buckets=[],
                unmatched_shock_keys=sorted(shock_map.keys()),
                warnings=warnings,
            )

        buckets_raw: list[tuple[str, str, str, str, Decimal]] = []  # (key, sym, label, kind, base_val)

        if body.mode == 'actual':
            for h in holdings:
                if h.get('known_value') is None:
                    continue
                val = Decimal(str(h['known_value']))
                if val <= 0:
                    continue
                hk = lt_mod.normalize_instrument_key(h['key'])
                hsym = str(h.get('symbol') or lt_mod.extract_symbol_from_key(hk)).upper()
                buckets_raw.append((hk, hsym, hsym, 'holding', val))
            base_valued = sum((b[4] for b in buckets_raw), Decimal(0))
        else:
            lt = lt_mod.resolve_lookthrough_for_holdings(
                session,
                owner,
                currency=cur,
                holdings=holdings,
                cash=cash,
                as_of=body.as_of,
                holdings_as_of=h_res.holdings_as_of,
                holdings_source=h_res.holdings_source,
                historical_holdings_available=h_res.available,
                historical_holdings_reason=h_res.reason,
                extra_warnings=h_res.warnings,
            )
            as_of_str = lt.as_of
            warnings = list(lt.warnings)
            expanded_aliases: set[str] = set()
            for epk in lt.expanded_parent_keys:
                expanded_aliases.update(lt_mod._candidate_parent_keys(epk))
            # Reject shocks targeting an already-expanded parent in lookthrough mode so principal cannot be double-shocked!
            bad_parents = sorted(k for k in shock_map if k in expanded_aliases)
            if bad_parents:
                raise HTTPException(
                    status_code=422,
                    detail=(
                        f'穿透口径下目标 {", ".join(bad_parents)} 已按底层成分拆解，'
                        '请仅对穿透后的叶节点/底层暴露施加冲击，避免同一份本金被重复冲击。'
                    ),
                )
            for exp in lt.exposures:
                v = Decimal(exp.total_value)
                if v <= 0:
                    continue
                lbl = f'{exp.symbol}（{exp.name}）' if exp.name and exp.name != exp.symbol else exp.symbol
                buckets_raw.append((exp.key, exp.symbol, lbl, 'exposure', v))
            # Aggregate undisclosed slices per parent_key into explicit disjoint buckets
            undis_by_parent: dict[str, tuple[str, Decimal]] = {}
            for u in lt.undisclosed_items:
                uv = Decimal(u.undisclosed_value)
                if uv <= 0:
                    continue
                prev_sym, prev_v = undis_by_parent.get(u.parent_key, (u.parent_symbol, Decimal(0)))
                undis_by_parent[u.parent_key] = (prev_sym, prev_v + uv)
            for pk, (psym, pv) in sorted(undis_by_parent.items()):
                buckets_raw.append((f'undisclosed:{pk}', psym, f'{psym} 未披露份额', 'undisclosed', pv))
            base_valued = Decimal(lt.valued_market_value)

        with localcontext() as ctx:
            ctx.prec = 64
            base_total_with_cash = base_valued + cash
            matched_keys: set[str] = set()
            results: list[ScenarioBucketResult] = []
            total_delta = Decimal(0)

            for bkey, bsym, blabel, bkind, bval in buckets_raw:
                shock_pct = None
                matched_k = None
                for cand in lt_mod._candidate_parent_keys(bkey):
                    if cand in shock_map and (cand == bkey or ':' in cand or bkind in {'holding', 'exposure'}):
                        shock_pct = shock_map[cand]
                        matched_k = cand
                        break
                if shock_pct is None and bsym in shock_map and bkind in {'holding', 'exposure'}:
                    shock_pct = shock_map[bsym]
                    matched_k = bsym
                if matched_k is not None:
                    matched_keys.add(matched_k)

                if shock_pct is not None:
                    delta = bval * (shock_pct / Decimal('100'))
                    post_v = bval + delta
                    total_delta += delta
                    results.append(
                        ScenarioBucketResult(
                            target_key=bkey,
                            symbol=bsym,
                            label=blabel,
                            bucket_kind=bkind,  # type: ignore[arg-type]
                            base_value=_fmt_dec(bval, 4) or '0',
                            shock_pct=_fmt_dec(shock_pct, 4) or '0',
                            delta=_fmt_dec(delta, 4) or '0',
                            post_value=_fmt_dec(post_v, 4) or '0',
                            shocked=True,
                        )
                    )
                else:
                    results.append(
                        ScenarioBucketResult(
                            target_key=bkey,
                            symbol=bsym,
                            label=blabel,
                            bucket_kind=bkind,  # type: ignore[arg-type]
                            base_value=_fmt_dec(bval, 4) or '0',
                            shock_pct='0',
                            delta='0',
                            post_value=_fmt_dec(bval, 4) or '0',
                            shocked=False,
                        )
                    )

            cash_untouched = True
            if cash != 0:
                results.append(
                    ScenarioBucketResult(
                        target_key=f'cash:{cur}',
                        symbol=cur,
                        label=f'{cur} 现金（默认不动）',
                        bucket_kind='cash',
                        base_value=_fmt_dec(cash, 4) or '0',
                        shock_pct='0',
                        delta='0',
                        post_value=_fmt_dec(cash, 4) or '0',
                        shocked=False,
                    )
                )

            buckets_sum = sum((b[4] for b in buckets_raw), Decimal(0))
            principal_conserved = abs((buckets_sum + cash) - base_total_with_cash) <= Decimal('0.01')
            post_valued = base_valued + total_delta
            post_total = base_total_with_cash + total_delta
            port_impact = (total_delta / base_valued) if base_valued > 0 else None
            tot_impact = (total_delta / base_total_with_cash) if base_total_with_cash > 0 else None
            unmatched = sorted(k for k in shock_map if k not in matched_keys)
            if unmatched:
                warnings.append(f'以下冲击目标未在当前 {body.mode} 口径持仓中命中：{", ".join(unmatched)}。')

        return MultiAssetScenarioResponse(
            currency=cur,
            mode=body.mode,
            as_of=as_of_str,
            holdings_as_of=h_res.holdings_as_of,
            holdings_source=h_res.holdings_source,
            historical_holdings_available=True,
            historical_holdings_reason=None,
            cash_untouched=cash_untouched,
            principal_conservation_ok=principal_conserved,
            base_valued_market_value=_fmt_dec(base_valued, 4) or '0',
            base_cash=_fmt_dec(cash, 4) or '0',
            base_total_with_cash=_fmt_dec(base_total_with_cash, 4) or '0',
            total_delta=_fmt_dec(total_delta, 4) or '0',
            post_valued_market_value=_fmt_dec(post_valued, 4) or '0',
            post_total_with_cash=_fmt_dec(post_total, 4) or '0',
            portfolio_impact_pct=_fmt_dec(port_impact, 6),
            total_with_cash_impact_pct=_fmt_dec(tot_impact, 6),
            buckets=results,
            unmatched_shock_keys=unmatched,
            warnings=warnings,
        )

    return run_readonly_analytics_session(owner, _run)


def _sample_std_annualized(returns: list[float]) -> float | None:
    n = len(returns)
    if n < 2:
        return None
    mean = sum(returns) / n
    var = sum((r - mean) ** 2 for r in returns) / (n - 1)
    if var < 0:
        var = 0.0
    return math.sqrt(var) * math.sqrt(252.0)


def _compute_vol_series_item(
    *,
    key: str,
    label: str,
    series_kind: str,
    market: str | None,
    price_basis: str | None,
    dated_returns: list[tuple[date, float]],
    window_days: int = DEFAULT_VOL_WINDOW_DAYS,
    rolling_window: int = ROLLING_VOL_WINDOW,
    min_required: int = MIN_PERCENTILE_SAMPLES,
) -> VolatilitySeriesItem:
    # Keep at most the latest `window_days` valid trading-day returns
    sliced = dated_returns[-window_days:]
    n = len(sliced)
    if n == 0:
        return VolatilitySeriesItem(
            key=key,
            label=label,
            series_kind=series_kind,  # type: ignore[arg-type]
            market=market,
            price_basis=price_basis,
            window_trading_days=window_days,
            rolling_window_days=rolling_window,
            min_required_samples=min_required,
            sample_size=0,
            sufficient_sample=False,
            status_note=f'过去 {window_days} 个有效交易日内暂无可用收益率样本（0/{min_required}）。',
        )

    rets = [r for _, r in sliced]
    win_start = sliced[0][0].isoformat()
    as_of_d = sliced[-1][0].isoformat()
    full_vol = _sample_std_annualized(rets) if n >= rolling_window else None

    rolling_vols: list[float] = []
    if n >= rolling_window:
        for i in range(rolling_window, n + 1):
            v = _sample_std_annualized(rets[i - rolling_window : i])
            if v is not None:
                rolling_vols.append(v)

    curr_vol = rolling_vols[-1] if rolling_vols else None
    sufficient = n >= min_required and len(rolling_vols) >= (min_required - rolling_window + 1)

    pct_str: str | None = None
    min_s: str | None = None
    med_s: str | None = None
    max_s: str | None = None
    if sufficient and curr_vol is not None and rolling_vols:
        sv = sorted(rolling_vols)
        min_s = _fmt_dec(Decimal(str(sv[0])), 6)
        max_s = _fmt_dec(Decimal(str(sv[-1])), 6)
        m_idx = len(sv) // 2
        med_v = sv[m_idx] if len(sv) % 2 == 1 else (sv[m_idx - 1] + sv[m_idx]) / 2.0
        med_s = _fmt_dec(Decimal(str(med_v)), 6)
        le_cnt = sum(1 for v in sv if v <= curr_vol + 1e-12)
        pct = Decimal(le_cnt) * Decimal('100') / Decimal(len(sv))
        pct_str = _fmt_dec(pct, 2)
        note = f'窗口 {win_start} ~ {as_of_d}，有效样本 {n} 天（滚动 {rolling_window} 日观测 {len(rolling_vols)} 组）。'
    else:
        note = f'有效样本 {n}/{min_required} 天（窗口 {win_start} ~ {as_of_d}），样本不足仅展示已有事实，不计算 250 日分位。'

    return VolatilitySeriesItem(
        key=key,
        label=label,
        series_kind=series_kind,  # type: ignore[arg-type]
        market=market,
        price_basis=price_basis,
        window_trading_days=window_days,
        rolling_window_days=rolling_window,
        min_required_samples=min_required,
        sample_size=n,
        rolling_sample_count=len(rolling_vols),
        sufficient_sample=sufficient,
        as_of_date=as_of_d,
        window_start_date=win_start,
        current_vol_20d=_fmt_dec(Decimal(str(curr_vol)), 6) if curr_vol is not None else None,
        full_window_vol=_fmt_dec(Decimal(str(full_vol)), 6) if full_vol is not None else None,
        min_vol_20d=min_s,
        median_vol_20d=med_s,
        max_vol_20d=max_s,
        percentile_250d=pct_str,
        status_note=note,
    )


def compute_volatility_context(
    owner: str,
    *,
    currency: str,
    as_of: date | None = None,
    window_days: int = DEFAULT_VOL_WINDOW_DAYS,
) -> VolatilityResponse:
    """Compute past-250-valid-trading-day volatility & percentile strictly read-only (zero writes/network)."""
    cur = currency.upper()
    end_d = as_of or pnl_calendar.bj_today()
    # Look back 420 calendar days to capture at least 250 valid trading days across weekends/holidays
    lookback_start = end_d - timedelta(days=int(window_days * 1.7) + 20)

    def _run(session) -> VolatilityResponse:
        from .. import main as app_main

        tok = db.request_owner.set(owner)
        try:
            snap = app_main.portfolio_snapshot(session)
            hv = manual_holdings.build_holding_view(session, snap)
            ins = portfolio_insights.build_portfolio_insights(hv)
        finally:
            db.request_owner.reset(tok)

        # 1. Portfolio daily return series from daily_pnl_repo
        read_source = daily_pnl_repo.resolve_daily_pnl_read_source(session, owner)
        _src_used, day_docs = daily_pnl_repo.load_daily_pnl_range(
            session,
            owner,
            cur,
            lookback_start,
            end_d,
            source=read_source,
        )
        port_rets: list[tuple[date, float]] = []
        for iso_day, doc in sorted(day_docs.items()):
            if not isinstance(doc, dict):
                continue
            st = str(doc.get('status') or '').lower()
            if st in {'missing', 'empty', 'future', ''} or int(doc.get('missing_count') or 0) > 0:
                continue
            try:
                d_open = Decimal(str(doc.get('opening_total')))
                d_flow = Decimal(str(doc.get('net_flow') or '0'))
                d_pnl = Decimal(str(doc.get('net_pnl')))
            except (InvalidOperation, TypeError):
                continue
            denom = d_open + (d_flow * Decimal('0.5'))
            if denom <= 0:
                continue
            r_val = float(d_pnl / denom)
            if math.isfinite(r_val) and r_val > -1.0:
                port_rets.append((date.fromisoformat(iso_day), r_val))

        portfolio_item = _compute_vol_series_item(
            key=f'portfolio:{cur}',
            label=f'{cur} 全组合日结净值',
            series_kind='portfolio',
            market=None,
            price_basis='daily_close_net_pnl',
            dated_returns=port_rets,
            window_days=window_days,
        )

        # 2. Per-held-asset volatility from cached `historical_price_bars` (consistent price_basis!)
        cur_obj = next((c for c in (ins.get('currencies') or []) if c.get('currency') == cur), None)
        holdings = list(cur_obj.get('assets') or []) if cur_obj else []
        asset_items: list[VolatilitySeriesItem] = []

        for h in holdings:
            if h.get('known_value') is None or Decimal(str(h['known_value'])) <= 0:
                continue
            h_key = lt_mod.normalize_instrument_key(h['key'])
            h_sym = str(h.get('symbol') or lt_mod.extract_symbol_from_key(h_key)).upper()
            msym = str(h.get('market_symbol') or h_sym).strip().upper()
            atype = str(h.get('asset_type') or 'stock').lower()
            mkt = pe.normalize_market_code(h.get('market'), cur, atype)

            bars = list(
                session.scalars(
                    select(db.HistoricalPriceBar)
                    .where(
                        db.HistoricalPriceBar.market == mkt,
                        db.HistoricalPriceBar.symbol == msym,
                        db.HistoricalPriceBar.trading_date >= lookback_start,
                        db.HistoricalPriceBar.trading_date <= end_d,
                    )
                    .order_by(
                        db.HistoricalPriceBar.trading_date.asc(),
                        db.HistoricalPriceBar.is_official.desc(),
                        db.HistoricalPriceBar.version.desc(),
                    )
                ).all()
            )
            # Pick best bar per trading_date and group by dominant consistent price_basis
            best_by_td: dict[date, db.HistoricalPriceBar] = {}
            for b in bars:
                if b.trading_date not in best_by_td and b.close_price > 0:
                    best_by_td[b.trading_date] = b

            basis_counts: dict[str, int] = {}
            for b in best_by_td.values():
                basis_counts[b.price_basis] = basis_counts.get(b.price_basis, 0) + 1
            dom_basis = max(basis_counts.items(), key=lambda kv: kv[1])[0] if basis_counts else None

            consistent_bars = [
                (td, float(b.close_price))
                for td, b in sorted(best_by_td.items())
                if dom_basis is not None and b.price_basis == dom_basis
            ]
            a_rets: list[tuple[date, float]] = []
            for idx in range(1, len(consistent_bars)):
                prev_px = consistent_bars[idx - 1][1]
                cur_td, cur_px = consistent_bars[idx]
                if prev_px > 0 and cur_px > 0:
                    a_rets.append((cur_td, (cur_px - prev_px) / prev_px))

            asset_items.append(
                _compute_vol_series_item(
                    key=h_key,
                    label=h_sym,
                    series_kind='asset',
                    market=mkt,
                    price_basis=dom_basis,
                    dated_returns=a_rets,
                    window_days=window_days,
                )
            )

        warnings: list[str] = []
        if not portfolio_item.sufficient_sample and all(not a.sufficient_sample for a in asset_items):
            warnings.append(
                f'当前有效交易日样本不足 {MIN_PERCENTILE_SAMPLES} 天，暂不生成 250 日波动分位，仅列出已有统计事实。'
            )

        any_data = portfolio_item.sample_size > 0 or any(a.sample_size > 0 for a in asset_items)
        any_sufficient = portfolio_item.sufficient_sample or any(a.sufficient_sample for a in asset_items)
        status = 'unavailable' if not any_data else ('complete' if any_sufficient else 'partial')

        return VolatilityResponse(
            currency=cur,
            as_of=end_d.isoformat(),
            window_trading_days=window_days,
            min_required_samples=MIN_PERCENTILE_SAMPLES,
            status=status,
            portfolio_series=portfolio_item,
            asset_series=asset_items,
            warnings=warnings,
        )

    return run_readonly_analytics_session(owner, _run)
