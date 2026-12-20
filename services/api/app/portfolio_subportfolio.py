"""Multi-select mixed-holding sub-portfolio intraday aggregation (P2).

Strict accounting invariants:
- Aggregates ONLY real per-asset sampled market value & PnL timelines for the selected `asset_key` set.
- NEVER splits the total portfolio curve by current weights, NEVER fabricates missing intraday history,
  and NEVER counts intraday buy/sell principal as profit.
- Explicitly excludes unchosen cash & in-transit funds (`includes_cash=False`, `includes_in_transit=False`).
- Converts every point using strictly future-free historical point-in-time FX snapshots (and converts
  per-asset intraday capital transfers at occurrence-time available FX).
- Detects invalidated/removed holdings when user selection diverges from current holdings.
- Annotates active-session sampling gaps strictly using the selected assets' active trading markets.
- Strictly read-only on queries: zero network calls, zero mutation of full portfolio or PnL calendar.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, localcontext
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy.dialects.postgresql import insert as pg_insert

from . import fx as fx_mod
from . import market_sessions
from . import pnl_calendar as cal
from . import valuation_core as vc
from .db import Setting
from .manual_holdings import decimal_text

BJ_TZ = ZoneInfo('Asia/Shanghai')
SUB_ASSETS_PREFIX = 'livepnl_assets'
SUB_ASSETS_SCHEMA_VERSION = 1


def sub_assets_setting_key(owner: str, day_str: str) -> str:
    return f'{SUB_ASSETS_PREFIX}:{owner}:{day_str}'


def _d(val: Any) -> Decimal:
    if isinstance(val, Decimal):
        return val
    if val is None or val == '':
        return Decimal(0)
    try:
        return Decimal(str(val))
    except (InvalidOperation, ValueError, TypeError):
        return Decimal(0)


def _d_opt(val: Any) -> Decimal | None:
    if isinstance(val, Decimal):
        return val
    if val is None or val == '':
        return None
    try:
        return Decimal(str(val))
    except (InvalidOperation, ValueError, TypeError):
        return None


def _fmt(val: Decimal | None, places: int = 6) -> str | None:
    if val is None:
        return None
    q = Decimal('1') if places <= 0 else Decimal('1.' + '0' * places)
    return decimal_text(val.quantize(q))


def _upsert_setting(session, key: str, value: dict[str, Any]) -> None:
    stmt = pg_insert(Setting).values(key=key, value=value)
    stmt = stmt.on_conflict_do_update(index_elements=[Setting.key], set_={'value': stmt.excluded.value})
    session.execute(stmt)


def _infer_asset_type(asset: dict[str, Any], *, fund_cn_code: str | None, okx_inst: str | None) -> str:
    raw = str(asset.get('asset_type') or '').strip().lower()
    if raw in {'stock', 'etf', 'fund', 'crypto'}:
        return raw
    if fund_cn_code:
        return 'fund'
    if okx_inst:
        return 'crypto'
    return 'stock'


def extract_asset_intraday_series_and_flows(
    ref_price: Decimal,
    day_bars: list[tuple[datetime, Decimal]],
    start_qty: Decimal,
    intraday_deltas: list[tuple[Any, ...]] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Build per-asset real intraday observations (val, pnl) AND explicit trade capital flows at exact trade timestamps.

    Unlike `_compute_asset_intraday_pnl` (preserved unchanged for full-portfolio/calendar), this emits an
    observation AND a capital flow entry right at each trade's exact timestamp `dt_bj` so sub-portfolio
    cross-currency FX conversion locks in trade principal at real execution time — NEVER at the next K-bar!
    """
    deltas = sorted(intraday_deltas or [], key=lambda change: change[0])
    delta_idx = 0
    cur_qty = start_qty
    prev_price = ref_price
    cum_pnl = Decimal(0)
    points: list[dict[str, Any]] = []
    capital_flows: list[dict[str, Any]] = []

    def _apply_trade(event: tuple[Any, ...]) -> None:
        nonlocal cur_qty, prev_price, cum_pnl
        ev_dt: datetime = event[0]
        dq: Decimal = event[1]
        ev_price = event[2] if len(event) > 2 else None
        ev_fee = event[3] if len(event) > 3 and event[3] is not None else Decimal(0)
        trade_px = ev_price if ev_price is not None else prev_price
        if ev_price is not None:
            cum_pnl += (ev_price - prev_price) * cur_qty
            prev_price = ev_price
        if ev_fee:
            cum_pnl -= ev_fee
        cur_qty = max(cur_qty + dq, Decimal(0))
        # Exact original-currency capital transfer at real execution timestamp:
        # buy (dq>0) adds dq*px + fee; sell (dq<0) removes |dq|*px - fee (i.e. dq*px + fee).
        flow_amt = dq * trade_px + ev_fee
        ts_ev = int(ev_dt.timestamp())
        if flow_amt != 0:
            capital_flows.append({
                'ts': ts_ev,
                't': ev_dt.strftime('%H:%M'),
                'amount': _fmt(flow_amt, 6) or '0',
            })
        points.append({
            'ts': ts_ev,
            't': ev_dt.strftime('%H:%M'),
            'val': _fmt(cur_qty * prev_price, 6) or '0',
            'pnl': _fmt(cum_pnl, 6) or '0',
            'is_trade': True,
        })

    for dt_bj, price in day_bars:
        while delta_idx < len(deltas) and deltas[delta_idx][0] <= dt_bj:
            _apply_trade(deltas[delta_idx])
            delta_idx += 1
        cum_pnl += (price - prev_price) * cur_qty
        prev_price = price
        ts_bar = int(dt_bj.timestamp())
        bar_pt = {
            'ts': ts_bar,
            't': dt_bj.strftime('%H:%M'),
            'val': _fmt(cur_qty * price, 6) or '0',
            'pnl': _fmt(cum_pnl, 6) or '0',
        }
        if points and int(points[-1]['ts']) == ts_bar:
            points[-1] = bar_pt
        else:
            points.append(bar_pt)

    while delta_idx < len(deltas):
        _apply_trade(deltas[delta_idx])
        delta_idx += 1

    return points, capital_flows


def _asset_has_real_intraday_series(sampled: dict[str, Any] | None) -> bool:
    """Strictly distinguish genuine intraday quote series from daily-NAV / carry / closed / periodic snapshots."""
    if not isinstance(sampled, dict) or sampled.get('is_unvalued'):
        return False
    tier = str(sampled.get('valuation_tier') or '')
    if tier in {'carry_nav', 'unvalued'}:
        return False
    explicit = sampled.get('has_intraday_series')
    if isinstance(explicit, bool):
        return explicit
    # Backward compatibility for pre-fix persisted docs lacking explicit `has_intraday_series`:
    # periodic snapshots or daily-NAV settlement points without `intraday_quote=True` are NOT intraday series!
    pts = sampled.get('points') or []
    if any(isinstance(p, dict) and p.get('intraday_quote') is True for p in pts):
        return True
    if any(isinstance(p, dict) and p.get('intraday_quote') is False for p in pts):
        return False
    if tier in {'market_quote', 'feeder_estimate'} and sampled.get('latest_quote_at'):
        v_lbl = str(sampled.get('valuation_label') or '')
        if '休市' not in v_lbl and '盘前' not in v_lbl:
            return len(pts) > 0
    return False


