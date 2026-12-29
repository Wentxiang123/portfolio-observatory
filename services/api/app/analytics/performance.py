"""A3 attribution (original & display currency), TWR, MWR/XIRR, drawdown, benchmark & risk engine.

Strict guarantees:
- All money & rate calculations use exact `Decimal` (rounding only at display projection, recording
  `rounding_diff` explicitly).
- Cross-currency attribution uses `valuation_core.compute_cross_currency_pnl_components` day-by-day,
  converting each external flow on its own date and splitting local price/dividend/tax/other fees
  within `local_net_in_display` + `fx_pnl`.
- Deterministic asset/market rankings are withheld whenever residual exceeds currency tolerance.
- TWR stops chaining on broken chain or non-positive denominator; labels Modified Dietz assumptions
  whenever external flows occur on daily-close data.
- XIRR verifies sign change, Descartes multi-root risk, convergence, and residual; compares
  same-period MWR against TWR strictly as a capital-timing observation.
- Risk metrics (volatility, Sharpe, Sortino, Beta, correlation) are gated by `min_required_samples=20`
  and disclose sample size, frequency, annualization factor, and risk-free rate.
"""
from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP, localcontext
import math
from typing import Any

from .. import fx as fx_mod, market_sessions, valuation_core as vc
from . import price_evidence as pe
from .schemas import (
    AttributionData,
    BenchmarkCode,
    BenchmarkComparison,
    ContributionItem,
    DisplayCurrencyAttribution,
    DrawdownSummary,
    EvidenceRef,
    PerformanceData,
    RiskMetricsSummary,
)
from .snapshot import AnalyticsSnapshot, FrozenAssetDayContrib, run_readonly_analytics_session

MIN_RISK_SAMPLES = 20
ANNUALIZATION_FACTOR = 252
RISK_FREE_RATE = Decimal('0')

BENCHMARK_CATALOG: dict[BenchmarkCode, dict[str, str]] = {
    'SP500': {
        'name': '标普 500 指数',
        'market': 'US',
        'symbol': '^GSPC',
        'currency': 'USD',
        'return_basis': 'price_return',
        'disclosure': '价格指数口径（不含股息再投资），与含息组合的收益差额不可直接解释为选股能力。',
    },
    'QQQ': {
        'name': '纳斯达克 100 ETF (QQQ)',
        'market': 'US',
        'symbol': 'QQQ',
        'currency': 'USD',
        'return_basis': 'price_only_etf',
        'disclosure': '基于未复权收盘价（不含分红再投资），与含息组合的收益差额不可直接解释为选股能力。',
    },
    'CSI300': {
        'name': '沪深 300 指数',
        'market': 'CN_SH',
        'symbol': '000300.SS',
        'currency': 'CNY',
        'return_basis': 'price_return',
        'disclosure': '价格指数口径（不含股息再投资），与含息组合的收益差额不可直接解释为选股能力。',
    },
}


def _d(raw: Any) -> Decimal | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, Decimal):
        return raw if raw.is_finite() else None
    text = str(raw).strip()
    if not text:
        return None
    try:
        val = Decimal(text)
    except InvalidOperation:
        return None
    return val if val.is_finite() else None


def _fmt_dec(val: Decimal | None) -> str | None:
    if val is None:
        return None
    if val == 0:
        return '0'
    return format(val.normalize(), 'f')


def _fmt_ratio(val: Decimal | None, places: int = 6) -> str | None:
    if val is None:
        return None
    if val == 0:
        return '0'
    q = Decimal('1').scaleb(-places)
    out = val.quantize(q, rounding=ROUND_HALF_UP)
    return '0' if out == 0 else format(out.normalize(), 'f')


def _fmt_display_round(val: Decimal, places: int = 2) -> Decimal:
    q = Decimal('1').scaleb(-places)
    return val.quantize(q, rounding=ROUND_HALF_UP)


def _currency_tol(currency: str) -> Decimal:
    cur = currency.strip().upper()
    if cur == 'JPY':
        return Decimal('1')
    if cur in {'USD', 'CNY', 'HKD', 'MYR', 'EUR', 'GBP', 'SGD', 'USDT', 'USDC'}:
        return Decimal('0.02')
    return Decimal('0.01')


# ---------------------------------------------------------------------------
# 1. Enriched Attribution (Asset / Market / Cash / Residual + Display Currency)
# ---------------------------------------------------------------------------

def _load_daily_fx_rates_readonly(
    owner: str,
    currency: str,
    display_currency: str,
    iso_days: list[str],
) -> tuple[dict[str, Decimal], list[str], int]:
    """Read verified historical FX rates for `(currency -> display_currency)` without network calls.

    Returns `(rate_by_iso_day, missing_dates, estimated_days)`.
    """
    src = currency.strip().upper()
    dst = display_currency.strip().upper()
    if src == dst:
        return {d: Decimal(1) for d in iso_days}, [], 0

    def _read(session):
        rate_map: dict[str, Decimal] = {}
        missing: list[str] = []
        est_days = 0
        # Include day before first day so day 1 has opening FX rate!
        all_days = list(iso_days)
        if iso_days:
            prev_first = (date.fromisoformat(iso_days[0]) - timedelta(days=1)).isoformat()
            if prev_first not in all_days:
                all_days.insert(0, prev_first)
        for iso in all_days:
            snap, _err = pe.get_verified_historical_fx(session, date.fromisoformat(iso), allow_fetch=False)
            if snap is None:
                if iso in iso_days:
                    missing.append(iso)
                continue
            r = fx_mod.cross_rate(src, dst, snap.get('rates') or {})
            if r is None or r <= 0:
                if iso in iso_days:
                    missing.append(iso)
                continue
            rate_map[iso] = r
            if iso in iso_days and snap.get('is_estimated'):
                est_days += 1
        return rate_map, missing, est_days

    return run_readonly_analytics_session(owner, _read)


