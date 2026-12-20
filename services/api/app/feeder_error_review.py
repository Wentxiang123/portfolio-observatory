"""30-day CN ETF-feeder estimation error review, persistence, and automatic sample accumulation.

Implements P1 Item 1 from 组合实时收益图方案_v1.md (Sections 4, 5, 6):
- Aligns official CN fund NAV returns with target ETF returns by exact (fund_code, trading_date),
  deduplicating per (fund_code, date).
- Strict closing-price rules:
  * A live closing estimate (`live_estimate`) is ONLY captured AFTER A-share close (>=15:00 BJ on
    target_day or later) AND only from a verified completed closing quote (>=14:59:59 / >=15:00,
    or exact completed 14:55 5m bar after 15:00). Intraday pre-close prices (14:40/14:45/14:50 or
    an unfinished 14:55-14:59 bar) are NEVER treated as closing estimates.
  * Historical backtests (`backtest_close`) strictly prioritize unadjusted official daily closes
    (`interval=1d` `quote.close`). If both official daily close and completed intraday close exist
    and diverge by >0.5% (data/adjustment conflict), that day is skipped rather than polluting stats.
- Daily-close prefetch NEVER blocks live sampling or page opens: live sampling only reads warm
  in-memory caches; cold daily-close backfill runs in a deduplicated background thread (12h TTL).
- Compares raw unadjusted price mode vs ex-dividend-adjusted mode in percentage points (pp / 百分点).
- Never pads missing data or includes pure-bond / proxy-disabled funds as samples.
- Strictly keeps fixed model ratio (default 0.95 or user override) with ZERO auto-tuning.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta
from decimal import Decimal, localcontext
from threading import Lock, Thread
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import sessionmaker

from .db import Session, Setting, request_owner
from . import pnl_calendar as cal
from . import valuation_core as vc
from .manual_holdings import decimal_text

BJ_TZ = ZoneInfo('Asia/Shanghai')
REVIEW_PREFIX = 'feeder_est_review'
REVIEW_SCHEMA_VERSION = 1
DEFAULT_WINDOW_DAYS = 30
MAX_STORED_DAYS = 90
DAILY_BACKFILL_COOLDOWN_SEC = 12 * 3600
BIAS_NEUTRAL_THRESHOLD_PP = Decimal('0.005')
DAILY_INTRADAY_CONFLICT_TOL = Decimal('0.005')  # >0.5% discrepancy between daily & intraday close -> conflict skip

_BG_BACKFILL_LOCK = Lock()
_BG_BACKFILL_INFLIGHT: set[str] = set()


def review_setting_key(owner: str) -> str:
    return f'{REVIEW_PREFIX}:{owner}'


def _d(val: Any) -> Decimal | None:
    return vc.to_decimal(val)


def _fmt_pp(val: Decimal | None, places: int = 3) -> str | None:
    if val is None:
        return None
    q = Decimal(10) ** -places
    return decimal_text(val.quantize(q))


def _upsert_setting(session, key: str, value: dict[str, Any]) -> None:
    stmt = (
        pg_insert(Setting)
        .values(key=key, value=value)
        .on_conflict_do_update(index_elements=[Setting.key], set_={'value': value})
    )
    session.execute(stmt)


def _empty_store() -> dict[str, Any]:
    return {
        'schema': REVIEW_SCHEMA_VERSION,
        'updated_at': None,
        'samples': {},
        'pending_close_estimates': {},
        'last_daily_backfill_at': {},
        'skipped_conflicts': {},
    }


def load_review_store(session, owner: str) -> dict[str, Any]:
    """Strictly read-only DB load of persisted feeder estimation review samples (zero network)."""
    row = session.get(Setting, review_setting_key(owner))
    if not row or not isinstance(row.value, dict) or row.value.get('schema') != REVIEW_SCHEMA_VERSION:
        return _empty_store()
    val = row.value
    return {
        'schema': REVIEW_SCHEMA_VERSION,
        'updated_at': val.get('updated_at'),
        'samples': {
            str(fc): dict(dmap)
            for fc, dmap in (val.get('samples') or {}).items()
            if isinstance(dmap, dict)
        },
        'pending_close_estimates': {
            str(fc): dict(dmap)
            for fc, dmap in (val.get('pending_close_estimates') or {}).items()
            if isinstance(dmap, dict)
        },
        'last_daily_backfill_at': dict(val.get('last_daily_backfill_at') or {}),
        'skipped_conflicts': {
            str(fc): dict(dmap)
            for fc, dmap in (val.get('skipped_conflicts') or {}).items()
            if isinstance(dmap, dict)
        },
    }


def save_review_store(session, owner: str, store: dict[str, Any], *, ref_day: date) -> None:
    cutoff_str = (ref_day - timedelta(days=MAX_STORED_DAYS)).isoformat()
    pruned_samples: dict[str, dict[str, Any]] = {}
    for fc, dmap in (store.get('samples') or {}).items():
        if not isinstance(dmap, dict):
            continue
        kept = {d_str: rec for d_str, rec in dmap.items() if d_str >= cutoff_str and isinstance(rec, dict)}
        if kept:
            pruned_samples[fc] = kept

    pruned_pending: dict[str, dict[str, Any]] = {}
    for fc, dmap in (store.get('pending_close_estimates') or {}).items():
        if not isinstance(dmap, dict):
            continue
        kept = {d_str: rec for d_str, rec in dmap.items() if d_str >= cutoff_str and isinstance(rec, dict)}
        if kept:
            pruned_pending[fc] = kept

    pruned_conflicts: dict[str, dict[str, Any]] = {}
    for fc, dmap in (store.get('skipped_conflicts') or {}).items():
        if not isinstance(dmap, dict):
            continue
        kept = {d_str: rec for d_str, rec in dmap.items() if d_str >= cutoff_str and isinstance(rec, dict)}
        if kept:
            pruned_conflicts[fc] = kept

    payload = {
        'schema': REVIEW_SCHEMA_VERSION,
        'updated_at': cal.now().isoformat(),
        'samples': pruned_samples,
        'pending_close_estimates': pruned_pending,
        'last_daily_backfill_at': dict(store.get('last_daily_backfill_at') or {}),
        'skipped_conflicts': pruned_conflicts,
    }
    _upsert_setting(session, review_setting_key(owner), payload)
    store['updated_at'] = payload['updated_at']
    store['samples'] = pruned_samples
    store['pending_close_estimates'] = pruned_pending
    store['skipped_conflicts'] = pruned_conflicts


def is_verifiable_close_bar(bar_dt_bj: datetime, target_day: date, captured_bj: datetime) -> bool:
    """Strict verification that a quote is a genuine completed A-share closing price for `target_day`.

    Rules:
    1. Must be observed AFTER A-share close: captured_bj >= target_day 15:00:00 BJ.
    2. Quote timestamp must be on `target_day` AND represent a completed closing print:
       - Either bar_dt_bj >= 14:59:59 (completed 14:55 5m bar end 14:59:59.999999 or 15:00 closing print),
       - Or exact 5m closing-candle start 14:55:00.000000 (verified completed because captured_bj >= 15:00:00).
    3. Any earlier intraday quote (e.g. 14:40, 14:45, 14:50, or an unfinished 14:57/14:58 tick) is REJECTED!
    """
    bar_bj = bar_dt_bj.astimezone(BJ_TZ)
    cap_bj = captured_bj.astimezone(BJ_TZ)
    if bar_bj.date() != target_day:
        return False
    close_cutoff = datetime(target_day.year, target_day.month, target_day.day, 15, 0, 0, tzinfo=BJ_TZ)
    if cap_bj < close_cutoff:
        return False
    completed_end = datetime(target_day.year, target_day.month, target_day.day, 14, 59, 59, tzinfo=BJ_TZ)
    if bar_bj >= completed_end:
        return True
    # Exact 14:55:00 start-of-candle timestamp (already verified cap_bj >= 15:00:00 above so candle completed)
    if bar_bj.hour == 14 and bar_bj.minute == 55 and bar_bj.second == 0 and bar_bj.microsecond == 0:
        return True
    return False


def _make_sample_record(
    *,
    fund_code: str,
    symbol: str,
    target_day: date,
    prev_nav_date: date,
    proxy_symbol: str,
    ratio: Decimal,
    sample_source: str,
    official_nav: Decimal,
    prev_nav: Decimal,
    est_adj_ret_pct: Decimal,
    est_raw_ret_pct: Decimal,
    ex_div_amount: Decimal,
    ex_div_source: str | None,
    proxy_close: Decimal | None,
    proxy_prev_close: Decimal | None,
    proxy_last_time: str | None,
    captured_at: str | None,
    settled_at: str | None,
    price_basis: str = 'daily_unadjusted',
) -> dict[str, Any]:
    with localcontext() as ctx:
        ctx.prec = 36
        official_ret_pct = (official_nav / prev_nav - Decimal('1')) * Decimal('100')
        err_adj = est_adj_ret_pct - official_ret_pct
        err_raw = est_raw_ret_pct - official_ret_pct
    return {
        'fund_code': fund_code,
        'symbol': symbol,
        'date': target_day.isoformat(),
        'prev_nav_date': prev_nav_date.isoformat(),
        'proxy_symbol': proxy_symbol,
        'ratio': decimal_text(ratio),
        'sample_source': sample_source,  # 'live_estimate' | 'backtest_close'
        'price_basis': price_basis,      # 'live_close_quote' | 'daily_unadjusted' | 'intraday_completed_close'
        'official_nav': decimal_text(official_nav),
        'prev_nav': decimal_text(prev_nav),
        'official_ret_pct': _fmt_pp(official_ret_pct, 4),
        'est_adj_ret_pct': _fmt_pp(est_adj_ret_pct, 4),
        'est_raw_ret_pct': _fmt_pp(est_raw_ret_pct, 4),
        'error_adj_pp': _fmt_pp(err_adj, 4),
        'abs_error_adj_pp': _fmt_pp(abs(err_adj), 4),
        'error_raw_pp': _fmt_pp(err_raw, 4),
        'abs_error_raw_pp': _fmt_pp(abs(err_raw), 4),
        'ex_div_amount': decimal_text(ex_div_amount) if ex_div_amount > 0 else '0',
        'ex_div_source': ex_div_source,
        'proxy_close': decimal_text(proxy_close) if proxy_close is not None else None,
        'proxy_prev_close': decimal_text(proxy_prev_close) if proxy_prev_close is not None else None,
        'proxy_last_time': proxy_last_time,
        'captured_at': captured_at,
        'settled_at': settled_at,
    }


def _get_warm_daily_closes(proxy_sym: str) -> dict[date, Decimal]:
    """Read ONLY already-cached unadjusted daily closes in memory (0ms, zero network)."""
    hit = cal.get_yahoo_daily_close_cache_entry(proxy_sym.strip().upper())
    if not hit:
        return {}
    if (cal.now() - hit[0]).total_seconds() >= cal.YAHOO_DAILY_CLOSE_TTL_SEC:
        return {}
    return dict(hit[1])


def accumulate_feeder_review_samples(
    session,
    owner: str,
    *,
    target_day: date,
    fund_details: list[dict[str, Any]],
    close_estimate_metas: list[dict[str, Any]],
    fund_cache: dict[str, list[tuple[date, Decimal]] | Exception],
    yahoo_cache: dict[str, tuple[list[tuple[datetime, Decimal]], Decimal | None] | Exception],
    daily_closes_by_symbol: dict[str, dict[date, Decimal]] | None = None,
) -> dict[str, Any]:
    """Non-blocking accumulation of live closing estimates & historical daily-close backtest samples.

    NEVER performs synchronous network fetches (reads only already-fetched `fund_cache`, `yahoo_cache`,
    warm `_YAHOO_DAILY_CLOSE_CACHE`, or explicitly pre-fetched `daily_closes_by_symbol`).
    """
    store = load_review_store(session, owner)
    now_bj = cal.bj_now()
    now_iso = now_bj.isoformat()
    changed = False

    # 1. Capture verifiable live closing estimates ONLY after 15:00 BJ with completed closing bar
    for meta in close_estimate_metas:
        fcode = str(meta.get('fund_code') or '')
        d_str = str(meta.get('date') or '')
        p_time_iso = meta.get('proxy_last_time')
        p_dt = vc.parse_iso_bj(p_time_iso)
        try:
            d_obj = date.fromisoformat(d_str)
        except ValueError:
            continue
        if not fcode or p_dt is None:
            continue
        if int(meta.get('chained_days') or 0) != 0:
            continue
        if not is_verifiable_close_bar(p_dt, d_obj, now_bj):
            continue
        pend_map = store['pending_close_estimates'].setdefault(fcode, {})
        existing_p = pend_map.get(d_str)
        if existing_p is None or str(existing_p.get('proxy_last_time') or '') <= str(p_time_iso or ''):
            pend_map[d_str] = {
                'fund_code': fcode,
                'symbol': meta.get('symbol') or fcode,
                'date': d_str,
                'prev_nav_date': meta.get('prev_nav_date'),
                'proxy_symbol': meta.get('proxy_symbol'),
                'ratio': meta.get('ratio'),
                'est_adj_ret_pct': meta.get('est_adj_ret_pct'),
                'est_raw_ret_pct': meta.get('est_raw_ret_pct'),
                'ex_div_amount': meta.get('ex_div_amount') or '0',
                'ex_div_source': meta.get('ex_div_source'),
                'proxy_close': meta.get('proxy_close'),
                'proxy_prev_close': meta.get('proxy_prev_close'),
                'proxy_last_time': p_time_iso,
                'captured_at': now_iso,
            }
            changed = True

    # 2. Pair pending live closing estimates once official NAVs for BOTH date and prev_nav_date exist
    for fcode, pend_map in list(store['pending_close_estimates'].items()):
        navs_hit = fund_cache.get(fcode)
        if not isinstance(navs_hit, list) or not navs_hit:
            continue
        nav_map = dict(navs_hit)
        for d_str, p_rec in list(pend_map.items()):
            try:
                d_obj = date.fromisoformat(d_str)
                prev_d = date.fromisoformat(str(p_rec.get('prev_nav_date') or ''))
            except ValueError:
                continue
            if d_obj not in nav_map or prev_d not in nav_map:
                continue
            if cal.cn_trading_days_between(prev_d, d_obj):
                continue
            nav_cur = nav_map[d_obj]
            nav_prev = nav_map[prev_d]
            est_adj = _d(p_rec.get('est_adj_ret_pct'))
            est_raw = _d(p_rec.get('est_raw_ret_pct'))
            ratio = _d(p_rec.get('ratio')) or Decimal('0.95')
            if nav_prev <= 0 or nav_cur <= 0 or est_adj is None or est_raw is None:
                continue
            sample = _make_sample_record(
                fund_code=fcode,
                symbol=str(p_rec.get('symbol') or fcode),
                target_day=d_obj,
                prev_nav_date=prev_d,
                proxy_symbol=str(p_rec.get('proxy_symbol') or ''),
                ratio=ratio,
                sample_source='live_estimate',
                official_nav=nav_cur,
                prev_nav=nav_prev,
                est_adj_ret_pct=est_adj,
                est_raw_ret_pct=est_raw,
                ex_div_amount=_d(p_rec.get('ex_div_amount')) or Decimal(0),
                ex_div_source=p_rec.get('ex_div_source'),
                proxy_close=_d(p_rec.get('proxy_close')),
                proxy_prev_close=_d(p_rec.get('proxy_prev_close')),
                proxy_last_time=p_rec.get('proxy_last_time'),
                captured_at=p_rec.get('captured_at'),
                settled_at=now_iso,
                price_basis='live_close_quote',
            )
            store['samples'].setdefault(fcode, {})[d_str] = sample
            del pend_map[d_str]
            changed = True

    # 3. Historical backtest accumulation: STRICTLY prioritize unadjusted official daily closes!
    window_start = target_day - timedelta(days=DEFAULT_WINDOW_DAYS + 5)
    seen_codes: set[str] = set()
    for fd in fund_details:
        fcode = str(fd.get('fund_code') or '').strip()
        if not fcode or fcode in seen_codes:
            continue
        seen_codes.add(fcode)
        proxy_cfg = cal.get_effective_fund_proxy(session, owner, fcode)
        if not proxy_cfg or not proxy_cfg.get('proxy_symbol'):
            continue  # Pure bond / disabled proxy -> NEVER pad samples!
        proxy_sym = str(proxy_cfg['proxy_symbol']).strip().upper()
        ratio = _d(proxy_cfg.get('ratio')) or Decimal('0.95')
        navs_hit = fund_cache.get(fcode)
        if not isinstance(navs_hit, list) or len(navs_hit) < 2:
            continue

        # A. Official unadjusted daily closes (highest priority for backtest!)
        daily_closes: dict[date, Decimal] = {}
        if daily_closes_by_symbol and proxy_sym in daily_closes_by_symbol:
            daily_closes.update(daily_closes_by_symbol[proxy_sym])
        else:
            daily_closes.update(_get_warm_daily_closes(proxy_sym))

        # B. Verified completed intraday close bars (ONLY fallback when daily close absent, + cross-check conflict!)
        intraday_closes: dict[date, Decimal] = {}
        intraday_close_times: dict[date, str] = {}
        y_hit = yahoo_cache.get(proxy_sym)
        if isinstance(y_hit, tuple) and y_hit[0]:
            bars_by_day: dict[date, list[tuple[datetime, Decimal]]] = {}
            for dt_bj, px in y_hit[0]:
                bars_by_day.setdefault(dt_bj.date(), []).append((dt_bj, px))
            for bd, blist in bars_by_day.items():
                last_dt, last_px = blist[-1]
                if is_verifiable_close_bar(last_dt, bd, now_bj):
                    intraday_closes[bd] = last_px
                    intraday_close_times[bd] = last_dt.isoformat()

        # Also cross-check previously persisted intraday-only backtest prices against newly arrived daily closes
        # (even if yahoo_cache no longer retains that older day's intraday bars!).
        existing_f_samples = store['samples'].get(fcode) or {}
        for s_date_str, s_rec in existing_f_samples.items():
            if not isinstance(s_rec, dict):
                continue
            if s_rec.get('sample_source') != 'backtest_close' or s_rec.get('price_basis') != 'intraday_completed_close':
                continue
            if str(s_rec.get('proxy_symbol') or '').strip().upper() != proxy_sym:
                continue
            try:
                sd = date.fromisoformat(s_date_str)
                sp = _d(s_rec.get('proxy_close'))
                if sp is not None and sp > 0 and sd not in intraday_closes:
                    intraday_closes[sd] = sp
            except ValueError:
                pass
            try:
                pd_str = str(s_rec.get('prev_nav_date') or '')
                if pd_str:
                    pd_d = date.fromisoformat(pd_str)
                    pp = _d(s_rec.get('proxy_prev_close'))
                    if pp is not None and pp > 0 and pd_d not in intraday_closes:
                        intraday_closes[pd_d] = pp
            except ValueError:
                pass

        # Merge with strict priority (daily > verified intraday) + detect daily-vs-intraday conflicts (>0.5%)
        etf_closes: dict[date, tuple[Decimal, str]] = {}
        conflict_days: dict[date, str] = {}
        all_price_days = set(daily_closes.keys()) | set(intraday_closes.keys())
        for bd in all_price_days:
            if bd > target_day:
                continue
            d_px = daily_closes.get(bd)
            i_px = intraday_closes.get(bd)
            if d_px is not None and i_px is not None and d_px > 0:
                rel_diff = abs(d_px - i_px) / d_px
                if rel_diff > DAILY_INTRADAY_CONFLICT_TOL:
                    conflict_days[bd] = (
                        f'目标 ETF ({proxy_sym}) 在 {bd.isoformat()} 日线收盘价 ({decimal_text(d_px)}) '
                        f'与分时收盘价 ({decimal_text(i_px)}) 冲突（偏差 {(rel_diff * 100):.2f}%），已跳过不入样本'
                    )
                    continue
                etf_closes[bd] = (d_px, 'daily_unadjusted')
            elif d_px is not None:
                etf_closes[bd] = (d_px, 'daily_unadjusted')
            elif i_px is not None:
                etf_closes[bd] = (i_px, 'intraday_completed_close')

        if conflict_days:
            conflict_strs = {cd.isoformat() for cd in conflict_days}
            c_map = store['skipped_conflicts'].setdefault(fcode, {})
            for cd, creason in conflict_days.items():
                cd_str = cd.isoformat()
                entry = {'date': cd_str, 'proxy_symbol': proxy_sym, 'reason': creason}
                if c_map.get(cd_str) != entry:
                    c_map[cd_str] = entry
                    changed = True
            # Purge ALL previously persisted backtest_close samples affected by ANY conflicted day:
            # BOTH the conflicted day itself AND any following trading day whose prev_nav_date was that conflicted day!
            f_samples_existing = store['samples'].get(fcode)
            if isinstance(f_samples_existing, dict):
                for s_day_str, s_rec in list(f_samples_existing.items()):
                    if not isinstance(s_rec, dict) or s_rec.get('sample_source') != 'backtest_close':
                        continue
                    if str(s_rec.get('proxy_symbol') or '').strip().upper() != proxy_sym:
                        continue
                    prev_d_str = str(s_rec.get('prev_nav_date') or '')
                    if s_day_str in conflict_strs or prev_d_str in conflict_strs:
                        del f_samples_existing[s_day_str]
                        changed = True
                        if s_day_str not in conflict_strs and prev_d_str in conflict_strs:
                            dep_entry = {
                                'date': s_day_str,
                                'proxy_symbol': proxy_sym,
                                'reason': (
                                    f'前一交易日 ({prev_d_str}) 目标 ETF ({proxy_sym}) 日线与分时收盘价冲突，'
                                    f'次日基准不可信，已剔除受影响的回算样本'
                                ),
                            }
                            if c_map.get(s_day_str) != dep_entry:
                                c_map[s_day_str] = dep_entry
                                changed = True

        if len(etf_closes) < 2:
            continue

        navs_sorted = sorted(navs_hit, key=lambda pair: pair[0])
        f_samples = store['samples'].setdefault(fcode, {})
        for idx in range(1, len(navs_sorted)):
            d_prev, nav_prev = navs_sorted[idx - 1]
            d_cur, nav_cur = navs_sorted[idx]
            if d_cur < window_start or d_cur > target_day:
                continue
            if nav_prev <= 0 or nav_cur <= 0:
                continue
            if not cal.is_market_trading_day('CN_SH', d_cur):
                continue
            if cal.cn_trading_days_between(d_prev, d_cur):
                continue
            if d_prev in conflict_days or d_cur in conflict_days:
                if d_prev in conflict_days and d_cur not in conflict_days:
                    c_map = store['skipped_conflicts'].setdefault(fcode, {})
                    dep_entry = {
                        'date': d_cur.isoformat(),
                        'proxy_symbol': proxy_sym,
                        'reason': (
                            f'前一交易日 ({d_prev.isoformat()}) 目标 ETF ({proxy_sym}) 日线与分时收盘价冲突，'
                            f'次日基准不可信，已跳过不入样本'
                        ),
                    }
                    if c_map.get(d_cur.isoformat()) != dep_entry:
                        c_map[d_cur.isoformat()] = dep_entry
                        changed = True
                continue
            if d_prev not in etf_closes or d_cur not in etf_closes:
                continue

            d_str = d_cur.isoformat()
            existing_s = f_samples.get(d_str)
            # NEVER overwrite a genuine live_estimate sample with a backtest_close sample!
            if (
                existing_s is not None
                and existing_s.get('sample_source') == 'live_estimate'
                and str(existing_s.get('proxy_symbol') or '').upper() == proxy_sym
                and str(existing_s.get('ratio') or '') == decimal_text(ratio)
            ):
                continue

            ev = cal.get_etf_corporate_action(proxy_sym, d_cur, allow_fetch=False)
            if ev.get('conflict'):
                if existing_s is not None and existing_s.get('sample_source') == 'backtest_close':
                    del f_samples[d_str]
                    changed = True
                continue
            div_d: Decimal = ev.get('dividend') or Decimal(0)
            p_prev, prev_basis = etf_closes[d_prev]
            p_cur, cur_basis = etf_closes[d_cur]
            if p_prev <= 0 or p_cur <= 0:
                continue
            with localcontext() as ctx:
                ctx.prec = 36
                raw_ret = p_cur / p_prev - Decimal('1')
                adj_ret = (p_cur + div_d) / p_prev - Decimal('1')
                if div_d == 0 and abs(raw_ret) > cal.ANOMALOUS_ETF_RETURN_THRESHOLD:
                    if existing_s is not None and existing_s.get('sample_source') == 'backtest_close':
                        del f_samples[d_str]
                        changed = True
                    continue
                est_raw_pct = ratio * raw_ret * Decimal('100')
                est_adj_pct = ratio * adj_ret * Decimal('100')

            basis_used = 'daily_unadjusted' if (prev_basis == 'daily_unadjusted' and cur_basis == 'daily_unadjusted') else 'intraday_completed_close'
            rec = _make_sample_record(
                fund_code=fcode,
                symbol=str(fd.get('symbol') or fcode),
                target_day=d_cur,
                prev_nav_date=d_prev,
                proxy_symbol=proxy_sym,
                ratio=ratio,
                sample_source='backtest_close',
                official_nav=nav_cur,
                prev_nav=nav_prev,
                est_adj_ret_pct=est_adj_pct,
                est_raw_ret_pct=est_raw_pct,
                ex_div_amount=div_d,
                ex_div_source=ev.get('source'),
                proxy_close=p_cur,
                proxy_prev_close=p_prev,
                proxy_last_time=intraday_close_times.get(d_cur) if basis_used == 'intraday_completed_close' else None,
                captured_at=None,
                settled_at=now_iso,
                price_basis=basis_used,
            )
            if existing_s != rec:
                f_samples[d_str] = rec
                changed = True
            # Clear stale conflict marker once a clean sample succeeds for this date
            c_map_existing = store['skipped_conflicts'].get(fcode)
            if isinstance(c_map_existing, dict) and d_str in c_map_existing:
                del c_map_existing[d_str]
                changed = True

    if changed:
        save_review_store(session, owner, store, ref_day=target_day)
    return store


def trigger_background_daily_backfill(
    owner: str,
    target_day: date,
    fund_details: list[dict[str, Any]],
    fund_cache: dict[str, list[tuple[date, Decimal]] | Exception],
    yahoo_cache: dict[str, tuple[list[tuple[datetime, Decimal]], Decimal | None] | Exception],
) -> bool:
    """Kick off a deduplicated, 12h-throttled background thread to fetch 2mo unadjusted daily closes.

    NEVER blocks live sampling, GET requests, or POST /refresh.
    """
    proxy_syms: set[str] = set()
    for fd in fund_details:
        ps = str(fd.get('proxy_symbol') or '').strip().upper()
        if ps:
            proxy_syms.add(ps)
    if not proxy_syms:
        return False

    # Fast check: if all proxy symbols already have warm 12h daily close cache, no thread needed!
    need_syms = [ps for ps in sorted(proxy_syms) if not _get_warm_daily_closes(ps)]
    if not need_syms:
        return False

    with _BG_BACKFILL_LOCK:
        if owner in _BG_BACKFILL_INFLIGHT:
            return False
        _BG_BACKFILL_INFLIGHT.add(owner)

    fd_copy = [dict(fd) for fd in fund_details]
    fc_copy = {k: list(v) for k, v in fund_cache.items() if isinstance(v, list)}
    yc_copy = {k: (list(v[0]), v[1]) for k, v in yahoo_cache.items() if isinstance(v, tuple)}
    # Capture current SQLAlchemy bind so isolated test schemas NEVER leak into production DB after test teardown!
    bound_engine = Session.kw.get('bind')
    worker_session = sessionmaker(bound_engine, expire_on_commit=False) if bound_engine is not None else Session

    def _worker() -> None:
        token = request_owner.set(owner)
        try:
            fetched_daily: dict[str, dict[date, Decimal]] = {}
            for ps in need_syms:
                try:
                    dmap = cal.fetch_yahoo_daily_closes(ps, range_str='2mo')
                    if dmap:
                        fetched_daily[ps] = dmap
                except Exception:
                    continue
            if not fetched_daily:
                return
            with worker_session.begin() as s:
                store = accumulate_feeder_review_samples(
                    s,
                    owner,
                    target_day=target_day,
                    fund_details=fd_copy,
                    close_estimate_metas=[],
                    fund_cache=fc_copy,
                    yahoo_cache=yc_copy,
                    daily_closes_by_symbol=fetched_daily,
                )
                now_iso = cal.bj_now().isoformat()
                for ps in fetched_daily:
                    store['last_daily_backfill_at'][ps] = now_iso
                save_review_store(s, owner, store, ref_day=target_day)
        except Exception:
            pass
        finally:
            request_owner.reset(token)
            with _BG_BACKFILL_LOCK:
                _BG_BACKFILL_INFLIGHT.discard(owner)

    Thread(target=_worker, daemon=True, name=f'feeder-review-{owner[:8]}').start()
    return True


def build_feeder_error_review(
    store: dict[str, Any],
    fund_details: list[dict[str, Any]],
    *,
    as_of_day: date,
    window_days: int = DEFAULT_WINDOW_DAYS,
) -> dict[str, Any]:
    """Compute strictly read-only 30-day feeder estimation deviation summary in percentage points (pp)."""
    start_str = (as_of_day - timedelta(days=max(1, window_days) - 1)).isoformat()
    end_str = as_of_day.isoformat()
    all_samples = store.get('samples') or {}
    all_conflicts = store.get('skipped_conflicts') or {}

    items: list[dict[str, Any]] = []
    seen_codes: set[str] = set()
    for fd in fund_details:
        fcode = str(fd.get('fund_code') or '').strip()
        if not fcode or fcode in seen_codes:
            continue
        seen_codes.add(fcode)
        sym = str(fd.get('symbol') or fcode)
        akey = str(fd.get('asset_key') or f'fund:FUND_CN:CNY:{fcode}')
        proxy_sym = str(fd.get('proxy_symbol') or '').strip().upper() or None
        ratio_str = str(fd.get('proxy_ratio') or '0.95')

        if not proxy_sym:
            items.append({
                'asset_key': akey,
                'fund_code': fcode,
                'symbol': sym,
                'eligible': False,
                'status': 'no_proxy',
                'proxy_symbol': None,
                'model_ratio': None,
                'auto_tuned': False,
                'sample_count': 0,
                'live_sample_count': 0,
                'backtest_sample_count': 0,
                'source_mode': 'none',
                'source_label': '不适用',
                'mean_abs_error_pp': None,
                'mean_signed_error_pp': None,
                'bias_direction': 'none',
                'bias_label': '—',
                'max_abs_error_pp': None,
                'max_abs_error_date': None,
                'max_error_signed_pp': None,
                'raw_mean_abs_error_pp': None,
                'raw_mean_signed_error_pp': None,
                'raw_max_abs_error_pp': None,
                'raw_max_abs_error_date': None,
                'ex_div_sample_count': 0,
                'ex_div_mae_delta_pp': None,
                'skipped_conflict_count': 0,
                'reason': '纯债/未启用联接代理（仅日更官方净值，不纳入估算偏差样本）',
                'recent_samples': [],
            })
            continue

        raw_map = all_samples.get(fcode) or {}
        valid_rows: list[dict[str, Any]] = []
        for d_str in sorted(raw_map.keys()):
            if d_str < start_str or d_str > end_str:
                continue
            rec = raw_map[d_str]
            if not isinstance(rec, dict):
                continue
            if str(rec.get('proxy_symbol') or '').strip().upper() != proxy_sym:
                continue
            if str(rec.get('ratio') or '') != ratio_str:
                continue
            e_adj = _d(rec.get('error_adj_pp'))
            e_raw = _d(rec.get('error_raw_pp'))
            if e_adj is None or e_raw is None:
                continue
            valid_rows.append(rec)

        conflict_cnt = sum(
            1 for d_str in (all_conflicts.get(fcode) or {}).keys()
            if start_str <= d_str <= end_str
        )

        if not valid_rows:
            items.append({
                'asset_key': akey,
                'fund_code': fcode,
                'symbol': sym,
                'eligible': True,
                'status': 'insufficient_samples',
                'proxy_symbol': proxy_sym,
                'model_ratio': ratio_str,
                'auto_tuned': False,
                'sample_count': 0,
                'live_sample_count': 0,
                'backtest_sample_count': 0,
                'source_mode': 'none',
                'source_label': '暂无样本',
                'mean_abs_error_pp': None,
                'mean_signed_error_pp': None,
                'bias_direction': 'none',
                'bias_label': '—',
                'max_abs_error_pp': None,
                'max_abs_error_date': None,
                'max_error_signed_pp': None,
                'raw_mean_abs_error_pp': None,
                'raw_mean_signed_error_pp': None,
                'raw_max_abs_error_pp': None,
                'raw_max_abs_error_date': None,
                'ex_div_sample_count': 0,
                'ex_div_mae_delta_pp': None,
                'skipped_conflict_count': conflict_cnt,
                'reason': f'近 {window_days} 日暂无对齐的正式净值与收盘估算样本（缺数据不凑样本，交易日自动累积）',
                'recent_samples': [],
            })
            continue

        n = len(valid_rows)
        n_dec = Decimal(n)
        live_cnt = sum(1 for r in valid_rows if r.get('sample_source') == 'live_estimate')
        bt_cnt = n - live_cnt
        if live_cnt == n:
            source_mode = 'live_only'
            source_label = f'当时估算 {live_cnt} 日'
        elif bt_cnt == n:
            source_mode = 'backtest_only'
            source_label = f'收盘回算 {bt_cnt} 日'
        else:
            source_mode = 'mixed'
            source_label = f'当时估算 {live_cnt} 日 + 回算 {bt_cnt} 日'

        adj_errs = [(_d(r['error_adj_pp']) or Decimal(0), r['date']) for r in valid_rows]
        raw_errs = [(_d(r['error_raw_pp']) or Decimal(0), r['date']) for r in valid_rows]
        ex_div_cnt = sum(1 for r in valid_rows if (_d(r.get('ex_div_amount')) or Decimal(0)) > 0)

        with localcontext() as ctx:
            ctx.prec = 36
            mae_adj = sum((abs(e) for e, _ in adj_errs), Decimal(0)) / n_dec
            mean_signed_adj = sum((e for e, _ in adj_errs), Decimal(0)) / n_dec
            max_adj_err, max_adj_date = max(adj_errs, key=lambda pair: (abs(pair[0]), pair[1]))

            mae_raw = sum((abs(e) for e, _ in raw_errs), Decimal(0)) / n_dec
            mean_signed_raw = sum((e for e, _ in raw_errs), Decimal(0)) / n_dec
            max_raw_err, max_raw_date = max(raw_errs, key=lambda pair: (abs(pair[0]), pair[1]))
            mae_delta = mae_raw - mae_adj

        if mean_signed_adj > BIAS_NEUTRAL_THRESHOLD_PP:
            bias_dir = 'over'
            bias_label = f'偏高 (+{_fmt_pp(mean_signed_adj, 3)} 百分点)'
        elif mean_signed_adj < -BIAS_NEUTRAL_THRESHOLD_PP:
            bias_dir = 'under'
            bias_label = f'偏低 ({_fmt_pp(mean_signed_adj, 3)} 百分点)'
        else:
            bias_dir = 'neutral'
            sign_s = '+' if mean_signed_adj > 0 else ''
            bias_label = f'基本无偏 ({sign_s}{_fmt_pp(mean_signed_adj, 3)} 百分点)'

        recent_compact = [
            {
                'date': r['date'],
                'sample_source': r.get('sample_source') or 'backtest_close',
                'price_basis': r.get('price_basis') or 'daily_unadjusted',
                'official_ret_pct': r.get('official_ret_pct'),
                'est_adj_ret_pct': r.get('est_adj_ret_pct'),
                'est_raw_ret_pct': r.get('est_raw_ret_pct'),
                'error_adj_pp': r.get('error_adj_pp'),
                'error_raw_pp': r.get('error_raw_pp'),
                'ex_div_amount': r.get('ex_div_amount'),
            }
            for r in reversed(valid_rows[-10:])
        ]

        items.append({
            'asset_key': akey,
            'fund_code': fcode,
            'symbol': sym,
            'eligible': True,
            'status': 'ready',
            'proxy_symbol': proxy_sym,
            'model_ratio': ratio_str,
            'auto_tuned': False,
            'sample_count': n,
            'live_sample_count': live_cnt,
            'backtest_sample_count': bt_cnt,
            'source_mode': source_mode,
            'source_label': source_label,
            'mean_abs_error_pp': _fmt_pp(mae_adj, 3),
            'mean_signed_error_pp': _fmt_pp(mean_signed_adj, 3),
            'bias_direction': bias_dir,
            'bias_label': bias_label,
            'max_abs_error_pp': _fmt_pp(abs(max_adj_err), 3),
            'max_abs_error_date': max_adj_date,
            'max_error_signed_pp': _fmt_pp(max_adj_err, 3),
            'raw_mean_abs_error_pp': _fmt_pp(mae_raw, 3),
            'raw_mean_signed_error_pp': _fmt_pp(mean_signed_raw, 3),
            'raw_max_abs_error_pp': _fmt_pp(abs(max_raw_err), 3),
            'raw_max_abs_error_date': max_raw_date,
            'ex_div_sample_count': ex_div_cnt,
            'ex_div_mae_delta_pp': _fmt_pp(mae_delta, 3),
            'skipped_conflict_count': conflict_cnt,
            'reason': None,
            'recent_samples': recent_compact,
        })

    return {
        'window_days': window_days,
        'as_of_date': end_str,
        'unit': 'pp',
        'unit_label': '百分点',
        'auto_tuned': False,
        'note': '按基金与交易日严格对齐去重，缺数据与纯债不凑样本；回算优先未复权日线，保留模型假设系数不自动调参。',
        'items': items,
        'updated_at': store.get('updated_at'),
    }