def persist_per_asset_live_day(
    session,
    owner: str,
    day: date,
    eval_res: dict[str, Any],
    stored_doc: dict[str, Any],
    *,
    need_full_rebuild: bool,
    mark_backfilled: bool,
    newly_settled_codes: set[str] | None = None,
    sub_changed_out: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Persist per-asset real intraday timelines alongside `livepnl:{owner}:{day}` in the same transaction."""
    day_str = day.isoformat()
    skey = sub_assets_setting_key(owner, day_str)
    existing_row = session.get(Setting, skey)
    existing: dict[str, Any] | None = (
        dict(existing_row.value)
        if existing_row and isinstance(existing_row.value, dict) and existing_row.value.get('schema') == SUB_ASSETS_SCHEMA_VERSION
        else None
    )
    existing_assets: dict[str, dict[str, Any]] = {} if need_full_rebuild else dict((existing or {}).get('assets') or {})

    doc_points = stored_doc.get('points') or []
    day_start_ts = int(datetime(day.year, day.month, day.day, 0, 0, tzinfo=BJ_TZ).timestamp())
    final_ts = max(
        day_start_ts,
        int(doc_points[-1]['ts']) if doc_points else int(cal.bj_now().timestamp()),
    )
    final_t = str(doc_points[-1]['t']) if doc_points else datetime.fromtimestamp(final_ts, timezone.utc).astimezone(BJ_TZ).strftime('%H:%M')
    today = cal.bj_today()
    settled_codes = newly_settled_codes or set()

    per_asset_records: dict[str, dict[str, Any]] = eval_res.get('per_asset_records') or {}
    merged_assets: dict[str, dict[str, Any]] = {}
    healed_internal_assets: list[str] = []

    for akey, rec in per_asset_records.items():
        is_unvalued = bool(rec.get('is_unvalued'))
        raw_pts = [
            p for p in (rec.get('points') or [])
            if day_start_ts <= int(p['ts']) <= final_ts
        ]
        raw_flows = [
            fl for fl in (rec.get('capital_flows') or [])
            if fl.get('ts') is not None and day_start_ts <= int(fl['ts']) <= final_ts
        ]
        open_val_str = str(rec.get('open_val') or '0')
        close_val_str = str(rec.get('close_val') or '0')
        close_val_no_est_str = str(rec.get('close_val_no_fund_est') or close_val_str)
        pnl_str = str(rec.get('pnl') or '0')
        pnl_no_est_str = str(rec.get('pnl_no_fund_est') or pnl_str)
        fcode = rec.get('fund_code')
        just_settled = bool(fcode and fcode in settled_codes)
        is_official_nav = rec.get('valuation_tier') == 'official_nav'
        has_real_intraday_bars = bool(raw_pts) and rec.get('valuation_tier') in {'market_quote', 'feeder_estimate'}

        if is_unvalued:
            pts: list[dict[str, Any]] = []
        elif need_full_rebuild or akey not in existing_assets:
            pts = []
            for p in raw_pts:
                pt_obj = {
                    'ts': int(p['ts']),
                    't': str(p['t']),
                    'val': str(p['val']),
                    'pnl': str(p['pnl']),
                    'backfilled': bool(mark_backfilled),
                    'is_trade': bool(p.get('is_trade')),
                    'intraday_quote': bool(has_real_intraday_bars and not p.get('is_trade')),
                }
                if 'pnl_no_est' in p:
                    pt_obj['pnl_no_est'] = str(p['pnl_no_est'])
                pts.append(pt_obj)
            # Append final reconciliation/current point strictly without back-projecting evening NAV onto morning bars
            last_p = pts[-1] if pts else None
            val_diff = (last_p is None and (_d(close_val_str) != _d(open_val_str) or _d(pnl_str) != 0)) or (
                last_p is not None and (_d(last_p['val']) != _d(close_val_str) or _d(last_p['pnl']) != _d(pnl_str))
            )
            active_time_gap = (
                has_real_intraday_bars
                and last_p is not None
                and day == today
                and rec.get('active_market') is not None
                and (final_ts - int(last_p['ts']) >= 60)
            )
            if val_diff or active_time_gap or just_settled:
                cand_pt = {
                    'ts': final_ts,
                    't': datetime.fromtimestamp(final_ts, timezone.utc).astimezone(BJ_TZ).strftime('%H:%M'),
                    'val': close_val_str,
                    'pnl': pnl_str,
                    'backfilled': False,
                    'settled': bool(is_official_nav and (just_settled or not raw_pts)),
                    'intraday_quote': bool(has_real_intraday_bars and not is_official_nav),
                }
                if last_p is not None and int(last_p['ts']) >= final_ts:
                    pts[-1] = cand_pt
                else:
                    pts.append(cand_pt)
        else:
            prev_asset = existing_assets[akey]
            pts = [
                p for p in (prev_asset.get('points') or [])
                if day_start_ts <= int(p['ts']) <= final_ts
            ]
            last_ts = int(pts[-1]['ts']) if pts else day_start_ts
            # P3-B/C: Self-heal BOTH internal gaps AND tail gaps for each independent intraday asset!
            # Only fills real bars from `raw_pts` (never interpolates, never touches closed markets/pure bonds),
            # and permanently protects `is_trade` / `settled` points.
            existing_ts_set = {int(p['ts']) for p in pts}
            spliced_any = False
            spliced_internal = False
            if raw_pts and has_real_intraday_bars and rec.get('active_market') is not None:
                # Identify internal gaps (>330s) inside this asset's existing curve
                internal_ranges: list[tuple[int, int]] = []
                for idx_p in range(1, len(pts)):
                    p_lo = int(pts[idx_p - 1]['ts'])
                    p_hi = int(pts[idx_p]['ts'])
                    if p_hi - p_lo > 330:
                        internal_ranges.append((p_lo, p_hi))
                # Day-start gap if first existing point started >330s after first real bar
                if pts and int(raw_pts[0]['ts']) < int(pts[0]['ts']) - 330:
                    internal_ranges.append((day_start_ts - 1, int(pts[0]['ts'])))
                for rp in raw_pts:
                    rp_ts = int(rp['ts'])
                    if rp_ts in existing_ts_set:
                        continue
                    in_internal = any(lo < rp_ts < hi for lo, hi in internal_ranges)
                    in_tail = (final_ts - last_ts > 330) and (rp_ts > last_ts) and (rp_ts < final_ts - 30)
                    if in_internal or in_tail:
                        too_close = any(abs(ex_ts - rp_ts) < 20 for ex_ts in existing_ts_set)
                        if too_close:
                            continue
                        bf_is_trade = bool(rp.get('is_trade'))
                        bf_obj = {
                            'ts': rp_ts,
                            't': str(rp['t']),
                            'val': str(rp['val']),
                            'pnl': str(rp['pnl']),
                            'backfilled': (not bf_is_trade),
                            'is_trade': bf_is_trade,
                            'intraday_quote': bool(has_real_intraday_bars and not bf_is_trade),
                        }
                        if 'pnl_no_est' in rp:
                            bf_obj['pnl_no_est'] = str(rp['pnl_no_est'])
                        pts.append(bf_obj)
                        existing_ts_set.add(rp_ts)
                        spliced_any = True
                        if in_internal:
                            spliced_internal = True
            # Ensure exact real trade-timestamp observations are always retained even on short incremental ticks
            for rp in raw_pts:
                if rp.get('is_trade'):
                    rp_ts = int(rp['ts'])
                    if rp_ts not in existing_ts_set:
                        tr_obj = {
                            'ts': rp_ts,
                            't': str(rp['t']),
                            'val': str(rp['val']),
                            'pnl': str(rp['pnl']),
                            'backfilled': False,
                            'is_trade': True,
                            'intraday_quote': False,
                        }
                        if 'pnl_no_est' in rp:
                            tr_obj['pnl_no_est'] = str(rp['pnl_no_est'])
                        pts.append(tr_obj)
                        existing_ts_set.add(rp_ts)
                        spliced_any = True
            if spliced_any:
                pts.sort(key=lambda p: int(p['ts']))
                last_ts = int(pts[-1]['ts'])
            if spliced_internal:
                healed_internal_assets.append(akey)
            prev_last = pts[-1] if pts else None
            changed = (
                prev_last is None
                and (_d(close_val_str) != _d(open_val_str) or _d(pnl_str) != 0)
            ) or (
                prev_last is not None
                and (_d(prev_last.get('val')) != _d(close_val_str) or _d(prev_last.get('pnl')) != _d(pnl_str))
            )
            # Only append periodic time-advance snapshots for assets that ACTUALLY have intraday bars/quotes today!
            # Daily-NAV pure bonds & closed/weekend markets MUST NOT accumulate periodic snapshot points as intraday series.
            should_append = (
                just_settled
                or changed
                or (
                    has_real_intraday_bars
                    and day == today
                    and rec.get('active_market') is not None
                    and (final_ts - last_ts >= 55)
                )
            )
            if should_append:
                cand = {
                    'ts': final_ts,
                    't': final_t,
                    'val': close_val_str,
                    'pnl': pnl_str,
                    'backfilled': False,
                    'settled': bool(is_official_nav and just_settled),
                    'intraday_quote': bool(has_real_intraday_bars and not is_official_nav),
                }
                prev_is_protected = bool(prev_last is not None and (prev_last.get('is_trade') or prev_last.get('settled')))
                if prev_last is not None and not prev_is_protected and (final_ts <= last_ts or (not just_settled and changed and final_ts - last_ts < 5)):
                    pts[-1] = cand
                elif prev_last is None or final_ts > last_ts or just_settled:
                    pts.append(cand)

        if len(pts) > 2000:
            pts = [pts[0]] + pts[-1999:]

        asset_has_intraday = (
            not is_unvalued
            and rec.get('valuation_tier') in {'market_quote', 'feeder_estimate', 'official_nav'}
            and (has_real_intraday_bars or any(p.get('intraday_quote') is True for p in pts))
        )

        merged_assets[akey] = {
            'asset_key': akey,
            'symbol': rec['symbol'],
            'currency': rec['currency'],
            'market': rec.get('market') or '',
            'asset_type': rec.get('asset_type') or 'stock',
            'category': rec.get('category') or 'equity',
            'active_market': rec.get('active_market'),
            'valuation_tier': rec.get('valuation_tier') or 'market_quote',
            'valuation_label': rec.get('valuation_label') or '',
            'is_feeder_est': bool(rec.get('is_feeder_est')),
            'is_unvalued': is_unvalued,
            'unvalued_reason': rec.get('unvalued_reason'),
            'known_value': rec.get('known_value'),
            'in_current_holdings': bool(rec.get('in_current_holdings', True)),
            'has_intraday_series': asset_has_intraday,
            'open_val': open_val_str,
            'close_val': close_val_str,
            'close_val_no_fund_est': close_val_no_est_str,
            'pnl': pnl_str,
            'pnl_no_fund_est': pnl_no_est_str,
            'start_qty': rec.get('start_qty'),
            'end_qty': rec.get('end_qty'),
            'ref_price': rec.get('ref_price'),
            'end_price': rec.get('end_price'),
            'fund_code': fcode,
            'proxy_symbol': rec.get('proxy_symbol'),
            'proxy_ratio': rec.get('proxy_ratio'),
            'latest_quote_at': rec.get('latest_quote_at'),
            'warning': rec.get('warning'),
            'capital_flows': raw_flows,
            'points': pts,
        }

    # Preserve pre-settlement estimate summary per asset (mirrors stored_doc['estimate_snapshot'])
    estimate_assets = (existing or {}).get('estimate_assets')
    has_any_feeder = any(a.get('valuation_tier') in {'feeder_estimate', 'carry_nav'} for a in merged_assets.values())
    if has_any_feeder and not (stored_doc.get('settled_funds') or {}):
        estimate_assets = {
            k: {
                'valuation_tier': a['valuation_tier'],
                'valuation_label': a['valuation_label'],
                'is_feeder_est': a['is_feeder_est'],
                'close_val': a['close_val'],
                'close_val_no_fund_est': a['close_val_no_fund_est'],
                'pnl': a['pnl'],
                'pnl_no_fund_est': a['pnl_no_fund_est'],
                'end_price': a['end_price'],
                'latest_quote_at': a['latest_quote_at'],
            }
            for k, a in merged_assets.items()
        }

    # Preserve settled summary per asset (mirrors stored_doc['settled_snapshot']) so live ticks never pollute `settled` mode
    settled_assets = (existing or {}).get('settled_assets')
    all_funds_settled = (
        any(a.get('category') == 'cn_fund' for a in merged_assets.values())
        and all(a.get('valuation_tier') == 'official_nav' for a in merged_assets.values() if a.get('category') == 'cn_fund')
    )
    if (all_funds_settled or settled_codes) or (isinstance(stored_doc.get('settled_snapshot'), dict) and settled_assets is None):
        settled_assets = {
            k: {
                'valuation_tier': a['valuation_tier'],
                'valuation_label': a['valuation_label'],
                'is_feeder_est': a['is_feeder_est'],
                'close_val': a['close_val'],
                'close_val_no_fund_est': a['close_val_no_fund_est'],
                'pnl': a['pnl'],
                'pnl_no_fund_est': a['pnl_no_fund_est'],
                'end_price': a['end_price'],
                'latest_quote_at': a['latest_quote_at'],
            }
            for k, a in merged_assets.items()
        }

    sub_doc: dict[str, Any] = {
        'schema': SUB_ASSETS_SCHEMA_VERSION,
        'date': day_str,
        'latest_seq': int(stored_doc.get('latest_seq') or 0),
        'curve_version': int(stored_doc.get('curve_version') or 1),
        'fx_open': stored_doc.get('fx_open'),
        'fx_close': stored_doc.get('fx_close'),
        'updated_at': stored_doc.get('updated_at'),
        'assets': merged_assets,
        'estimate_assets': estimate_assets,
        'settled_assets': settled_assets,
    }
    _upsert_setting(session, skey, sub_doc)
    if sub_changed_out is not None:
        sub_changed_out['healed_internal_assets'] = healed_internal_assets
        sub_changed_out['internal_changed'] = bool(healed_internal_assets)
    return sub_doc


def load_per_asset_live_doc(session, owner: str, day_str: str) -> dict[str, Any] | None:
    row = session.get(Setting, sub_assets_setting_key(owner, day_str))
    if row and isinstance(row.value, dict) and row.value.get('schema') == SUB_ASSETS_SCHEMA_VERSION:
        return dict(row.value)
    return None


def build_available_assets(
    current_holding_assets: list[dict[str, Any]],
    assets_doc: dict[str, Any] | None,
    stored_doc: dict[str, Any] | None,
    display_currency: str,
) -> list[dict[str, Any]]:
    """Build stable-key deduplicated list of currently selectable holdings (NO cash, NO in-transit)."""
    disp = display_currency.strip().upper() or 'CNY'
    fx_close_doc = (stored_doc or {}).get('fx_close') or (assets_doc or {}).get('fx_close') or {}
    rates_close = fx_close_doc.get('rates') or {}
    sampled_assets: dict[str, dict[str, Any]] = (assets_doc or {}).get('assets') or {}

    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for h in current_holding_assets:
        akey = str(h.get('key') or '').strip()
        if not akey or akey in seen:
            continue
        seen.add(akey)
        sampled = sampled_assets.get(akey)
        cur = str((sampled or h).get('currency') or 'CNY').strip().upper()
        r1 = Decimal(1) if cur == disp else fx_mod.cross_rate(cur, disp, rates_close)

        if sampled is not None:
            is_unvalued = bool(sampled.get('is_unvalued'))
            mv_orig = _d_opt(sampled.get('close_val')) if not is_unvalued else _d_opt(sampled.get('known_value'))
            pnl_orig = _d_opt(sampled.get('pnl')) if not is_unvalued else None
            out.append({
                'asset_key': akey,
                'symbol': str(sampled.get('symbol') or h.get('symbol') or akey),
                'currency': cur,
                'market': str(sampled.get('market') or h.get('market') or ''),
                'asset_type': str(sampled.get('asset_type') or h.get('asset_type') or 'stock'),
                'category': str(sampled.get('category') or 'equity'),
                'valuation_tier': str(sampled.get('valuation_tier') or 'unvalued'),
                'valuation_label': str(sampled.get('valuation_label') or ''),
                'is_unvalued': is_unvalued,
                'unvalued_reason': sampled.get('unvalued_reason'),
                'sampled': True,
                'market_value': _fmt(mv_orig, 4) if mv_orig is not None else None,
                'market_value_display': _fmt(mv_orig * r1, 4) if (mv_orig is not None and r1 is not None) else None,
                'pnl_display': _fmt(pnl_orig * r1, 4) if (pnl_orig is not None and r1 is not None) else None,
                'latest_quote_at': sampled.get('latest_quote_at'),
                'has_intraday_series': _asset_has_real_intraday_series(sampled),
            })
        else:
            mv_orig = _d_opt(h.get('value'))
            out.append({
                'asset_key': akey,
                'symbol': str(h.get('symbol') or akey),
                'currency': cur,
                'market': str(h.get('market') or ''),
                'asset_type': str(h.get('asset_type') or 'stock'),
                'category': 'cn_fund' if str(h.get('market') or '').upper() == 'FUND_CN' else ('crypto' if str(h.get('asset_type') or '').lower() == 'crypto' else 'equity'),
                'valuation_tier': 'unvalued',
                'valuation_label': '待采样',
                'is_unvalued': True,
                'unvalued_reason': '尚未完成当日采样，请稍候或点击刷新',
                'sampled': False,
                'market_value': _fmt(mv_orig, 4) if mv_orig is not None else None,
                'market_value_display': _fmt(mv_orig * r1, 4) if (mv_orig is not None and r1 is not None) else None,
                'pnl_display': None,
                'latest_quote_at': None,
                'has_intraday_series': False,
            })

    out.sort(key=lambda item: (item['category'], item['currency'], item['symbol'], item['asset_key']))
    return out


def _lookup_point_fx(
    ts: int,
    day_start_ts: int,
    doc_fx_steps: list[tuple[int, dict[str, Any], str, bool]],
    fx_open_rates: dict[str, Any],
    fx_open_date: str,
    fx_cur_rates: dict[str, Any],
    fx_cur_date: str,
    fx_cutoff_ts: int | None,
    rates_differ: bool,
) -> tuple[dict[str, Any], str, bool]:
    """Strictly future-free point-in-time FX lookup matching P0 anti-lookahead rules."""
    if ts <= day_start_ts:
        return fx_open_rates, fx_open_date, False
    # First honor the exact persisted FX timeline from livepnl points when available
    chosen: tuple[int, dict[str, Any], str, bool] | None = None
    for step in doc_fx_steps:
        if step[0] <= ts:
            chosen = step
        else:
            break
    if chosen is not None and chosen[0] > day_start_ts:
        return chosen[1], chosen[2], chosen[3]
    use_cur = (not rates_differ) or (fx_cutoff_ts is not None and ts >= fx_cutoff_ts)
    if use_cur:
        return fx_cur_rates, fx_cur_date, False
    return fx_open_rates, fx_open_date, bool(rates_differ)


def build_subportfolio_payload(
    stored_doc: dict[str, Any] | None,
    assets_doc: dict[str, Any] | None,
    current_holding_assets: list[dict[str, Any]],
    selected_keys: list[str],
    display_currency: str,
    *,
    target_day: date,
    mode: str = 'auto',
    owner_fp: str = '',
    annotate_gaps_fn=None,
) -> dict[str, Any]:
    """Compute a strictly real per-asset sub-portfolio intraday snapshot & curve (NO cash mixed in)."""
    disp = display_currency.strip().upper() or 'CNY'
    today = cal.bj_today()
    day_str = target_day.isoformat()
    is_today = target_day == today

    available_assets = build_available_assets(current_holding_assets, assets_doc, stored_doc, disp)
    current_by_key: dict[str, dict[str, Any]] = {
        str(h['key']): h for h in current_holding_assets if h.get('key')
    }

    # Deduplicate requested keys preserving order
    dedup_keys: list[str] = []
    seen_req: set[str] = set()
    for raw_k in selected_keys:
        k = str(raw_k or '').strip()
        if k and k not in seen_req:
            seen_req.add(k)
            dedup_keys.append(k)

    sampled_assets: dict[str, dict[str, Any]] = (assets_doc or {}).get('assets') or {}
    valid_keys: list[str] = []
    invalid_selections: list[dict[str, Any]] = []
    for k in dedup_keys:
        if k in current_by_key:
            valid_keys.append(k)
        else:
            old_sym = (sampled_assets.get(k) or {}).get('symbol') or k
            invalid_selections.append({
                'asset_key': k,
                'symbol': str(old_sym),
                'reason': '该持仓已清仓、移除或已不在当前持仓中，已自动排除',
            })

    base_meta = {
        'date': day_str,
        'is_today': is_today,
        'display_currency': disp,
        'owner_fingerprint': owner_fp,
        'seq': int((stored_doc or {}).get('latest_seq') or 0),
        'curve_version': int((stored_doc or {}).get('curve_version') or 0),
        'selected_keys': valid_keys,
        'selected_count': len(valid_keys),
        'available_count': len(available_assets),
        'available_assets': available_assets,
        'invalid_selections': invalid_selections,
        'has_invalid_selection': len(invalid_selections) > 0,
        'scope': {
            'kind': 'subportfolio',
            'includes_cash': False,
            'includes_in_transit': False,
            'weight_split': False,
            'label': f'所选 {len(valid_keys)} 项持仓子组合（不含未选现金与在途资金）',
        },
        'updated_at': (stored_doc or {}).get('updated_at'),
    }

    if not valid_keys:
        return {
            **base_meta,
            'mode': 'empty',
            'available_modes': [],
            'status': 'empty_selection',
            'status_label': '当前未选择任何有效持仓' if not invalid_selections else '原选持仓已失效，请重新勾选',
            'is_complete_selection': False,
            'total_market_value': None,
            'total_market_value_no_fund_est': None,
            'opening_market_value': None,
            'net_pnl': None,
            'net_pnl_no_fund_est': None,
            'price_pnl': None,
            'fx_pnl': None,
            'net_capital_flow': None,
            'covered_market_value': None,
            'covered_net_pnl': None,
            'covered_price_pnl': None,
            'breakdown': {'cn_fund': '0', 'equity': '0', 'crypto': '0', 'fx': '0'},
            'selected_assets': [],
            'fund_details': [],
            'unvalued_items': [],
            'missing_fx_currencies': [],
            'points': [],
            'data_quality': {
                'latest_quote_at': None,
                'sampled_at': (stored_doc or {}).get('updated_at'),
                'fx_open_date': None,
                'fx_close_date': None,
                'fx_is_estimated': False,
                'stale_warnings': [],
                'backfilled_count': 0,
                'gap_segments': [],
                'has_feeder_funds': False,
                'has_intraday_series': False,
            },
        }

    if stored_doc is None or assets_doc is None:
        return {
            **base_meta,
            'mode': 'unavailable',
            'available_modes': [],
            'status': 'unavailable',
            'status_label': '当日逐资产分时尚未采样完成，请稍候或点击刷新',
            'is_complete_selection': False,
            'total_market_value': None,
            'total_market_value_no_fund_est': None,
            'opening_market_value': None,
            'net_pnl': None,
            'net_pnl_no_fund_est': None,
            'price_pnl': None,
            'fx_pnl': None,
            'net_capital_flow': None,
            'covered_market_value': None,
            'covered_net_pnl': None,
            'covered_price_pnl': None,
            'breakdown': {'cn_fund': '0', 'equity': '0', 'crypto': '0', 'fx': '0'},
            'selected_assets': [],
            'fund_details': [],
            'unvalued_items': [
                {
                    'asset_key': k,
                    'symbol': str(current_by_key[k].get('symbol') or k),
                    'currency': str(current_by_key[k].get('currency') or ''),
                    'known_value': current_by_key[k].get('value'),
                    'reason': '当日逐资产分时尚未采样',
                }
                for k in valid_keys
            ],
            'missing_fx_currencies': [],
            'points': [],
            'data_quality': {
                'latest_quote_at': None,
                'sampled_at': (stored_doc or {}).get('updated_at'),
                'fx_open_date': None,
                'fx_close_date': None,
                'fx_is_estimated': False,
                'stale_warnings': [],
                'backfilled_count': 0,
                'gap_segments': [],
                'has_feeder_funds': False,
                'has_intraday_series': False,
            },
        }

    # Resolve mode (estimate vs settled vs live) consistent with full portfolio
    has_estimate = isinstance(assets_doc.get('estimate_assets'), dict) and isinstance(stored_doc.get('estimate_snapshot'), dict)
    has_settled = isinstance(stored_doc.get('settled_snapshot'), dict)
    available_modes: list[str] = []
    if has_settled:
        available_modes.append('settled')
    if has_estimate:
        available_modes.append('estimate')
    if not available_modes:
        available_modes = ['live']

    use_estimate_override = mode == 'estimate' and has_estimate
    use_settled_override = (mode == 'settled' and has_settled) or (not is_today and has_settled and not use_estimate_override)
    active_mode = 'estimate' if use_estimate_override else ('settled' if use_settled_override else 'live')

    est_snap_obj = stored_doc.get('estimate_snapshot') if isinstance(stored_doc.get('estimate_snapshot'), dict) else None
    settled_snap_obj = stored_doc.get('settled_snapshot') if isinstance(stored_doc.get('settled_snapshot'), dict) else None
    est_captured_dt = vc.parse_iso_bj((est_snap_obj or {}).get('captured_at')) if use_estimate_override else None
    est_captured_ts = int(est_captured_dt.timestamp()) if est_captured_dt is not None else None
    settled_captured_dt = vc.parse_iso_bj((settled_snap_obj or {}).get('captured_at')) if use_settled_override else None
    settled_captured_ts = int(settled_captured_dt.timestamp()) if settled_captured_dt is not None else None
    snap_cutoff_ts: int | None = est_captured_ts if use_estimate_override else (settled_captured_ts if use_settled_override else None)

    fx_open_doc = (
        (est_snap_obj or {}).get('fx_open')
        if use_estimate_override
        else ((settled_snap_obj or {}).get('fx_open') if use_settled_override else None)
    ) or stored_doc.get('fx_open') or assets_doc.get('fx_open') or {}
    fx_close_doc = (
        (est_snap_obj or {}).get('fx_close')
        if use_estimate_override
        else ((settled_snap_obj or {}).get('fx_close') if use_settled_override else (stored_doc.get('fx_close') or assets_doc.get('fx_close')))
    ) or stored_doc.get('fx_close') or assets_doc.get('fx_close') or fx_open_doc
    fx_open_rates = fx_open_doc.get('rates') or {}
    fx_cur_rates = fx_close_doc.get('rates') or fx_open_rates
    fx_open_date = str(fx_open_doc.get('fx_as_of_date') or (target_day - timedelta(days=1)).isoformat())
    fx_cur_date = str(fx_close_doc.get('fx_as_of_date') or day_str)
    fx_cutoff_bj = cal.fx_effective_cutoff_bj(fx_open_doc, fx_close_doc, target_day)
    fx_cutoff_ts = int(fx_cutoff_bj.timestamp()) if fx_cutoff_bj is not None else None
    rates_differ = bool(fx_open_rates and fx_cur_rates and fx_open_rates != fx_cur_rates)

    # Extract persisted FX timeline from full-portfolio points (supports both legacy inline `fx` and compacted `fx_dict`/`fx_ref`)
    stored_fx_dict = stored_doc.get('fx_dict') if isinstance(stored_doc.get('fx_dict'), dict) else {}
    doc_fx_steps: list[tuple[int, dict[str, Any], str, bool]] = []
    for dpt in stored_doc.get('points') or []:
        fx_obj = dpt.get('fx')
        if not isinstance(fx_obj, dict):
            ref = dpt.get('fx_ref')
            fx_obj = stored_fx_dict.get(ref) if isinstance(ref, str) else None
        fx_obj = fx_obj if isinstance(fx_obj, dict) else {}
        r_map = fx_obj.get('rates')
        if isinstance(r_map, dict) and r_map:
            doc_fx_steps.append((
                int(dpt['ts']),
                r_map,
                str(fx_obj.get('as_of_date') or fx_open_date),
                bool(fx_obj.get('is_estimated')),
            ))

    day_start_ts = int(datetime(target_day.year, target_day.month, target_day.day, 0, 0, 0, tzinfo=BJ_TZ).timestamp())
    est_overrides: dict[str, dict[str, Any]] = (assets_doc.get('estimate_assets') or {}) if use_estimate_override else {}
    settled_overrides: dict[str, dict[str, Any]] = (assets_doc.get('settled_assets') or {}) if use_settled_override else {}

    # Inspect every selected asset
    unvalued_items: list[dict[str, Any]] = []
    missing_fx_currencies: set[str] = set()
    valued_records: list[dict[str, Any]] = []
    selected_active_markets: set[str] = set()
    stale_warnings: list[str] = []
    quote_times: list[str] = []

    for k in valid_keys:
        h = current_by_key[k]
        rec = sampled_assets.get(k)
        if rec is None:
            unvalued_items.append({
                'asset_key': k,
                'symbol': str(h.get('symbol') or k),
                'currency': str(h.get('currency') or '').upper(),
                'known_value': h.get('value'),
                'reason': '新增持仓尚未完成最新采样，请稍候或点击刷新',
            })
            continue
        cur = str(rec.get('currency') or 'CNY').upper()
        if rec.get('is_unvalued'):
            unvalued_items.append({
                'asset_key': k,
                'symbol': str(rec.get('symbol') or k),
                'currency': cur,
                'known_value': rec.get('known_value'),
                'reason': str(rec.get('unvalued_reason') or '缺少有效行情或份额'),
            })
            continue
        r0 = Decimal(1) if cur == disp else fx_mod.cross_rate(cur, disp, fx_open_rates)
        r1 = Decimal(1) if cur == disp else fx_mod.cross_rate(cur, disp, fx_cur_rates)
        if r0 is None or r1 is None:
            missing_fx_currencies.add(cur)
            continue
        eff_rec = dict(rec)
        if use_estimate_override and k in est_overrides:
            eff_rec.update(est_overrides[k])
            eff_rec['points'] = [
                p for p in (eff_rec.get('points') or [])
                if (not p.get('settled')) and (snap_cutoff_ts is None or int(p['ts']) <= snap_cutoff_ts)
            ]
        elif use_settled_override and k in settled_overrides:
            eff_rec.update(settled_overrides[k])
            if snap_cutoff_ts is not None:
                eff_rec['points'] = [p for p in (eff_rec.get('points') or []) if int(p['ts']) <= snap_cutoff_ts]
        valued_records.append(eff_rec)
        if eff_rec.get('active_market'):
            selected_active_markets.add(str(eff_rec['active_market']))
        if eff_rec.get('warning'):
            stale_warnings.append(f'{eff_rec["symbol"]}: {eff_rec["warning"]}')
        if eff_rec.get('latest_quote_at'):
            quote_times.append(str(eff_rec['latest_quote_at']))

    missing_fx_list = sorted(missing_fx_currencies)
    is_complete_selection = (len(unvalued_items) == 0) and (len(missing_fx_list) == 0)

    # Filter fund_details strictly to selected CN funds (preserving P1 quote_time/sampled_at/delay_frozen)
    selected_key_set = set(valid_keys)
    raw_fund_details = (
        (est_snap_obj or {}).get('fund_details')
        if use_estimate_override
        else ((settled_snap_obj or {}).get('fund_details') if use_settled_override else stored_doc.get('fund_details'))
    ) or []
    selected_fund_details: list[dict[str, Any]] = []
    for fd in raw_fund_details:
        if str(fd.get('asset_key') or '') not in selected_key_set:
            continue
        fcur = str(fd.get('currency') or 'CNY').upper()
        r1 = Decimal(1) if fcur == disp else fx_mod.cross_rate(fcur, disp, fx_cur_rates)
        f_pnl = _d_opt(fd.get('pnl'))
        f_val = _d_opt(fd.get('market_value'))
        selected_fund_details.append({
            **fd,
            'display_currency': disp,
            'pnl_display': _fmt(f_pnl * r1, 6) if (f_pnl is not None and r1 is not None) else None,
            'market_value_display': _fmt(f_val * r1, 4) if (f_val is not None and r1 is not None) else None,
        })

    if not valued_records:
        bad_syms = '、'.join(sorted({u['symbol'] for u in unvalued_items if u.get('symbol')}))
        reason_lbl = (
            f'所选持仓全部缺少行情或份额（{bad_syms}），暂不可用'
            if unvalued_items
            else f'缺少 {", ".join(missing_fx_list)} 折算 {disp} 汇率，暂不可用'
        )
        return {
            **base_meta,
            'mode': active_mode,
            'available_modes': available_modes,
            'status': 'unavailable',
            'status_label': reason_lbl,
            'is_complete_selection': False,
            'total_market_value': None,
            'total_market_value_no_fund_est': None,
            'opening_market_value': None,
            'net_pnl': None,
            'net_pnl_no_fund_est': None,
            'price_pnl': None,
            'fx_pnl': None,
            'net_capital_flow': None,
            'covered_market_value': None,
            'covered_net_pnl': None,
            'covered_price_pnl': None,
            'breakdown': {'cn_fund': '0', 'equity': '0', 'crypto': '0', 'fx': '0'},
            'selected_assets': [
                {
                    'asset_key': u['asset_key'],
                    'symbol': u['symbol'],
                    'currency': u['currency'],
                    'display_currency': disp,
                    'market': str((current_by_key.get(u['asset_key']) or {}).get('market') or ''),
                    'asset_type': str((current_by_key.get(u['asset_key']) or {}).get('asset_type') or 'stock'),
                    'category': 'unknown',
                    'valuation_tier': 'unvalued',
                    'valuation_label': '未计价',
                    'is_unvalued': True,
                    'unvalued_reason': u['reason'],
                    'market_value': u.get('known_value'),
                    'market_value_display': None,
                    'opening_value_display': None,
                    'pnl': None,
                    'pnl_display': None,
                    'total_pnl_display': None,
                    'fx_pnl_display': None,
                    'net_capital_flow_display': None,
                    'weight_pct': None,
                    'latest_quote_at': None,
                    'warning': u['reason'],
                }
                for u in unvalued_items
            ],
            'fund_details': selected_fund_details,
            'unvalued_items': unvalued_items,
            'missing_fx_currencies': missing_fx_list,
            'points': [],
            'data_quality': {
                'latest_quote_at': None,
                'sampled_at': stored_doc.get('updated_at'),
                'fx_open_date': fx_open_date,
                'fx_close_date': fx_cur_date,
                'fx_is_estimated': bool(fx_open_doc.get('is_estimated') or fx_close_doc.get('is_estimated')),
                'stale_warnings': stale_warnings,
                'backfilled_count': 0,
                'gap_segments': [],
                'has_feeder_funds': False,
                'has_intraday_series': False,
            },
        }

    doc_pts = stored_doc.get('points') or []
    raw_doc_final_ts = max(day_start_ts, int(doc_pts[-1]['ts'])) if doc_pts else day_start_ts
    # In frozen estimate/settled modes, clamp doc_final_ts strictly to snapshot capture time so later live ticks cannot leak in
    if snap_cutoff_ts is not None and snap_cutoff_ts >= day_start_ts:
        doc_final_ts = min(raw_doc_final_ts, snap_cutoff_ts)
    else:
        doc_final_ts = raw_doc_final_ts

    # Collect union of genuine timestamps strictly within [day_start_ts, doc_final_ts]
    # (+ 00:00 + exact trade capital flow timestamps + final snapshot timestamp)
    ts_set: set[int] = {day_start_ts}
    has_any_intraday_pts = any(_asset_has_real_intraday_series(rec) for rec in valued_records)
    for rec in valued_records:
        for p in rec.get('points') or []:
            p_ts = int(p['ts'])
            if day_start_ts <= p_ts <= doc_final_ts:
                ts_set.add(p_ts)
        for fl in rec.get('capital_flows') or []:
            if fl.get('ts') is not None:
                f_ts = int(fl['ts'])
                if day_start_ts <= f_ts <= doc_final_ts:
                    ts_set.add(f_ts)

    if doc_final_ts > day_start_ts:
        ts_set.add(doc_final_ts)

    # Prepare per-asset sorted observations AND explicit occurrence-time capital flows
    asset_states: list[dict[str, Any]] = []
    any_flow_fx_estimated = False
    for rec in valued_records:
        cur = str(rec['currency']).upper()
        open_v = _d(rec.get('open_val'))
        close_v = _d(rec.get('close_val'))
        close_v_no_est = _d(rec.get('close_val_no_fund_est'))
        final_pnl = _d(rec.get('pnl'))
        pnl_no_est = _d(rec.get('pnl_no_fund_est')) if rec.get('pnl_no_fund_est') is not None else Decimal(0)
        pts_sorted = sorted(
            (
                {
                    'ts': int(p['ts']),
                    'val': _d(p.get('val')),
                    'pnl': _d(p.get('pnl')),
                    'pnl_no_est': _d_opt(p.get('pnl_no_est')) if 'pnl_no_est' in p else None,
                    'backfilled': bool(p.get('backfilled')),
                    'settled': bool(p.get('settled')),
                }
                for p in (rec.get('points') or [])
                if day_start_ts <= int(p['ts']) <= doc_final_ts
            ),
            key=lambda x: x['ts'],
        )
        # Ensure final timestamp reflects exact current snapshot within [day_start_ts, doc_final_ts]
        if doc_final_ts > day_start_ts:
            if not pts_sorted:
                if close_v != open_v or final_pnl != 0:
                    pts_sorted.append({
                        'ts': doc_final_ts,
                        'val': close_v,
                        'pnl': final_pnl,
                        'pnl_no_est': pnl_no_est,
                        'backfilled': False,
                        'settled': rec.get('valuation_tier') == 'official_nav',
                    })
            elif pts_sorted[-1]['val'] != close_v or pts_sorted[-1]['pnl'] != final_pnl:
                reconciled_pt = {
                    'ts': doc_final_ts,
                    'val': close_v,
                    'pnl': final_pnl,
                    'pnl_no_est': pnl_no_est,
                    'backfilled': False,
                    'settled': rec.get('valuation_tier') == 'official_nav',
                }
                if pts_sorted[-1]['ts'] >= doc_final_ts:
                    pts_sorted[-1] = reconciled_pt
                else:
                    pts_sorted.append(reconciled_pt)
                    ts_set.add(doc_final_ts)

        # Strict opening FX (verified non-None earlier when cur != disp; NEVER fall back to 1!)
        r0 = Decimal(1) if cur == disp else fx_mod.cross_rate(cur, disp, fx_open_rates)
        r1_check = Decimal(1) if cur == disp else fx_mod.cross_rate(cur, disp, fx_cur_rates)
        if r0 is None or r1_check is None:
            missing_fx_currencies.add(cur)
            continue

        # Pre-resolve explicit capital flows at their EXACT real execution timestamps within [day_start_ts, doc_final_ts]
        explicit_flows: list[tuple[int, Decimal, Decimal]] = []  # (ts, orig_amt, disp_amt)
        for fl in sorted((rec.get('capital_flows') or []), key=lambda f: int(f.get('ts') or 0)):
            f_ts = int(fl.get('ts') or day_start_ts)
            if f_ts < day_start_ts or f_ts > doc_final_ts:
                continue
            f_orig = _d(fl.get('amount'))
            if f_orig == 0:
                continue
            fl_fx_rates, _, fl_fx_est = _lookup_point_fx(
                f_ts, day_start_ts, doc_fx_steps,
                fx_open_rates, fx_open_date, fx_cur_rates, fx_cur_date, fx_cutoff_ts, rates_differ,
            )
            r_fl = Decimal(1) if cur == disp else fx_mod.cross_rate(cur, disp, fl_fx_rates)
            if r_fl is None:
                r_fl = r0
                fl_fx_est = True
            if fl_fx_est:
                any_flow_fx_estimated = True
            explicit_flows.append((f_ts, f_orig, f_orig * r_fl))

        asset_states.append({
            'rec': rec,
            'currency': cur,
            'category': str(rec.get('category') or 'equity'),
            'is_feeder_est': bool(rec.get('is_feeder_est')),
            'r0': r0,
            'r1': r1_check,
            'open_val': open_v,
            'open_val_disp': open_v * r0,
            'close_val_no_est': close_v_no_est,
            'pnl_no_est': pnl_no_est,
            'pts': pts_sorted,
            'ptr': 0,
            'flows': explicit_flows,
            'flow_ptr': 0,
            'cur_val': open_v,
            'cur_pnl': Decimal(0),
            'cur_pnl_no_est': Decimal(0),
            'cum_flow_orig': Decimal(0),
            'cum_flow_disp': Decimal(0),
        })

    sorted_ts = sorted(ts_set)
    sub_points: list[dict[str, Any]] = []
    any_point_fx_estimated = any_flow_fx_estimated
    seq_idx = 0

    for idx_t, ts in enumerate(sorted_ts):
        dt_bj = datetime.fromtimestamp(ts, timezone.utc).astimezone(BJ_TZ)
        pt_fx_rates, pt_fx_date, pt_fx_est = _lookup_point_fx(
            ts, day_start_ts, doc_fx_steps,
            fx_open_rates, fx_open_date, fx_cur_rates, fx_cur_date, fx_cutoff_ts, rates_differ,
        )
        if pt_fx_est:
            any_point_fx_estimated = True

        advanced_backfilled: list[bool] = []
        tot_open_disp = Decimal(0)
        tot_mv_disp = Decimal(0)
        tot_mv_no_est_disp = Decimal(0)
        tot_flow_disp = Decimal(0)
        cn_pnl_disp = Decimal(0)
        eq_pnl_disp = Decimal(0)
        cr_pnl_disp = Decimal(0)

        for st in asset_states:
            cur = st['currency']
            rt = Decimal(1) if cur == disp else fx_mod.cross_rate(cur, disp, pt_fx_rates)
            if rt is None:
                # Never fabricate 1.0 for cross-currency; fall back to verified opening FX & flag estimated!
                rt = st['r0']
                pt_fx_est = True
                any_point_fx_estimated = True

            # 1. Advance explicit trade capital flows at their EXACT real execution timestamps
            while st['flow_ptr'] < len(st['flows']) and st['flows'][st['flow_ptr']][0] <= ts:
                _, fl_orig, fl_disp = st['flows'][st['flow_ptr']]
                st['flow_ptr'] += 1
                st['cum_flow_orig'] += fl_orig
                st['cum_flow_disp'] += fl_disp

            # 2. Advance real per-asset observations
            while st['ptr'] < len(st['pts']) and st['pts'][st['ptr']]['ts'] <= ts:
                obs = st['pts'][st['ptr']]
                st['ptr'] += 1
                st['cur_val'] = obs['val']
                st['cur_pnl'] = obs['pnl']
                if obs.get('pnl_no_est') is not None:
                    st['cur_pnl_no_est'] = obs['pnl_no_est']
                elif not st['is_feeder_est']:
                    st['cur_pnl_no_est'] = st['cur_pnl']
                else:
                    st['cur_pnl_no_est'] = st['pnl_no_est']
                advanced_backfilled.append(bool(obs['backfilled']))
                # Residual reconciliation ONLY if an asset had unenumerated capital change (e.g. legacy doc without capital_flows)
                if not st['flows']:
                    new_flow_orig = st['cur_val'] - st['open_val'] - st['cur_pnl']
                    delta_flow_orig = new_flow_orig - st['cum_flow_orig']
                    if delta_flow_orig != 0:
                        st['cum_flow_orig'] = new_flow_orig
                        st['cum_flow_disp'] += delta_flow_orig * rt

            with localcontext() as ctx:
                ctx.prec = 48
                mv_i_disp = st['cur_val'] * rt
                # Baseline "基金维持昨值" strips feeder proxy price PnL while keeping buy fees, confirmed sell PnL, capital flows & FX
                if st['is_feeder_est']:
                    active_pnl_no_est = st['cur_pnl_no_est'] if st['ptr'] > 0 else (st['pnl_no_est'] if st['flow_ptr'] > 0 else Decimal(0))
                    mv_no_est_i = (st['open_val'] + st['cum_flow_orig'] + active_pnl_no_est) * rt
                else:
                    mv_no_est_i = mv_i_disp
                pnl_i_disp = st['cur_pnl'] * rt

                tot_open_disp += st['open_val_disp']
                tot_mv_disp += mv_i_disp
                tot_mv_no_est_disp += mv_no_est_i
                tot_flow_disp += st['cum_flow_disp']
                if st['category'] == 'cn_fund':
                    cn_pnl_disp += pnl_i_disp
                elif st['category'] == 'crypto':
                    cr_pnl_disp += pnl_i_disp
                else:
                    eq_pnl_disp += pnl_i_disp

        p_net_pnl_cmp = vc.compute_cross_currency_pnl_components(
            open_val_orig=tot_open_disp,
            close_val_orig=tot_mv_disp,
            flow_orig=tot_flow_disp,
            rate_open=Decimal(1),
            rate_close=Decimal(1),
            rate_flow=Decimal(1),
        )
        p_net = p_net_pnl_cmp['net_pnl']
        p_net_no_est = tot_mv_no_est_disp - tot_open_disp - tot_flow_disp
        p_price_pnl = cn_pnl_disp + eq_pnl_disp + cr_pnl_disp
        p_fx_pnl = p_net - p_price_pnl
        pt_is_backfilled = bool(idx_t > 0 and advanced_backfilled and all(advanced_backfilled))
        seq_idx += 1

        sub_points.append({
            'seq': seq_idx,
            'ts': ts,
            't': dt_bj.strftime('%H:%M'),
            'net_pnl': _fmt(p_net, 6) or '0',
            'total_assets': (_fmt(tot_mv_disp, 6) or '0') if is_complete_selection else None,
            'covered_total_assets': _fmt(tot_mv_disp, 6) or '0',
            'net_pnl_no_fund_est': _fmt(p_net_no_est, 6) or '0',
            'total_assets_no_fund_est': (_fmt(tot_mv_no_est_disp, 6) or '0') if is_complete_selection else None,
            'cn_fund': _fmt(cn_pnl_disp, 6) or '0',
            'equity': _fmt(eq_pnl_disp, 6) or '0',
            'crypto': _fmt(cr_pnl_disp, 6) or '0',
            'fx': _fmt(p_fx_pnl, 6) or '0',
            'net_flow': _fmt(tot_flow_disp, 6) or '0',
            'backfilled': pt_is_backfilled,
            'is_partial': not is_complete_selection,
            'fx_estimated': pt_fx_est,
            'marker': None,
            'fx_as_of_date': pt_fx_date,
        })

    # Annotate true active-session gaps STRICTLY for the selected assets' active markets!
    gap_segments: list[dict[str, Any]] = []
    if annotate_gaps_fn is not None:
        gap_segments = annotate_gaps_fn(sub_points, target_day, selected_active_markets)
    else:
        for p in sub_points:
            p['gap_before'] = False
            p['gap_from_ts'] = None
            p['gap_duration_sec'] = None
            p['gap_active_sec'] = None
    backfilled_count = sum(1 for p in sub_points if p.get('backfilled'))

    # Compute final per-asset summary rows strictly matching the final point
    final_fx_rates = fx_cur_rates
    total_covered_mv_disp = Decimal(0)
    total_covered_open_disp = Decimal(0)
    total_covered_flow_disp = Decimal(0)
    total_covered_mv_no_est_disp = Decimal(0)
    total_cn_disp = Decimal(0)
    total_eq_disp = Decimal(0)
    total_cr_disp = Decimal(0)
    raw_asset_rows: list[tuple[dict[str, Any], Decimal]] = []

    for st in asset_states:
        rec = st['rec']
        cur = st['currency']
        r1 = st['r1']
        mv_d = st['cur_val'] * r1
        open_d = st['open_val_disp']
        flow_d = st['cum_flow_disp']
        price_d = st['cur_pnl'] * r1
        tot_pnl_d = mv_d - open_d - flow_d
        fx_d = tot_pnl_d - price_d
        active_pnl_no_est = st['cur_pnl_no_est'] if st['ptr'] > 0 else (st['pnl_no_est'] if st['flow_ptr'] > 0 else Decimal(0))
        mv_no_est_d = (st['open_val'] + st['cum_flow_orig'] + active_pnl_no_est) * r1 if st['is_feeder_est'] else mv_d

        total_covered_mv_disp += mv_d
        total_covered_open_disp += open_d
        total_covered_flow_disp += flow_d
        total_covered_mv_no_est_disp += mv_no_est_d
        if st['category'] == 'cn_fund':
            total_cn_disp += price_d
        elif st['category'] == 'crypto':
            total_cr_disp += price_d
        else:
            total_eq_disp += price_d

        raw_asset_rows.append((
            {
                'asset_key': rec['asset_key'],
                'symbol': rec['symbol'],
                'currency': cur,
                'display_currency': disp,
                'market': rec.get('market') or '',
                'asset_type': rec.get('asset_type') or 'stock',
                'category': st['category'],
                'valuation_tier': rec.get('valuation_tier') or 'market_quote',
                'valuation_label': rec.get('valuation_label') or '',
                'is_unvalued': False,
                'unvalued_reason': None,
                'market_value': _fmt(st['cur_val'], 4),
                'market_value_display': _fmt(mv_d, 4),
                'opening_value_display': _fmt(open_d, 4),
                'pnl': _fmt(st['cur_pnl'], 6),
                'pnl_display': _fmt(price_d, 6),
                'total_pnl_display': _fmt(tot_pnl_d, 6),
                'fx_pnl_display': _fmt(fx_d, 6),
                'net_capital_flow_display': _fmt(flow_d, 6),
                'latest_quote_at': rec.get('latest_quote_at'),
                'warning': rec.get('warning'),
            },
            mv_d,
        ))

    selected_assets_out: list[dict[str, Any]] = []
    for row_obj, mv_d in raw_asset_rows:
        w_pct = None
        if total_covered_mv_disp > 0 and is_complete_selection:
            with localcontext() as ctx:
                ctx.prec = 24
                w_pct = decimal_text(((mv_d / total_covered_mv_disp) * Decimal('100')).quantize(Decimal('0.1')))
        selected_assets_out.append({**row_obj, 'weight_pct': w_pct})

    for u in unvalued_items:
        selected_assets_out.append({
            'asset_key': u['asset_key'],
            'symbol': u['symbol'],
            'currency': u['currency'],
            'display_currency': disp,
            'market': str((current_by_key.get(u['asset_key']) or {}).get('market') or ''),
            'asset_type': str((current_by_key.get(u['asset_key']) or {}).get('asset_type') or 'stock'),
            'category': 'unknown',
            'valuation_tier': 'unvalued',
            'valuation_label': '未计价',
            'is_unvalued': True,
            'unvalued_reason': u['reason'],
            'market_value': u.get('known_value'),
            'market_value_display': None,
            'opening_value_display': None,
            'pnl': None,
            'pnl_display': None,
            'total_pnl_display': None,
            'fx_pnl_display': None,
            'net_capital_flow_display': None,
            'weight_pct': None,
            'latest_quote_at': None,
            'warning': u['reason'],
        })

    covered_net_pnl = total_covered_mv_disp - total_covered_open_disp - total_covered_flow_disp
    covered_net_pnl_no_est = total_covered_mv_no_est_disp - total_covered_open_disp - total_covered_flow_disp
    covered_price_pnl = total_cn_disp + total_eq_disp + total_cr_disp
    covered_fx_pnl = covered_net_pnl - covered_price_pnl

    feeder_cnt = sum(1 for st in asset_states if st['is_feeder_est'])
    carry_cnt = sum(1 for st in asset_states if st['rec'].get('valuation_tier') == 'carry_nav')
    official_nav_cnt = sum(1 for st in asset_states if st['rec'].get('valuation_tier') == 'official_nav')

    cal_degraded = bool(stored_doc.get('calendar_degraded'))
    cal_alerts = market_sessions.get_calendar_coverage_alerts(target_day)
    if not is_complete_selection:
        status = 'partial'
        if unvalued_items:
            bad_syms = '、'.join(sorted({u['symbol'] for u in unvalued_items if u.get('symbol')}))
            status_label = f'所选部分标的缺失（{bad_syms}），合计市值与完整盈亏暂不可用'
        else:
            status_label = f'所选部分币种缺少汇率（{", ".join(missing_fx_list)}），合计暂不可用'
    elif cal_degraded:
        status = 'degraded'
        status_label = '日历越界降级运行（禁止正式结算）'
    elif stale_warnings:
        status = 'degraded'
        status_label = '所选部分报价延迟（已沿用可信值）'
    elif feeder_cnt > 0:
        status = 'estimated'
        status_label = f'子组合实时估算（含 {feeder_cnt} 只联接估算）'
    elif not has_any_intraday_pts:
        if official_nav_cnt == len(asset_states):
            status = 'settled'
            status_label = '所选基金官方净值已确认（无盘中分时）'
        elif carry_cnt == len(asset_states):
            status = 'provisional' if is_today else 'settled'
            status_label = '所选均为日更/休市基金（沿用最近净值，盘中无分时波动）'
        else:
            status = 'provisional' if is_today else 'settled'
            status_label = '所选标的当前休市/仅日更（沿用最近估值，无盘中分时）'
    elif is_today:
        status = 'provisional'
        status_label = '子组合实时跟踪'
    else:
        status = 'settled'
        status_label = '子组合当日已结算'

    return {
        **base_meta,
        'mode': active_mode,
        'available_modes': available_modes,
        'status': status,
        'status_label': status_label,
        'is_complete_selection': is_complete_selection,
        'total_market_value': _fmt(total_covered_mv_disp, 6) if is_complete_selection else None,
        'total_market_value_no_fund_est': _fmt(total_covered_mv_no_est_disp, 6) if is_complete_selection else None,
        'opening_market_value': _fmt(total_covered_open_disp, 6) if is_complete_selection else None,
        'net_pnl': _fmt(covered_net_pnl, 6) if is_complete_selection else None,
        'net_pnl_no_fund_est': _fmt(covered_net_pnl_no_est, 6) if is_complete_selection else None,
        'price_pnl': _fmt(covered_price_pnl, 6) if is_complete_selection else None,
        'fx_pnl': _fmt(covered_fx_pnl, 6) if is_complete_selection else None,
        'net_capital_flow': _fmt(total_covered_flow_disp, 6) if is_complete_selection else None,
        'covered_market_value': _fmt(total_covered_mv_disp, 6),
        'covered_net_pnl': _fmt(covered_net_pnl, 6),
        'covered_price_pnl': _fmt(covered_price_pnl, 6),
        'breakdown': {
            'cn_fund': _fmt(total_cn_disp, 6) or '0',
            'equity': _fmt(total_eq_disp, 6) or '0',
            'crypto': _fmt(total_cr_disp, 6) or '0',
            'fx': _fmt(covered_fx_pnl, 6) or '0',
        },
        'selected_assets': selected_assets_out,
        'fund_details': selected_fund_details,
        'unvalued_items': unvalued_items,
        'missing_fx_currencies': missing_fx_list,
        'points': sub_points,
        'data_quality': {
            'latest_quote_at': max(quote_times) if quote_times else None,
            'sampled_at': stored_doc.get('updated_at'),
            'fx_open_date': fx_open_date,
            'fx_close_date': fx_cur_date,
            'fx_is_estimated': bool(fx_open_doc.get('is_estimated') or fx_close_doc.get('is_estimated') or any_point_fx_estimated),
            'flow_fx_estimated': any_flow_fx_estimated,
            'stale_warnings': stale_warnings,
            'backfilled_count': backfilled_count,
            'gap_segments': gap_segments,
            'has_feeder_funds': feeder_cnt > 0,
            'has_intraday_series': has_any_intraday_pts,
            'calendar_degraded': cal_degraded,
            'settlement_allowed': not cal_degraded,
            'calendar_alerts': cal_alerts,
        },
    }