def enrich_attribution_data(
    snap: AnalyticsSnapshot,
    base: AttributionData,
    *,
    reconciled: bool,
    full_range_computable: bool,
    display_currency: str | None = None,
) -> tuple[AttributionData, list[EvidenceRef]]:
    """Populate A3 asset/market/cash/residual contributions and optional display-currency split."""
    extra_evidence: list[EvidenceRef] = []
    tol = _currency_tol(snap.currency)

    dividends_opt = _d(base.dividends)
    standalone_fees_opt = _d(base.standalone_fees)
    withholding_tax_opt = _d(base.withholding_tax)
    has_complete_components = (
        dividends_opt is not None
        and standalone_fees_opt is not None
        and withholding_tax_opt is not None
    )
    dividends = dividends_opt or Decimal(0)
    standalone_fees = standalone_fees_opt or Decimal(0)
    other_fees_opt = (
        max(Decimal(0), standalone_fees_opt - withholding_tax_opt)
        if (standalone_fees_opt is not None and withholding_tax_opt is not None)
        else None
    )
    cash_contrib_opt = (
        dividends_opt - standalone_fees_opt
        if (dividends_opt is not None and standalone_fees_opt is not None)
        else None
    )
    cash_contrib = cash_contrib_opt or Decimal(0)
    net_pnl = _d(base.net_pnl)
    unattributed = _d(base.unattributed_pnl) or Decimal(0)
    reconcile_diff = _d(base.reconcile_diff) or Decimal(0)

    # Aggregate frozen per-asset & per-market contributions across the snapshot with per-day fee attribution & validation
    _VALID_FEE_BASES = frozenset({'excluded_ledger_cash_fee', 'embedded_trade_fee', 'mixed', 'zero_fee'})
    _VALID_VERSIONED_SOURCE_GRAN = frozenset({
        ('pnl_calendar', 'intraday_fine'),
        ('a2_daily_backfill', 'daily_close'),
    })
    asset_pnl_sum: dict[str, Decimal] = defaultdict(lambda: Decimal(0))
    asset_sep_fee_sum: dict[str, Decimal] = defaultdict(lambda: Decimal(0))
    asset_emb_fee_sum: dict[str, Decimal] = defaultdict(lambda: Decimal(0))
    asset_fee_amounts_known: dict[str, bool] = defaultdict(lambda: True)
    asset_fee_bases: dict[str, set[str]] = defaultdict(set)
    asset_meta: dict[str, tuple[str, str]] = {}
    market_pnl_sum: dict[str, Decimal] = defaultdict(lambda: Decimal(0))
    day_asset_net_sum: dict[str, Decimal] = {}
    has_missing_asset_pnl = False
    fee_attribution_status = 'verified'
    fee_block_reason: str | None = None
    daily_residual_mismatch_days: list[str] = []

    def _mark_fee_error(status_code: str, reason: str) -> None:
        nonlocal fee_attribution_status, fee_block_reason
        if fee_attribution_status == 'verified' or status_code == 'fee_allocation_mismatch':
            fee_attribution_status = status_code
            fee_block_reason = reason

    contribs_by_day = {d: items for d, items in snap.asset_contribs}

    if full_range_computable:
        for iso_day, doc in snap.days:
            if doc is None:
                continue
            items = contribs_by_day.get(iso_day, ())
            comps = doc.get('ledger_components') if isinstance(doc.get('ledger_components'), Mapping) else {}
            d_trade_fees = _d(comps.get('trade_fees'))
            d_div = _d(comps.get('dividends'))
            d_s_fee = _d(comps.get('standalone_fees'))
            d_unattr = _d(doc.get('unattributed_pnl')) or Decimal(0)
            d_net_pnl = _d(doc.get('net_pnl'))
            doc_gran = str(doc.get('granularity') or '').strip().lower()
            doc_src = str(doc.get('data_source') or '').strip().lower()
            doc_fav = doc.get('fee_attribution_version')

            # Strictly distinguish versioned records (including damaged ones!) from truly unversioned legacy records
            is_versioned_doc = (
                doc_fav is not None
                or any(
                    item.fee_attribution_version is not None
                    or item.fee_basis is not None
                    or item.embedded_cash_fee is not None
                    or item.separate_ledger_cash_fee is not None
                    for item in items
                )
            )

            day_net_asset_total = Decimal(0)
            day_sep_total = Decimal(0)
            day_emb_total = Decimal(0)
            day_missing_pnl = False

            if is_versioned_doc:
                day_valid = True
                day_seen_evidence_keys: dict[str, str] = {}
                if doc_fav != 1:
                    day_valid = False
                    _mark_fee_error('fee_basis_unknown', f'日期 {iso_day} 费用归属版本不受支持（version={doc_fav}），禁止生成确定性排名。')
                elif (doc_src, doc_gran) not in _VALID_VERSIONED_SOURCE_GRAN:
                    day_valid = False
                    _mark_fee_error(
                        'fee_basis_unknown',
                        f'日期 {iso_day} 日结来源与粒度组合不受支持（source={doc_src or "unknown"}, granularity={doc_gran or "unknown"}），禁止生成确定性排名。',
                    )
                elif d_trade_fees is None:
                    day_valid = False
                    _mark_fee_error('fee_basis_unknown', f'日期 {iso_day} 缺少当日成交费用台账（trade_fees），禁止生成确定性排名。')

                for item in items:
                    p = _d(item.pnl)
                    if p is None:
                        has_missing_asset_pnl = True
                        day_missing_pnl = True
                        continue
                    sep_opt = _d(item.separate_ledger_cash_fee)
                    emb_opt = _d(item.embedded_cash_fee)
                    fb = item.fee_basis
                    if (
                        item.fee_attribution_version != 1
                        or fb not in _VALID_FEE_BASES
                        or sep_opt is None
                        or emb_opt is None
                        or sep_opt < 0
                        or emb_opt < 0
                    ):
                        day_valid = False
                        asset_fee_amounts_known[item.asset_key] = False
                        _mark_fee_error('fee_allocation_mismatch', f'日期 {iso_day} 标的 {item.symbol} 费用归属元数据残缺或非法（fee_allocation_mismatch），禁止生成确定性排名。')
                        net_c = p
                    else:
                        # Enforce strict consistency between fee_basis, amounts, and evidence keys
                        basis_ok = (
                            (fb == 'zero_fee' and emb_opt == 0 and sep_opt == 0)
                            or (fb == 'excluded_ledger_cash_fee' and sep_opt > 0 and emb_opt == 0 and len(item.fee_evidence_keys) > 0)
                            or (fb == 'embedded_trade_fee' and emb_opt > 0 and sep_opt == 0 and len(item.fee_evidence_keys) > 0)
                            or (fb == 'mixed' and emb_opt > 0 and sep_opt > 0 and len(item.fee_evidence_keys) > 0)
                        )
                        if not basis_ok:
                            day_valid = False
                            _mark_fee_error('fee_allocation_mismatch', f'日期 {iso_day} 标的 {item.symbol} 费用口径（{fb}）与金额/证据键矛盾（fee_allocation_mismatch），禁止生成确定性排名。')
                        # Guard against duplicate fee_evidence_keys reused across different assets on the same day
                        for ek in item.fee_evidence_keys:
                            prev_ak = day_seen_evidence_keys.get(ek)
                            if prev_ak is not None and prev_ak != item.asset_key:
                                day_valid = False
                                _mark_fee_error(
                                    'fee_allocation_mismatch',
                                    f'日期 {iso_day} 存在不同标的重复使用同一费用证据键（{ek}），禁止生成确定性排名。',
                                )
                            else:
                                day_seen_evidence_keys[ek] = item.asset_key
                        net_c = p - sep_opt
                        asset_sep_fee_sum[item.asset_key] += sep_opt
                        asset_emb_fee_sum[item.asset_key] += emb_opt
                        asset_fee_bases[item.asset_key].add(fb)
                        day_sep_total += sep_opt
                        day_emb_total += emb_opt

                    asset_pnl_sum[item.asset_key] += net_c
                    asset_meta[item.asset_key] = (item.symbol, item.market)
                    market_pnl_sum[item.market] += net_c
                    day_net_asset_total += net_c

                if day_valid and not day_missing_pnl and d_trade_fees is not None:
                    if (doc_src, doc_gran) == ('a2_daily_backfill', 'daily_close'):
                        if day_sep_total != 0:
                            _mark_fee_error('fee_allocation_mismatch', f'日期 {iso_day} 回填日结出现非零外扣佣金（fee_allocation_mismatch），禁止生成确定性排名。')
                        elif abs(day_emb_total - d_trade_fees) > tol:
                            _mark_fee_error('fee_allocation_mismatch', f'日期 {iso_day} 回填日结内含佣金合计与当日成交费用台账不符（fee_allocation_mismatch），禁止生成确定性排名。')
                    elif (doc_src, doc_gran) == ('pnl_calendar', 'intraday_fine'):
                        if abs(day_sep_total - d_trade_fees) > tol:
                            _mark_fee_error('fee_allocation_mismatch', f'日期 {iso_day} 精细日结标的外扣佣金合计与当日成交费用台账不符（fee_allocation_mismatch），禁止生成确定性排名。')
            elif d_trade_fees is not None and d_trade_fees == 0:
                # Confirmed zero trade cash fees on this unversioned historical day
                for item in items:
                    p = _d(item.pnl)
                    if p is None:
                        has_missing_asset_pnl = True
                        day_missing_pnl = True
                        continue
                    asset_pnl_sum[item.asset_key] += p
                    asset_fee_bases[item.asset_key].add('zero_fee')
                    asset_meta[item.asset_key] = (item.symbol, item.market)
                    market_pnl_sum[item.market] += p
                    day_net_asset_total += p
            elif doc_src == 'a2_daily_backfill':
                # Unversioned historical backfill: fees already embedded in pnl, per-asset fee split unknown (NEVER fake '0'!)
                for item in items:
                    p = _d(item.pnl)
                    if p is None:
                        has_missing_asset_pnl = True
                        day_missing_pnl = True
                        continue
                    asset_fee_amounts_known[item.asset_key] = False
                    asset_pnl_sum[item.asset_key] += p
                    asset_fee_bases[item.asset_key].add('embedded_trade_fee')
                    asset_meta[item.asset_key] = (item.symbol, item.market)
                    market_pnl_sum[item.market] += p
                    day_net_asset_total += p
            else:
                # Historical day with non-zero or unknown trade_fees and no reliable fee_basis evidence -> degrade safely!
                _mark_fee_error('fee_basis_unknown', f'历史日结 {iso_day} 缺少费用归属口径证据（fee_basis_unknown），保留可核实净损益并阻断贡献排名。')
                for item in items:
                    p = _d(item.pnl)
                    if p is None:
                        has_missing_asset_pnl = True
                        day_missing_pnl = True
                        continue
                    asset_fee_amounts_known[item.asset_key] = False
                    asset_pnl_sum[item.asset_key] += p
                    asset_meta[item.asset_key] = (item.symbol, item.market)
                    market_pnl_sum[item.market] += p
                    day_net_asset_total += p

            day_asset_net_sum[iso_day] = day_net_asset_total

            # Per-day accounting identity check (prevents opposite-sign daily errors from cancelling!)
            if (
                not day_missing_pnl
                and d_net_pnl is not None
                and d_div is not None
                and d_s_fee is not None
                and fee_attribution_status == 'verified'
            ):
                day_accounted = day_net_asset_total + (d_div - d_s_fee) + d_unattr
                if abs(d_net_pnl - day_accounted) > tol:
                    daily_residual_mismatch_days.append(iso_day)

    total_asset_pnl = sum(asset_pnl_sum.values(), Decimal(0))
    accounted_total = total_asset_pnl + cash_contrib + unattributed
    ranking_residual = (net_pnl - accounted_total) if net_pnl is not None else None

    ranking_reliable = False
    ranking_blocked_reason: str | None = None
    if not full_range_computable or net_pnl is None:
        ranking_blocked_reason = '区间数据不完整或版本滞后，不生成确定性贡献排名。'
    elif not reconciled:
        ranking_blocked_reason = '区间对账未在容差内对平，禁止生成确定性排名。'
    elif not has_complete_components:
        ranking_blocked_reason = '区间内存在缺少账本分项明细（分红/费用/预扣税）的日期，现金贡献与其它费用留空，禁止生成确定性排名。'
    elif has_missing_asset_pnl:
        ranking_blocked_reason = '存在缺失单日损益的标的，禁止生成确定性排名。'
    elif fee_attribution_status != 'verified':
        ranking_blocked_reason = fee_block_reason or f'费用归属校验未通过（{fee_attribution_status}），禁止生成确定性排名。'
    elif daily_residual_mismatch_days:
        ranking_blocked_reason = f'日期 {", ".join(daily_residual_mismatch_days[:5])} 存在单日分项对账残差超差（不允许跨日正负抵销），禁止生成确定性排名。'
    elif ranking_residual is not None and abs(ranking_residual) > tol:
        ranking_blocked_reason = f'标的与现金分项加总残差（{_fmt_dec(ranking_residual)} {snap.currency}）超出容差，禁止生成确定性排名。'
    else:
        ranking_reliable = True

    by_asset: list[ContributionItem] = []
    by_market: list[ContributionItem] = []
    rounding_diff_str: str | None = None

    if full_range_computable and net_pnl is not None:
        # Build asset list (sorted deterministically only when ranking_reliable!)
        def _merged_fee_basis(akey: str) -> str | None:
            bs = asset_fee_bases.get(akey)
            if not bs:
                return None
            non_zero = bs - {'zero_fee'}
            if not non_zero:
                return 'zero_fee'
            if len(non_zero) == 1:
                return next(iter(non_zero))
            return 'mixed'

        asset_entries = [
            ContributionItem(
                key=akey,
                label=asset_meta[akey][0],
                market=asset_meta[akey][1],
                kind='asset',
                pnl=_fmt_dec(val) or '0',
                fee_basis=_merged_fee_basis(akey),
                embedded_cash_fee=(_fmt_dec(asset_emb_fee_sum[akey]) or '0') if asset_fee_amounts_known[akey] else None,
                separate_ledger_cash_fee=(_fmt_dec(asset_sep_fee_sum[akey]) or '0') if asset_fee_amounts_known[akey] else None,
                evidence_id=f'contrib:asset:{akey}',
            )
            for akey, val in (
                sorted(asset_pnl_sum.items(), key=lambda kv: (-abs(kv[1]), kv[0]))
                if ranking_reliable
                else sorted(asset_pnl_sum.items(), key=lambda kv: kv[0])
            )
        ]
        by_asset.extend(asset_entries)
        if has_complete_components and (cash_contrib != 0 or dividends != 0 or standalone_fees != 0):
            by_asset.append(
                ContributionItem(
                    key='cash:income_fees',
                    label=f'现金收入与费用 ({snap.currency})',
                    market='CASH',
                    kind='cash',
                    pnl=_fmt_dec(cash_contrib) or '0',
                    evidence_id=f'contrib:cash:{snap.currency}',
                )
            )
        if unattributed != 0:
            by_asset.append(
                ContributionItem(
                    key='unattributed',
                    label='未知归属',
                    market='UNKNOWN',
                    kind='unattributed',
                    pnl=_fmt_dec(unattributed) or '0',
                    evidence_id='contrib:unattributed',
                )
            )
        eff_residual = (ranking_residual or Decimal(0)) + reconcile_diff
        if eff_residual != 0:
            by_asset.append(
                ContributionItem(
                    key='residual',
                    label='对账残差',
                    market='RESIDUAL',
                    kind='residual',
                    pnl=_fmt_dec(eff_residual) or '0',
                    evidence_id='contrib:residual',
                )
            )

        # Market bucket summary
        market_entries = [
            ContributionItem(
                key=f'market:{mkt}',
                label=mkt,
                market=mkt,
                kind='market',
                pnl=_fmt_dec(val) or '0',
                evidence_id=f'contrib:market:{mkt}',
            )
            for mkt, val in (
                sorted(market_pnl_sum.items(), key=lambda kv: (-abs(kv[1]), kv[0]))
                if ranking_reliable
                else sorted(market_pnl_sum.items(), key=lambda kv: kv[0])
            )
        ]
        by_market.extend(market_entries)
        if has_complete_components and (cash_contrib != 0 or dividends != 0 or standalone_fees != 0):
            by_market.append(
                ContributionItem(
                    key='market:CASH',
                    label='现金收入与费用',
                    market='CASH',
                    kind='cash',
                    pnl=_fmt_dec(cash_contrib) or '0',
                    evidence_id=f'contrib:cash:{snap.currency}',
                )
            )
        if unattributed != 0:
            by_market.append(
                ContributionItem(
                    key='market:UNKNOWN',
                    label='未知归属',
                    market='UNKNOWN',
                    kind='unattributed',
                    pnl=_fmt_dec(unattributed) or '0',
                    evidence_id='contrib:unattributed',
                )
            )

        # Rounding difference between display-rounded sum and exact net_pnl
        rounded_sum = sum((_fmt_display_round(_d(it.pnl) or Decimal(0), 2) for it in by_asset), Decimal(0))
        rounded_total = _fmt_display_round(net_pnl, 2)
        rounding_diff_str = _fmt_dec(rounded_total - rounded_sum)

        for it in by_asset[:10]:
            if it.evidence_id:
                extra_evidence.append(
                    EvidenceRef(
                        id=it.evidence_id,
                        metric='contribution',
                        kind=f'contribution_{it.kind}',
                        amount=it.pnl,
                        note=it.label,
                    )
                )

    # Display-currency conversion (multi-flow per-day FX + local component split + FX PnL)
    display_conv: DisplayCurrencyAttribution | None = None
    if display_currency:
        dst = display_currency.strip().upper()
        iso_days = [d for d, _doc in snap.days]
        if not full_range_computable:
            display_conv = DisplayCurrencyAttribution(
                display_currency=dst,
                available=False,
                reason_code='base_attribution_incomplete',
            )
        elif has_missing_asset_pnl or fee_attribution_status != 'verified' or daily_residual_mismatch_days:
            dc_reason = (
                'missing_asset_pnl'
                if has_missing_asset_pnl
                else (fee_attribution_status if fee_attribution_status != 'verified' else 'daily_residual_mismatch')
            )
            display_conv = DisplayCurrencyAttribution(
                display_currency=dst,
                available=False,
                reason_code=dc_reason,
                flow_conversion_method='disabled',
                flow_conversion_warnings=[
                    fee_block_reason or '存在缺失单日标的损益、费用归属未核实或单日对账残差超差，显示币种分项折算不可用。'
                ],
                flow_conversion_note='存在缺失标的损益、费用归属未核实或单日残差超差，显示币种折算分项暂不可用。',
            )
        elif dst == snap.currency:
            display_conv = DisplayCurrencyAttribution(
                display_currency=dst,
                available=True,
                opening=base.opening,
                closing=base.closing,
                net_flow=base.net_flow,
                net_pnl=base.net_pnl,
                local_net_in_display=base.net_pnl,
                price_pnl=_fmt_dec(total_asset_pnl) or '0',
                dividends=base.dividends,
                withholding_tax=base.withholding_tax,
                other_fees=_fmt_dec(other_fees_opt) if has_complete_components else None,
                unattributed_pnl=base.unattributed_pnl,
                fx_pnl='0',
                reconcile_diff=base.reconcile_diff,
                rounding_diff=rounding_diff_str,
                fx_estimated_days=0,
                fx_missing_dates=[],
                flow_conversion_method='same_currency',
                flow_conversion_estimated=False,
                evidenced_flow_count=0,
                estimated_flow_days=0,
                legacy_net_flow_days=0,
                unverifiable_flow_dates=[],
                flow_conversion_warnings=[],
                flow_conversion_note='显示币种与原币一致，无汇兑损益（标的净贡献已含成交佣金）。',
            )
        else:
            rate_map, missing_fx_days, est_days = _load_daily_fx_rates_readonly(
                snap.owner_id, snap.currency, dst, iso_days
            )
            if missing_fx_days:
                display_conv = DisplayCurrencyAttribution(
                    display_currency=dst,
                    available=False,
                    reason_code='missing_fx',
                    fx_estimated_days=est_days,
                    fx_missing_dates=missing_fx_days,
                    flow_conversion_method='disabled',
                    flow_conversion_warnings=['区间内存在缺失历史汇率日期，已停用显示币种换算（不影响原币口径）。'],
                )
            else:
                with localcontext() as ctx:
                    ctx.prec = 64
                    first_day = iso_days[0]
                    prev_first = (date.fromisoformat(first_day) - timedelta(days=1)).isoformat()
                    prev_rate = rate_map.get(prev_first) or rate_map[first_day]

                    disp_open_first: Decimal | None = None
                    disp_close_last: Decimal | None = None
                    sum_flow_disp = Decimal(0)
                    sum_net_pnl_disp = Decimal(0)
                    sum_local_net_disp = Decimal(0)
                    sum_price_disp = Decimal(0)
                    sum_div_disp = Decimal(0)
                    sum_tax_disp = Decimal(0)
                    sum_other_fee_disp = Decimal(0)
                    sum_unattr_disp = Decimal(0)
                    sum_fx_pnl_disp = Decimal(0)

                    total_evidenced_flows = 0
                    estimated_flow_days = 0
                    legacy_net_flow_days = 0
                    unverifiable_dates: list[str] = []
                    reconcile_mismatch_dates: list[str] = []

                    for idx, (iso_day, doc) in enumerate(snap.days):
                        assert doc is not None
                        r_close = rate_map[iso_day]
                        r_open = prev_rate
                        d_open = _d(doc.get('opening_total')) or Decimal(0)
                        d_close = _d(doc.get('closing_total')) or Decimal(0)
                        d_flow = _d(doc.get('net_flow')) or Decimal(0)
                        raw_flows_present = 'external_flows' in doc and doc.get('external_flows') is not None
                        raw_flows_val = doc.get('external_flows') if raw_flows_present else None

                        flow_res = vc.resolve_day_external_flows_in_display(
                            raw_flows=raw_flows_val,
                            net_flow_orig=d_flow,
                            src_currency=snap.currency,
                            dst_currency=dst,
                            rate_close=r_close,
                            tolerance=tol,
                        )
                        if not flow_res['ok']:
                            if flow_res['reason_code'] == 'external_flows_reconcile_mismatch':
                                reconcile_mismatch_dates.append(iso_day)
                            else:
                                unverifiable_dates.append(iso_day)
                            prev_rate = r_close
                            continue

                        total_evidenced_flows += int(flow_res['used_evidenced_count'] or 0)
                        if flow_res['is_estimated']:
                            estimated_flow_days += 1
                        if flow_res['is_legacy_net_flow_only']:
                            legacy_net_flow_days += 1

                        # Canonical cross-currency identity per day with per-flow converted sum!
                        comp = vc.compute_cross_currency_pnl_components(
                            open_val_orig=d_open,
                            close_val_orig=d_close,
                            flow_orig=d_flow,
                            rate_open=r_open,
                            rate_close=r_close,
                            flow_disp_override=flow_res['flow_disp'],
                        )
                        if idx == 0:
                            disp_open_first = comp['open_disp']
                        if idx == len(snap.days) - 1:
                            disp_close_last = comp['close_disp']

                        sum_flow_disp += comp['flow_disp']
                        sum_net_pnl_disp += comp['net_pnl']
                        sum_local_net_disp += comp['price_pnl']  # local net change at close FX
                        sum_fx_pnl_disp += comp['fx_pnl']

                        # Split local_net_in_display using per-day asset net contributions (already net of trade commissions!)
                        d_price_net = day_asset_net_sum.get(iso_day, _d(doc.get('pnl')) or Decimal(0))
                        comps = doc.get('ledger_components') if isinstance(doc.get('ledger_components'), Mapping) else {}
                        d_div = _d(comps.get('dividends')) or Decimal(0)
                        d_s_fee = _d(comps.get('standalone_fees')) or Decimal(0)
                        d_tax = _d(comps.get('withholding_tax')) or Decimal(0)
                        d_other_fee = max(Decimal(0), d_s_fee - d_tax)
                        d_unattr_orig = _d(doc.get('unattributed_pnl')) or Decimal(0)

                        p_d = d_price_net * r_close
                        div_d = d_div * r_close
                        tax_d = d_tax * r_close
                        of_d = d_other_fee * r_close
                        unattr_d = comp['price_pnl'] - (p_d + div_d - tax_d - of_d)
                        expected_unattr_d = d_unattr_orig * r_close
                        if abs(unattr_d - expected_unattr_d) > tol * max(Decimal(1), r_close):
                            reconcile_mismatch_dates.append(iso_day)
                        sum_price_disp += p_d
                        sum_div_disp += div_d
                        sum_tax_disp += tax_d
                        sum_other_fee_disp += of_d
                        sum_unattr_disp += unattr_d
                        prev_rate = r_close

                    if reconcile_mismatch_dates or unverifiable_dates:
                        bad_dates = sorted(set(reconcile_mismatch_dates) | set(unverifiable_dates))
                        reason_code = (
                            'external_flows_reconcile_mismatch'
                            if reconcile_mismatch_dates
                            else 'multi_flow_fx_unverifiable'
                        )
                        warn_msg = (
                            f'日期 {", ".join(bad_dates[:6])} 的外部资金流明细与原币净流无法对平，已停用显示币种换算（原币口径不受影响）。'
                            if reconcile_mismatch_dates
                            else f'日期 {", ".join(bad_dates[:6])} 存在同日多笔外部资金流但缺少逐笔折算汇率，无法核实汇兑影响，已停用显示币种换算（原币口径不受影响）。'
                        )
                        display_conv = DisplayCurrencyAttribution(
                            display_currency=dst,
                            available=False,
                            reason_code=reason_code,
                            fx_estimated_days=est_days,
                            fx_missing_dates=[],
                            flow_conversion_method='disabled',
                            flow_conversion_estimated=False,
                            evidenced_flow_count=total_evidenced_flows,
                            estimated_flow_days=estimated_flow_days,
                            legacy_net_flow_days=legacy_net_flow_days,
                            unverifiable_flow_dates=bad_dates,
                            flow_conversion_warnings=[warn_msg],
                            flow_conversion_note=warn_msg,
                        )
                    else:
                        assert disp_open_first is not None and disp_close_last is not None
                        disp_recon = (disp_close_last - disp_open_first - sum_flow_disp) - sum_net_pnl_disp
                        if abs(disp_recon) <= Decimal('0.000001'):
                            disp_recon = Decimal(0)
                        rounded_parts = (
                            _fmt_display_round(sum_price_disp, 2)
                            + _fmt_display_round(sum_div_disp, 2)
                            - _fmt_display_round(sum_tax_disp, 2)
                            - _fmt_display_round(sum_other_fee_disp, 2)
                            + _fmt_display_round(sum_unattr_disp, 2)
                            + _fmt_display_round(sum_fx_pnl_disp, 2)
                        )
                        disp_round_diff = _fmt_display_round(sum_net_pnl_disp, 2) - rounded_parts

                        flow_warnings: list[str] = []
                        if total_evidenced_flows == 0 and estimated_flow_days == 0:
                            flow_method = 'no_external_flows'
                            flow_note = '区间内无外部资金流，按每日开盘/收盘汇率精确拆分本币变动与汇兑损益。'
                        elif estimated_flow_days == 0:
                            flow_method = 'per_flow_evidenced'
                            flow_note = f'共 {total_evidenced_flows} 笔外部资金流均按逐笔有据汇率折算，净损益与汇兑损益精确对平。'
                        elif total_evidenced_flows > 0:
                            flow_method = 'mixed_evidenced_and_estimated'
                            flow_note = (
                                f'共 {total_evidenced_flows} 笔外部资金流按逐笔有据汇率折算；'
                                f'另有 {estimated_flow_days} 天缺少逐笔汇率，按当日收盘汇率估算。'
                            )
                        else:
                            flow_method = 'daily_close_estimated'
                            flow_note = f'有 {estimated_flow_days} 天外部资金流缺少逐笔汇率，按当日收盘汇率估算折算。'

                        if legacy_net_flow_days > 0:
                            flow_warnings.append(
                                f'含 {legacy_net_flow_days} 天旧格式单日净流记录（无逐笔 external_flows 明细），已按当日收盘汇率估算折算。'
                            )
                        single_missing_days = estimated_flow_days - legacy_net_flow_days
                        if single_missing_days > 0:
                            flow_warnings.append(
                                f'含 {single_missing_days} 天单笔外部资金流缺少逐笔汇率，已按当日收盘汇率估算折算。'
                            )

                        display_conv = DisplayCurrencyAttribution(
                            display_currency=dst,
                            available=True,
                            opening=_fmt_dec(disp_open_first),
                            closing=_fmt_dec(disp_close_last),
                            net_flow=_fmt_dec(sum_flow_disp),
                            net_pnl=_fmt_dec(sum_net_pnl_disp),
                            local_net_in_display=_fmt_dec(sum_local_net_disp),
                            price_pnl=_fmt_dec(sum_price_disp),
                            dividends=_fmt_dec(sum_div_disp) if has_complete_components else None,
                            withholding_tax=_fmt_dec(sum_tax_disp) if has_complete_components else None,
                            other_fees=_fmt_dec(sum_other_fee_disp) if has_complete_components else None,
                            unattributed_pnl=_fmt_dec(sum_unattr_disp),
                            fx_pnl=_fmt_dec(sum_fx_pnl_disp),
                            reconcile_diff=_fmt_dec(disp_recon),
                            rounding_diff=_fmt_dec(disp_round_diff),
                            fx_estimated_days=est_days,
                            fx_missing_dates=[],
                            flow_conversion_method=flow_method,
                            flow_conversion_estimated=(estimated_flow_days > 0),
                            evidenced_flow_count=total_evidenced_flows,
                            estimated_flow_days=estimated_flow_days,
                            legacy_net_flow_days=legacy_net_flow_days,
                            unverifiable_flow_dates=[],
                            flow_conversion_warnings=flow_warnings,
                            flow_conversion_note=flow_note,
                        )
                        extra_evidence.append(
                            EvidenceRef(
                                id=f'fx:{snap.currency}:{dst}:{snap.date_from.isoformat()}:{snap.date_to.isoformat()}',
                                metric='fx_pnl',
                                kind='cross_currency_fx_split',
                                amount=_fmt_dec(sum_fx_pnl_disp),
                                note=f'{flow_note} 汇兑损益 {_fmt_dec(sum_fx_pnl_disp)} {dst}',
                            )
                        )

    net_contrib_verified = (
        full_range_computable
        and not has_missing_asset_pnl
        and fee_attribution_status == 'verified'
        and not daily_residual_mismatch_days
    )
    enriched = base.model_copy(
        update={
            'other_fees': _fmt_dec(other_fees_opt) if (full_range_computable and has_complete_components) else None,
            'cash_contribution': _fmt_dec(cash_contrib_opt) if (full_range_computable and has_complete_components) else None,
            'asset_net_contribution': _fmt_dec(total_asset_pnl) if net_contrib_verified else None,
            'fee_attribution_version': 1,
            'fee_attribution_status': fee_attribution_status,
            'rounding_diff': rounding_diff_str,
            'ranking_reliable': ranking_reliable,
            'ranking_blocked_reason': ranking_blocked_reason,
            'by_asset': by_asset,
            'by_market': by_market,
            'display_conversion': display_conv,
        }
    )
    return enriched, extra_evidence


# ---------------------------------------------------------------------------
# 2. XIRR Solver (Strict Sign, Multi-Root, Residual & Convergence Guards)
# ---------------------------------------------------------------------------

def solve_xirr(
    cashflows: list[tuple[date, Decimal]],
) -> tuple[Decimal | None, str | None]:
    """Solve annualized XIRR for dated cash flows (negative = investment, positive = payout).

    Returns `(annualized_rate_decimal, error_reason_code)`.
    """
    # Consolidate same-day flows and drop exact zeros
    by_day: dict[date, Decimal] = defaultdict(lambda: Decimal(0))
    for d, amt in cashflows:
        by_day[d] += amt
    merged = [(d, amt) for d, amt in sorted(by_day.items()) if amt != 0]
    if len(merged) < 2:
        return None, 'xirr_insufficient_cashflows'

    has_neg = any(amt < 0 for _, amt in merged)
    has_pos = any(amt > 0 for _, amt in merged)
    if not (has_neg and has_pos):
        return None, 'xirr_no_sign_change'

    d0 = merged[0][0]
    total_days = (merged[-1][0] - d0).days
    if total_days <= 0:
        return None, 'xirr_zero_duration'

    # Exact zero-return shortcut (e.g. pure deposit with zero gain: sum(CF) == 0!)
    net_sum = sum((amt for _, amt in merged), Decimal(0))
    if net_sum == 0:
        return Decimal(0), None

    max_cf = max(float(abs(amt)) for _, amt in merged)
    pts: list[tuple[float, float]] = [((d - d0).days / 365.0, float(amt)) for d, amt in merged]

    def npv_log(u: float) -> float:
        total = 0.0
        for t, cf in pts:
            exponent = -u * t
            if exponent > 700.0:
                return float('nan')
            try:
                total += cf * math.exp(exponent)
            except OverflowError:
                return float('nan')
        return total

    # Count chronological sign changes to detect Descartes multi-root risk
    sign_changes = 0
    prev_sign = 0
    for _, amt in merged:
        cur_sign = 1 if amt > 0 else -1
        if prev_sign != 0 and cur_sign != prev_sign:
            sign_changes += 1
        prev_sign = cur_sign

    # Log-space grid u = ln(1 + r) covering r in [-99.75%, ~4.8e8] without domain singularities
    u_grid = [
        -6.0, -4.6, -3.0, -2.3, -1.6, -1.2, -0.9, -0.7, -0.5, -0.35, -0.2, -0.1, -0.05, 0.0,
        0.02, 0.05, 0.1, 0.2, 0.35, 0.5, 0.75, 1.0, 1.5, 2.0, 3.0, 4.6, 7.0, 10.0, 14.0, 20.0,
    ]
    u_roots: list[float] = []
    tol = max(1e-8, 1e-7 * max_cf)

    def bisect_log_root(lo: float, hi: float, f_lo: float, f_hi: float) -> float | None:
        a, b = lo, hi
        fa, fb = f_lo, f_hi
        for _ in range(120):
            mid = 0.5 * (a + b)
            fm = npv_log(mid)
            if not math.isfinite(fm):
                return None
            if abs(fm) <= tol or abs(b - a) <= 1e-12:
                return mid
            if (fa <= 0.0 <= fm) or (fm <= 0.0 <= fa):
                b, fb = mid, fm
            else:
                a, fa = mid, fm
        mid = 0.5 * (a + b)
        fm = npv_log(mid)
        return mid if (math.isfinite(fm) and abs(fm) <= tol * 100.0) else None

    for i in range(len(u_grid) - 1):
        lo, hi = u_grid[i], u_grid[i + 1]
        f_lo, f_hi = npv_log(lo), npv_log(hi)
        if not (math.isfinite(f_lo) and math.isfinite(f_hi)):
            continue
        if abs(f_lo) <= tol:
            cand = lo
        elif (f_lo < 0.0 < f_hi) or (f_hi < 0.0 < f_lo):
            cand = bisect_log_root(lo, hi, f_lo, f_hi)
        else:
            cand = None
        if cand is not None and not any(abs(cand - r) < 1e-4 for r in u_roots):
            u_roots.append(cand)

    if not u_roots:
        return None, 'xirr_no_convergence'
    if sign_changes > 1 and len(u_roots) > 1:
        return None, 'xirr_multiple_roots_risk'

    best_u = u_roots[0]
    if not math.isfinite(best_u) or abs(npv_log(best_u)) > max(1e-5, 1e-5 * max_cf):
        return None, 'xirr_residual_too_large'

    best_r = math.expm1(best_u)
    if not math.isfinite(best_r):
        return None, 'xirr_no_convergence'
    return Decimal(str(round(best_r, 8))), None


# ---------------------------------------------------------------------------
# 3. Performance, TWR, Drawdown, Benchmark & Sample-Gated Risk Metrics
# ---------------------------------------------------------------------------

def _has_missing_trading_days(market: str, d_prev: date, d_cur: date) -> bool:
    """Return True if at least one exchange trading day lies strictly between `d_prev` and `d_cur`."""
    if d_cur <= d_prev + timedelta(days=1):
        return False
    cur = d_prev + timedelta(days=1)
    while cur < d_cur:
        if market_sessions.is_trading_day(market, cur):
            return True
        cur += timedelta(days=1)
    return False


def _is_continuous_calendar_window(port_window: list[tuple[str, Decimal]], expected_end_iso: str) -> bool:
    if not port_window or port_window[-1][0] != expected_end_iso:
        return False
    for idx_w in range(1, len(port_window)):
        prev_d = date.fromisoformat(port_window[idx_w - 1][0])
        cur_d = date.fromisoformat(port_window[idx_w][0])
        if (cur_d - prev_d).days != 1:
            return False
    return True


def _load_benchmark_returns_readonly(
    owner: str,
    code: BenchmarkCode,
    date_from: date,
    date_to: date,
) -> tuple[dict[str, Decimal], list[str]]:
    """Read persisted benchmark closes from `historical_price_bars` (zero network)."""
    meta = BENCHMARK_CATALOG[code]

    def _read(session):
        bars = pe.load_best_price_bars_by_bj_day(
            session, meta['market'], meta['symbol'], date_from - timedelta(days=14), date_to
        )
        closes: dict[str, Decimal] = {}
        ordered_dates = sorted(bars.keys())
        for d in ordered_dates:
            if date_from - timedelta(days=14) <= d <= date_to:
                closes[d.isoformat()] = bars[d].close_price
        return closes, [d.isoformat() for d in ordered_dates if date_from <= d <= date_to]

    return run_readonly_analytics_session(owner, _read)


def compute_performance(
    snap: AnalyticsSnapshot,
    *,
    full_range_computable: bool,
    reconciled: bool,
    benchmark: BenchmarkCode | None = None,
) -> tuple[PerformanceData, list[EvidenceRef]]:
    """Compute TWR, MWR/XIRR, Drawdown, Benchmark & sample-gated risk metrics from frozen snapshot."""
    evidence: list[EvidenceRef] = []

    if not full_range_computable or not reconciled:
        reason = 'incomplete_or_unreconciled_range'
        bench_obj: BenchmarkComparison | None = None
        if benchmark is not None:
            meta = BENCHMARK_CATALOG[benchmark]
            bench_obj = BenchmarkComparison(
                code=benchmark,
                name=meta['name'],
                symbol=meta['symbol'],
                currency=meta['currency'],
                return_basis=meta['return_basis'],
                available=False,
                reason_code=reason,
                same_currency=(meta['currency'] == snap.currency),
                disclosure=meta['disclosure'],
            )
        return (
            PerformanceData(
                twr=None,
                twr_reason_code=reason,
                mwr_reason_code=reason,
                drawdown=DrawdownSummary(available=False, reason_code=reason),
                benchmark=bench_obj,
                risk_metrics=RiskMetricsSummary(available=False, reason_code=reason),
            ),
            evidence,
        )

    # 1. TWR & flow-stripped NAV curve
    nav = Decimal(1)
    nav_series: list[tuple[str, Decimal, Decimal]] = []  # (iso_day, nav, closing_total)
    daily_returns: list[tuple[str, Decimal]] = []
    any_external_flow = False
    had_positive_capital = False
    twr_broken_reason: str | None = None
    best_day_info: tuple[Decimal, str, Decimal] | None = None  # (ret, iso, net_pnl)
    worst_day_info: tuple[Decimal, str, Decimal] | None = None

    with localcontext() as ctx:
        ctx.prec = 64
        for iso_day, doc in snap.days:
            if doc is None:
                twr_broken_reason = 'broken_chain'
                break
            d_open = _d(doc.get('opening_total'))
            d_close = _d(doc.get('closing_total'))
            d_flow = _d(doc.get('net_flow'))
            d_pnl = _d(doc.get('net_pnl'))
            if None in (d_open, d_close, d_flow, d_pnl):
                twr_broken_reason = 'broken_chain'
                break
            assert d_open is not None and d_close is not None and d_flow is not None and d_pnl is not None

            if d_flow != 0:
                any_external_flow = True

            # Idle post-redemption or pre-funding zero-balance day
            if d_open == 0 and d_close == 0 and d_flow == 0 and d_pnl == 0:
                if had_positive_capital:
                    daily_returns.append((iso_day, Decimal(0)))
                    nav_series.append((iso_day, nav, Decimal(0)))
                    continue
                # Never funded yet
                continue

            if d_open > 0 or d_close > 0:
                had_positive_capital = True

            if d_flow == 0:
                if d_open <= 0:
                    twr_broken_reason = 'non_positive_denominator'
                    break
                r_i = d_pnl / d_open
            else:
                if d_open == 0 and d_flow > 0:
                    denom = d_flow
                else:
                    # Modified Dietz mid-day weighting (w = 0.5) on daily-close flow days
                    denom = d_open + Decimal('0.5') * d_flow
                if denom <= 0:
                    twr_broken_reason = 'non_positive_denominator'
                    break
                r_i = d_pnl / denom

            if Decimal(1) + r_i <= 0:
                nav = Decimal(0)
                daily_returns.append((iso_day, r_i))
                nav_series.append((iso_day, nav, d_close))
                twr_broken_reason = 'total_capital_wiped_out'
                break

            nav = nav * (Decimal(1) + r_i)
            daily_returns.append((iso_day, r_i))
            nav_series.append((iso_day, nav, d_close))

            if best_day_info is None or r_i > best_day_info[0]:
                best_day_info = (r_i, iso_day, d_pnl)
            if worst_day_info is None or r_i < worst_day_info[0]:
                worst_day_info = (r_i, iso_day, d_pnl)

    if not had_positive_capital and twr_broken_reason is None:
        twr_broken_reason = 'no_capital_at_risk'

    twr_val: Decimal | None = None
    twr_method: str | None = None
    twr_assumption: str | None = None
    if twr_broken_reason is None and daily_returns:
        twr_val = nav - Decimal(1)
        if any_external_flow:
            twr_method = 'modified_dietz_daily'
            twr_assumption = '存在日内外部资金流且为日线口径，采用 Modified Dietz（假设当日资金流发生于日中，权重 0.5）串联。'
        else:
            twr_method = 'exact_daily_chain'
            twr_assumption = '区间内无外部资金流，按每日收盘净值 ∏(1+rᵢ)−1 精确串联。'
        evidence.append(
            EvidenceRef(
                id=f'perf:twr:{snap.date_from.isoformat()}:{snap.date_to.isoformat()}:{snap.currency}',
                metric='twr',
                kind=twr_method,
                amount=_fmt_ratio(twr_val),
                note=f'有效串联 {len(daily_returns)} 天',
            )
        )

    # 2. MWR / XIRR (strictly external cash flows!)
    cf_list: list[tuple[date, Decimal]] = []
    first_doc = snap.days[0][1]
    last_doc = snap.days[-1][1]
    first_open = _d(first_doc.get('opening_total')) if first_doc else None
    last_close = _d(last_doc.get('closing_total')) if last_doc else None

    if first_open is not None and first_open > 0:
        cf_list.append((snap.date_from - timedelta(days=1), -first_open))
    for iso_day, doc in snap.days:
        if doc is None:
            continue
        f = _d(doc.get('net_flow')) or Decimal(0)
        if f != 0:
            cf_list.append((date.fromisoformat(iso_day), -f))
    if last_close is not None and last_close > 0:
        cf_list.append((snap.date_to, last_close))

    xirr_ann: Decimal | None = None
    mwr_period: Decimal | None = None
    mwr_reason: str | None = None
    twr_mwr_diff: Decimal | None = None
    twr_mwr_note: str | None = None

    if not had_positive_capital:
        mwr_reason = 'no_capital_at_risk'
    else:
        xirr_ann, mwr_reason = solve_xirr(cf_list)
        if xirr_ann is not None:
            span_days = max(1, (snap.date_to - snap.date_from).days + 1)
            base_val = 1.0 + float(xirr_ann)
            if base_val > 0:
                mwr_period = Decimal(str(round((base_val ** (span_days / 365.0)) - 1.0, 8)))
                evidence.append(
                    EvidenceRef(
                        id=f'perf:mwr:{snap.date_from.isoformat()}:{snap.date_to.isoformat()}:{snap.currency}',
                        metric='mwr',
                        kind='xirr_period_equivalent',
                        amount=_fmt_ratio(mwr_period),
                        note=f'年化 XIRR {_fmt_ratio(xirr_ann)} 折算至 {span_days} 天同区间收益',
                    )
                )
                if twr_val is not None:
                    twr_mwr_diff = mwr_period - twr_val
                    twr_mwr_note = 'MWR（同区间折算）与 TWR 的差异仅反映资金进出时点影响，不代表选股能力。'

    # 3. Drawdown from flow-stripped cumulative NAV curve
    if twr_broken_reason is not None or not nav_series:
        drawdown = DrawdownSummary(available=False, reason_code=twr_broken_reason or 'no_nav_curve')
    else:
        peak_nav = Decimal(1)
        peak_date = (snap.date_from - timedelta(days=1)).isoformat()
        peak_port_val = first_open if (first_open is not None and first_open > 0) else Decimal(0)

        max_dd = Decimal(0)
        dd_peak_date: str | None = None
        dd_trough_date: str | None = None
        dd_peak_nav = Decimal(1)
        dd_peak_val = peak_port_val
        dd_trough_idx = -1

        for idx, (iso_day, cur_nav, cur_val) in enumerate(nav_series):
            if cur_nav >= peak_nav:
                peak_nav = cur_nav
                peak_date = iso_day
                peak_port_val = cur_val
            else:
                dd = (cur_nav - peak_nav) / peak_nav
                if dd < max_dd:
                    max_dd = dd
                    dd_peak_date = peak_date
                    dd_trough_date = iso_day
                    dd_peak_nav = peak_nav
                    dd_peak_val = peak_port_val
                    dd_trough_idx = idx

        if max_dd == 0 or dd_peak_date is None or dd_trough_date is None:
            drawdown = DrawdownSummary(
                available=True,
                max_drawdown='0',
                peak_date=nav_series[0][0],
                trough_date=nav_series[0][0],
                peak_to_trough_days=0,
                recovered=True,
                recovery_date=nav_series[0][0],
                recovery_days=0,
                recovery_label='区间内无回撤',
                dollar_impact='0',
                dollar_impact_basis='peak_portfolio_value_times_max_drawdown',
            )
        else:
            p2t_days = (date.fromisoformat(dd_trough_date) - date.fromisoformat(dd_peak_date)).days
            rec_date: str | None = None
            for iso_day, cur_nav, _cur_val in nav_series[dd_trough_idx + 1:]:
                if cur_nav >= dd_peak_nav:
                    rec_date = iso_day
                    break
            rec_days = (date.fromisoformat(rec_date) - date.fromisoformat(dd_trough_date)).days if rec_date else None
            rec_label = f'已恢复（{rec_days} 天）' if rec_days is not None else '截至期末未恢复'
            dollar_impact = (dd_peak_val * max_dd) if dd_peak_val > 0 else None

            drawdown = DrawdownSummary(
                available=True,
                max_drawdown=_fmt_ratio(max_dd),
                peak_date=dd_peak_date,
                trough_date=dd_trough_date,
                peak_to_trough_days=p2t_days,
                recovered=rec_date is not None,
                recovery_date=rec_date,
                recovery_days=rec_days,
                recovery_label=rec_label,
                dollar_impact=_fmt_dec(_fmt_display_round(dollar_impact, 2)) if dollar_impact is not None else None,
                dollar_impact_basis='peak_portfolio_value_times_max_drawdown',
            )
            evidence.append(
                EvidenceRef(
                    id=f'perf:drawdown:{dd_peak_date}:{dd_trough_date}',
                    metric='max_drawdown',
                    kind='twr_nav_drawdown',
                    date=dd_trough_date,
                    amount=_fmt_ratio(max_dd),
                    note=f'峰 {dd_peak_date} 至谷 {dd_trough_date}，{rec_label}',
                )
            )

    # 4. Optional Benchmark Comparison (strictly read-only from historical_price_bars)
    bench_comp: BenchmarkComparison | None = None
    bench_daily_rets: dict[str, Decimal] = {}
    if benchmark is not None:
        meta = BENCHMARK_CATALOG[benchmark]
        bench_mkt = meta['market']
        same_cur = meta['currency'] == snap.currency
        closes, in_range_dates = _load_benchmark_returns_readonly(
            snap.owner_id, benchmark, snap.date_from, snap.date_to
        )
        all_sorted = sorted(d for d, px in closes.items() if px > 0)
        in_range_valid = [d for d in in_range_dates if d in closes and closes[d] > 0]

        # Build strictly single-trading-day benchmark returns for risk pairing (never treat multi-day jumps as 1-day!)
        for idx_b in range(1, len(all_sorted)):
            d_prev, d_cur = all_sorted[idx_b - 1], all_sorted[idx_b]
            if snap.date_from.isoformat() <= d_cur <= snap.date_to.isoformat():
                if not _has_missing_trading_days(bench_mkt, date.fromisoformat(d_prev), date.fromisoformat(d_cur)):
                    bench_daily_rets[d_cur] = (closes[d_cur] / closes[d_prev]) - Decimal(1)

        if len(in_range_valid) < 2:
            bench_comp = BenchmarkComparison(
                code=benchmark,
                name=meta['name'],
                symbol=meta['symbol'],
                currency=meta['currency'],
                return_basis=meta['return_basis'],
                available=False,
                reason_code='benchmark_data_not_cached',
                same_currency=same_cur,
                disclosure=meta['disclosure'],
            )
        elif twr_broken_reason is not None or not daily_returns:
            bench_comp = BenchmarkComparison(
                code=benchmark,
                name=meta['name'],
                symbol=meta['symbol'],
                currency=meta['currency'],
                return_basis=meta['return_basis'],
                available=False,
                reason_code=twr_broken_reason or 'benchmark_no_reliable_common_window',
                same_currency=same_cur,
                disclosure=f'{meta["disclosure"]} 组合在当前区间缺少连续有效收益链，无可靠共同对比窗口，已降级停用基准对比。',
            )
        else:
            port_first = daily_returns[0][0]
            port_last = daily_returns[-1][0]
            common_bench_dates = [d for d in in_range_valid if port_first <= d <= port_last]

            if not common_bench_dates:
                bench_comp = BenchmarkComparison(
                    code=benchmark,
                    name=meta['name'],
                    symbol=meta['symbol'],
                    currency=meta['currency'],
                    return_basis=meta['return_basis'],
                    available=False,
                    reason_code='benchmark_no_reliable_common_window',
                    same_currency=same_cur,
                    disclosure=f'{meta["disclosure"]} 基准缓存日期与组合有效本金区间无重叠，已降级停用基准对比。',
                )
            else:
                first_b = common_bench_dates[0]
                last_b = common_bench_dates[-1]
                first_idx = all_sorted.index(first_b)
                has_valid_prior = False
                cand_prev: str | None = None
                if first_idx > 0:
                    cand_prev = all_sorted[first_idx - 1]
                    if not _has_missing_trading_days(bench_mkt, date.fromisoformat(cand_prev), date.fromisoformat(first_b)):
                        has_valid_prior = True

                if has_valid_prior and cand_prev is not None:
                    anchor_px = closes[cand_prev]
                    port_window = [(d, r) for d, r in daily_returns if cand_prev < d <= last_b]
                    eff_common_from = first_b
                    eff_common_days = len(common_bench_dates)
                    anchor_aligned = (
                        bool(port_window)
                        and date.fromisoformat(port_window[0][0]) <= date.fromisoformat(first_b)
                        and not _has_missing_trading_days(
                            bench_mkt,
                            date.fromisoformat(cand_prev),
                            date.fromisoformat(port_window[0][0]),
                        )
                    )
                    window_ok = anchor_aligned and _is_continuous_calendar_window(port_window, last_b)
                    anchor_note = f'基准采用前收锚点（{cand_prev} 收盘），组合按真正共同区间（{eff_common_from} ~ {last_b}）重算链乘。'
                else:
                    anchor_px = closes[first_b]
                    port_window = [(d, r) for d, r in daily_returns if first_b < d <= last_b]
                    eff_common_from = port_window[0][0] if port_window else None
                    eff_common_days = max(0, len(common_bench_dates) - 1)
                    anchor_aligned = (
                        len(common_bench_dates) >= 2
                        and bool(port_window)
                        and date.fromisoformat(port_window[0][0]) <= date.fromisoformat(common_bench_dates[1])
                        and not _has_missing_trading_days(
                            bench_mkt,
                            date.fromisoformat(first_b),
                            date.fromisoformat(port_window[0][0]),
                        )
                    )
                    window_ok = anchor_aligned and _is_continuous_calendar_window(port_window, last_b)
                    anchor_note = (
                        f'缺少 {first_b} 前一交易日收盘锚点，基准与组合均从首个收盘（{first_b}）之后起算'
                        + (f'（共同收益区间 {eff_common_from} ~ {last_b}）。' if eff_common_from else '。')
                    )

                if not window_ok or anchor_px <= 0:
                    bench_comp = BenchmarkComparison(
                        code=benchmark,
                        name=meta['name'],
                        symbol=meta['symbol'],
                        currency=meta['currency'],
                        return_basis=meta['return_basis'],
                        available=False,
                        reason_code='benchmark_no_reliable_common_window',
                        common_from=eff_common_from,
                        common_to=last_b,
                        common_days=0,
                        same_currency=same_cur,
                        disclosure=f'{meta["disclosure"]} 存在数据缺口或缺少前收锚点且无后续共同交易日，无可靠共同对比窗口，已降级停用。',
                    )
                else:
                    with localcontext() as ctx:
                        ctx.prec = 64
                        b_ret = (closes[last_b] / anchor_px) - Decimal(1)
                        port_nav_common = Decimal(1)
                        for _d_iso, r_i in port_window:
                            port_nav_common *= (Decimal(1) + r_i)
                        port_common_ret = port_nav_common - Decimal(1)
                        excess = (port_common_ret - b_ret) if same_cur else None

                    bench_comp = BenchmarkComparison(
                        code=benchmark,
                        name=meta['name'],
                        symbol=meta['symbol'],
                        currency=meta['currency'],
                        return_basis=meta['return_basis'],
                        available=True,
                        reason_code=None if same_cur else 'currency_mismatch_no_excess',
                        common_from=eff_common_from,
                        common_to=last_b,
                        common_days=eff_common_days,
                        benchmark_return=_fmt_ratio(b_ret),
                        portfolio_common_return=_fmt_ratio(port_common_ret),
                        excess_return=_fmt_ratio(excess),
                        same_currency=same_cur,
                        disclosure=f'{meta["disclosure"]} {anchor_note}',
                    )
                    evidence.append(
                        EvidenceRef(
                            id=f'bench:{benchmark}:{eff_common_from}:{last_b}',
                            metric='benchmark_return',
                            kind=meta['return_basis'],
                            amount=_fmt_ratio(b_ret),
                            note=f'{meta["name"]}（{meta["currency"]}，共同区间 {eff_common_from} ~ {last_b}）',
                        )
                    )

    # 5. Sample-gated Risk Metrics (requires >= 20 valid daily returns)
    n_samples = len(daily_returns)
    if twr_broken_reason is not None or n_samples < MIN_RISK_SAMPLES:
        risk_metrics = RiskMetricsSummary(
            available=False,
            reason_code=twr_broken_reason or 'insufficient_sample_size',
            sample_size=n_samples,
            min_required_samples=MIN_RISK_SAMPLES,
            frequency='daily',
            annualization_factor=ANNUALIZATION_FACTOR,
            risk_free_rate=_fmt_dec(RISK_FREE_RATE) or '0',
        )
    else:
        rets_f = [float(r) for _, r in daily_returns]
        mean_r = sum(rets_f) / n_samples
        var_r = sum((r - mean_r) ** 2 for r in rets_f) / (n_samples - 1)
        std_r = math.sqrt(max(0.0, var_r))
        ann_vol = std_r * math.sqrt(ANNUALIZATION_FACTOR)

        rf_daily = float(RISK_FREE_RATE) / ANNUALIZATION_FACTOR
        sharpe = ((mean_r - rf_daily) / std_r * math.sqrt(ANNUALIZATION_FACTOR)) if std_r > 1e-12 else None

        downside_sq = [min(0.0, r - rf_daily) ** 2 for r in rets_f]
        down_dev = math.sqrt(sum(downside_sq) / n_samples)
        sortino = ((mean_r - rf_daily) / down_dev * math.sqrt(ANNUALIZATION_FACTOR)) if down_dev > 1e-12 else None

        beta_val: float | None = None
        corr_val: float | None = None
        if bench_daily_rets:
            paired = [(float(r), float(bench_daily_rets[d])) for d, r in daily_returns if d in bench_daily_rets]
            if len(paired) >= MIN_RISK_SAMPLES:
                mp = sum(x for x, _ in paired) / len(paired)
                mb = sum(y for _, y in paired) / len(paired)
                cov = sum((x - mp) * (y - mb) for x, y in paired) / (len(paired) - 1)
                var_p = sum((x - mp) ** 2 for x, _ in paired) / (len(paired) - 1)
                var_b = sum((y - mb) ** 2 for _, y in paired) / (len(paired) - 1)
                if var_b > 1e-14:
                    beta_val = cov / var_b
                if var_p > 1e-14 and var_b > 1e-14:
                    corr_val = cov / math.sqrt(var_p * var_b)

        risk_metrics = RiskMetricsSummary(
            available=True,
            sample_size=n_samples,
            min_required_samples=MIN_RISK_SAMPLES,
            frequency='daily',
            annualization_factor=ANNUALIZATION_FACTOR,
            risk_free_rate=_fmt_dec(RISK_FREE_RATE) or '0',
            annualized_volatility=_fmt_ratio(Decimal(str(ann_vol)), 6),
            sharpe_ratio=_fmt_ratio(Decimal(str(sharpe)), 4) if sharpe is not None else None,
            sortino_ratio=_fmt_ratio(Decimal(str(sortino)), 4) if sortino is not None else None,
            beta=_fmt_ratio(Decimal(str(beta_val)), 4) if beta_val is not None else None,
            correlation=_fmt_ratio(Decimal(str(corr_val)), 4) if corr_val is not None else None,
        )

    best_day_dict = (
        {
            'date': best_day_info[1],
            'return': _fmt_ratio(best_day_info[0]),
            'net_pnl': _fmt_dec(best_day_info[2]),
        }
        if best_day_info is not None
        else None
    )
    worst_day_dict = (
        {
            'date': worst_day_info[1],
            'return': _fmt_ratio(worst_day_info[0]),
            'net_pnl': _fmt_dec(worst_day_info[2]),
        }
        if worst_day_info is not None
        else None
    )

    return (
        PerformanceData(
            twr=_fmt_ratio(twr_val),
            twr_method=twr_method,
            twr_timing_assumption=twr_assumption,
            twr_reason_code=twr_broken_reason,
            twr_sample_days=n_samples,
            xirr_annualized=_fmt_ratio(xirr_ann),
            mwr_period_return=_fmt_ratio(mwr_period),
            mwr_reason_code=mwr_reason,
            twr_mwr_diff=_fmt_ratio(twr_mwr_diff),
            twr_mwr_note=twr_mwr_note,
            drawdown=drawdown,
            benchmark=bench_comp,
            risk_metrics=risk_metrics,
            best_day=best_day_dict,
            worst_day=worst_day_dict,
        ),
        evidence,
    )
