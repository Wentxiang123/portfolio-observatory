"""All-portfolio live intraday PnL & Total Assets valuation, persistence, evening NAV settlement, and SSE stream.

Implements the 6 P0 requirements from 组合实时收益图方案_v1.md:
1. Target ETF proxy mapping (021550/021551 -> 159307.SZ, preserving user overrides/disables).
2. Intraday ETF-feeder estimation with ex-dividend/split correction & anomalous-jump pause.
3. Pure bond funds daily official NAV only (principal always retained in total assets & FX).
4. All-portfolio (holdings + cash, multi-currency) live Net PnL / Total Assets chart with
   background sampling, Setting-based persistence, manual refresh, and SSE with seq-based reconnect.
5. Strictly excludes external inflows/outflows and internal trades from Net PnL.
6. Evening official NAV settlement shared with pnl_calendar + cross-day idempotency.
"""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor, wait as cf_wait
import copy
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, localcontext
import json
from hashlib import sha256
from threading import Lock, Thread
from typing import Any, Callable
from zoneinfo import ZoneInfo

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
import pandas as pd
from pydantic import BaseModel
from sqlalchemy import event as sa_event, select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from .db import Account, Audit, Batch, Event, Instrument, ManualSnapshot, Session, Setting, now, request_owner
from . import feeder_error_review as fer
from . import fx as fx_mod
from . import live_quote_engine as live_eng
from . import market as market_mod
from . import market_sessions
from . import pnl_calendar as cal
from . import portfolio_subportfolio as subp
from . import valuation_core as vc
from .manual_holdings import build_holding_view, decimal_text
from .news_desk import require_active_owner
from .research_profiles import owner_fingerprint

router = APIRouter()

BJ_TZ = ZoneInfo('Asia/Shanghai')
NY_TZ = ZoneInfo('America/New_York')
LIVE_PREFIX = 'portfolio_live'
LIVE_SCHEMA_VERSION = 1
MIN_PUSH_INTERVAL_SEC = float(live_eng.PUSH_INTERVAL_SEC)
STALE_QUOTE_THRESHOLD_SEC = 300  # 5 minutes during active CN session -> freeze last trusted value & warn
TRUE_GAP_THRESHOLD_SEC = 900     # 15 minutes of active market trading without bars/samples -> leave breakpoint

# Shared public market quote cache across requests/owners (NEVER stores private owner holdings)
_QUOTE_CACHE_LOCK = Lock()
_QUOTE_CACHE: dict[tuple[str, str], tuple[datetime, Any]] = {}
_LAST_TRUSTED_QUOTES: dict[tuple[str, str], tuple[datetime, datetime | None, Any]] = {}
_QUOTE_CACHE_TTL_SEC = 15.0
_OKX_CANDLE_TTL_SEC = 60.0
_OKX_SPOT_TTL_SEC = 8.0
_FUND_NAV_CACHE_TTL_SEC = 240.0
BATCH_FETCH_TIMEOUT_SEC = 15.0
FINAL_CLOSE_BAR_MINUTES = 5  # Final 5-minute bar window [session_end - 5m, session_end + 1m], fetched >= session_end

# Deduplicated background initial-sampling guard per owner
_INFLIGHT_LOCK = Lock()
_INFLIGHT_OWNERS: set[str] = set()

# P3-A: Wake-recovery fast retry state (reuses bounded background sampler dedup per owner)
WAKE_RETRY_DELAYS_SEC: tuple[int, ...] = (3, 5, 10)
HISTORY_INTEGRITY_DAYS = 7
_WAKE_LOCK = Lock()
_WAKE_RETRY_STEP: dict[str, int] = {}
_WAKE_RETRY_ACTIVE: set[str] = set()
_LAST_QUOTE_OUTAGE: dict[str, bool] = {}
_INTEGRITY_LOCK = Lock()
_INTEGRITY_INFLIGHT: set[str] = set()
_LAST_INTEGRITY_DAY: dict[str, date] = {}

# In-process SSE subscriber hub keyed by owner
_SUB_LOCK = Lock()
_SUBSCRIBERS: dict[str, set[tuple[asyncio.AbstractEventLoop, asyncio.Queue[dict[str, Any]]]]] = {}


def live_setting_key(owner: str, day_str: str) -> str:
    return f'{LIVE_PREFIX}:{owner}:{day_str}'


from .live_curve_codec import (
    _fx_canon_id,
    compact_live_doc,
    compact_points_fx_dict,
    inflate_live_doc,
    inflate_points_fx_dict,
)


def _upsert_setting(session, key: str, value: dict[str, Any]) -> None:
    stmt = (
        pg_insert(Setting)
        .values(key=key, value=value)
        .on_conflict_do_update(index_elements=[Setting.key], set_={'value': value})
    )
    session.execute(stmt)


def _d(val: Any) -> Decimal:
    parsed = vc.to_decimal(val)
    return parsed if parsed is not None else Decimal(0)


def _d_opt(val: Any) -> Decimal | None:
    return vc.to_decimal(val)


def _fmt(d: Decimal | None, places: int = 6) -> str | None:
    return vc.fmt_money(d, places)


def _is_cn_trading_day(d: date) -> bool:
    return cal.is_market_trading_day('CN_SH', d)


def _is_cn_market_open(dt_bj: datetime) -> bool:
    if not _is_cn_trading_day(dt_bj.date()):
        return False
    hm = dt_bj.hour * 60 + dt_bj.minute
    return (9 * 60 + 30 <= hm <= 11 * 60 + 30) or (13 * 60 <= hm <= 15 * 60)


def _is_cn_lunch_break(dt_bj: datetime) -> bool:
    return market_sessions.is_cn_lunch_break(dt_bj)


def _cn_trading_elapsed_sec(quote_dt_bj: datetime, sampled_dt_bj: datetime) -> int:
    """Active CN A-share trading seconds elapsed between `quote_dt_bj` and `sampled_dt_bj` (excludes lunch break)."""
    return market_sessions.cn_trading_elapsed_sec(quote_dt_bj, sampled_dt_bj)


def _classify_cn_fund_quote_state(
    *,
    target_day: date,
    is_today: bool,
    now_bj: datetime,
    valuation_tier: str,
    proxy_symbol: str | None,
    quote_dt_bj: datetime | None,
    used_fallback: bool = False,
    paused: bool = False,
) -> dict[str, Any]:
    """Explicitly separate upstream quote_time from backend sampled_at, distinguishing trading delay/freeze vs closed."""
    return market_sessions.classify_cn_fund_quote_state(
        target_day=target_day,
        is_today=is_today,
        now_bj=now_bj,
        valuation_tier=valuation_tier,
        proxy_symbol=proxy_symbol,
        quote_dt_bj=quote_dt_bj,
        used_fallback=used_fallback,
        paused=paused,
    )


def _serialize_fund_adj(fund_adj: dict[str, Any]) -> dict[str, Any]:
    """Serialize Decimal-rich FUND_CN day adjustments safely into JSON-compatible strings for live recompute."""
    return {
        'start_qty_undo': decimal_text(fund_adj.get('start_qty_undo') or Decimal(0)),
        'day_buy_qty': decimal_text(fund_adj.get('day_buy_qty') or Decimal(0)),
        'day_buy_amount': decimal_text(fund_adj.get('day_buy_amount') or Decimal(0)),
        'day_buy_fee': decimal_text(fund_adj.get('day_buy_fee') or Decimal(0)),
        'day_buys': [
            {
                'id': b.get('id'),
                'action_type': b.get('action_type'),
                'qty': decimal_text(b['qty']),
                'price': decimal_text(b['price']) if b.get('price') is not None else None,
                'amount': decimal_text(b['amount']) if b.get('amount') is not None else None,
                'fee': decimal_text(b.get('fee') or Decimal(0)),
                'occurred_at': b.get('occurred_at'),
                'has_intraday_time': bool(b.get('has_intraday_time')),
            }
            for b in (fund_adj.get('day_buys') or [])
        ],
        'day_sells': [
            {
                'id': s.get('id'),
                'action_type': s.get('action_type'),
                'qty': decimal_text(s['qty']),
                'price': decimal_text(s['price']) if s.get('price') is not None else None,
                'amount': decimal_text(s['amount']) if s.get('amount') is not None else None,
                'fee': decimal_text(s.get('fee') or Decimal(0)),
                'settled_today': bool(s.get('settled_today')),
                'occurred_at': s.get('occurred_at'),
                'has_intraday_time': bool(s.get('has_intraday_time')),
            }
            for s in (fund_adj.get('day_sells') or [])
        ],
        'has_day_activity': bool(fund_adj.get('has_day_activity')),
    }


def _build_cn_fund_cap_flows(
    *,
    cap_flow: Decimal,
    sub_pts: list[dict[str, Any]],
    target_day: date,
    is_today: bool,
    now_bj: datetime,
) -> list[dict[str, Any]]:
    """Build synchronized FUND_CN capital flows using real effective/observation timing (never future 15:00)."""
    if cap_flow == 0:
        return []
    day_start_ts = int(datetime(target_day.year, target_day.month, target_day.day, 0, 0, tzinfo=BJ_TZ).timestamp())
    now_ts = int(now_bj.timestamp())
    if sub_pts:
        eff_ts = int(sub_pts[0]['ts'])
        if is_today:
            eff_ts = min(eff_ts, now_ts)
    elif is_today:
        eff_ts = now_ts
    else:
        eff_ts = int(datetime(target_day.year, target_day.month, target_day.day, 15, 0, tzinfo=BJ_TZ).timestamp())
    eff_ts = max(eff_ts, day_start_ts)
    eff_t = datetime.fromtimestamp(eff_ts, timezone.utc).astimezone(BJ_TZ).strftime('%H:%M')
    return [{'ts': eff_ts, 't': eff_t, 'amount': _fmt(cap_flow, 6) or '0'}]


def _active_market_windows_for_day(target_day: date, active_markets: set[str]) -> list[tuple[int, int]]:
    """Return merged active trading windows [start_ts, end_ts] within Beijing `target_day` for held intraday markets."""
    return market_sessions.active_windows_for_day(target_day, active_markets)


def _active_overlap_seconds(ts1: int, ts2: int, windows: list[tuple[int, int]]) -> int:
    if ts2 <= ts1 or not windows:
        return 0
    total = 0
    for w_s, w_e in windows:
        lo = max(ts1, w_s)
        hi = min(ts2, w_e)
        if hi > lo:
            total += hi - lo
    return total


def _detect_curve_gaps(
    points: list[dict[str, Any]],
    target_day: date,
    active_markets: set[str],
    *,
    now_ts: int | None = None,
    threshold_sec: int = TRUE_GAP_THRESHOLD_SEC,
    tail_threshold_sec: int = 330,
) -> dict[str, Any]:
    """Detect all 3 active-session gap classes (day_start, internal, tail) strictly honoring market windows.

    Never treats CN lunch break, weekends, exchange holidays, or pure bond funds (absent from
    `active_markets`) as missing gaps.
    """
    windows = _active_market_windows_for_day(target_day, active_markets)
    if not windows:
        return {'has_any': False, 'day_start': [], 'internal': [], 'tail': [], 'windows': []}
    day_start: list[dict[str, Any]] = []
    internal: list[dict[str, Any]] = []
    tail: list[dict[str, Any]] = []
    first_w_start = windows[0][0]
    if not points:
        if now_ts is not None:
            active_sec = _active_overlap_seconds(first_w_start, now_ts, windows)
            if active_sec >= threshold_sec:
                day_start.append({'from_ts': first_w_start, 'to_ts': now_ts, 'active_sec': active_sec})
        return {
            'has_any': bool(day_start),
            'day_start': day_start,
            'internal': internal,
            'tail': tail,
            'windows': windows,
        }
    p0_ts = int(points[0]['ts'])
    ds_active = _active_overlap_seconds(first_w_start, p0_ts, windows)
    if ds_active >= threshold_sec:
        day_start.append({'from_ts': first_w_start, 'to_ts': p0_ts, 'active_sec': ds_active})
    for idx in range(1, len(points)):
        prev_ts = int(points[idx - 1]['ts'])
        cur_p_ts = int(points[idx]['ts'])
        active_sec = _active_overlap_seconds(prev_ts, cur_p_ts, windows)
        if active_sec >= threshold_sec:
            if idx == 1 and p0_ts <= first_w_start + 60:
                day_start.append({'from_ts': prev_ts, 'to_ts': cur_p_ts, 'active_sec': active_sec})
            else:
                internal.append({'from_ts': prev_ts, 'to_ts': cur_p_ts, 'active_sec': active_sec})
    if now_ts is not None:
        last_ts = int(points[-1]['ts'])
        tail_active = _active_overlap_seconds(last_ts, now_ts, windows)
        if tail_active >= tail_threshold_sec:
            tail.append({'from_ts': last_ts, 'to_ts': now_ts, 'active_sec': tail_active})
    return {
        'has_any': bool(day_start or internal or tail),
        'day_start': day_start,
        'internal': internal,
        'tail': tail,
        'windows': windows,
    }


def _point_protection_class(pt: dict[str, Any]) -> str:
    """Classify an existing curve point by provenance priority for P3-B safe gap repair.

    Priority order:
    - 'event': real trades, official NAV settlement, FX reconcile, or any marker (permanent protect)
    - 'stale': explicitly flagged stale/fallback cached point (safe to replace with real bar)
    - 'live': explicitly verified non-fallback, non-stale live/reconstructed point (prefer retain)
    - 'legacy': pre-P3 point lacking provenance keys (conservative keep unless corroborated stale)
    """
    if pt.get('marker') is not None or pt.get('is_trade'):
        return 'event'
    if pt.get('is_fallback') is True or pt.get('is_stale') is True:
        return 'stale'
    if 'is_fallback' in pt or 'is_stale' in pt:
        return 'live'
    return 'legacy'


def _is_legacy_point_corroborated_stale(
    pt: dict[str, Any],
    prev_pt: dict[str, Any] | None,
    rebuilt_by_ts: list[dict[str, Any]],
    windows: list[tuple[int, int]],
) -> bool:
    """Corroborate whether a pre-P3 legacy point (lacking provenance) is a stale cached wake point.

    NEVER deletes solely because adjacent prices match! Requires ALL four corroborating signals:
    1. No marker / trade event on the point.
    2. Preceded by a true active-session gap (>= TRUE_GAP_THRESHOLD_SEC).
    3. Identical `by_currency` snapshot to `prev_pt` across the entire long gap.
    4. A real reconstructed historical bar within 360s of `pt['ts']` exists AND differs in value,
       proving the market genuinely moved away from the repeated cached snapshot.
    """
    if prev_pt is None or pt.get('marker') is not None or pt.get('is_trade'):
        return False
    prev_ts = int(prev_pt['ts'])
    cur_p_ts = int(pt['ts'])
    active_sec = _active_overlap_seconds(prev_ts, cur_p_ts, windows)
    if active_sec < TRUE_GAP_THRESHOLD_SEC and not pt.get('gap_before'):
        return False
    if pt.get('by_currency') != prev_pt.get('by_currency'):
        return False
    # Check nearest real historical bar within 6 minutes (360s) of this legacy point
    nearest: dict[str, Any] | None = None
    best_dist = 361
    for rb in rebuilt_by_ts:
        rb_ts = int(rb['ts'])
        if rb_ts <= prev_ts:
            continue
        dist = abs(rb_ts - cur_p_ts)
        if dist < best_dist:
            best_dist = dist
            nearest = rb
    if nearest is None:
        return False
    return nearest.get('by_currency') != pt.get('by_currency')


def _merge_reconstructed_into_existing_points(
    existing_points: list[dict[str, Any]],
    rebuilt_points: list[dict[str, Any]],
    *,
    cur_ts: int,
    target_day: date,
    active_markets: set[str],
    threshold_sec: int = TRUE_GAP_THRESHOLD_SEC,
    tail_threshold_sec: int = 330,
) -> tuple[list[dict[str, Any]], bool, int, int]:
    """Merge genuine historical bars into day-start, internal, and tail gaps without fabricating data.

    Returns `(merged_points, internal_history_changed, inserted_count, replaced_count)`.
    Idempotent: calling again with identical bars yields `internal_history_changed=False`.
    """
    if not existing_points:
        clamped = [dict(p) for p in rebuilt_points if int(p['ts']) <= cur_ts]
        return clamped, bool(clamped), len(clamped), 0

    day_start_ts = int(datetime(target_day.year, target_day.month, target_day.day, 0, 0, 0, tzinfo=BJ_TZ).timestamp())
    valid_rebuilt = sorted(
        (dict(rp) for rp in rebuilt_points if day_start_ts < int(rp['ts']) <= cur_ts),
        key=lambda p: int(p['ts']),
    )
    if not valid_rebuilt:
        return list(existing_points), False, 0, 0

    gap_info = _detect_curve_gaps(
        existing_points,
        target_day,
        active_markets,
        now_ts=cur_ts,
        threshold_sec=threshold_sec,
        tail_threshold_sec=tail_threshold_sec,
    )
    windows = gap_info['windows']
    all_gap_ranges: list[tuple[int, int]] = [
        (int(g['from_ts']), int(g['to_ts']))
        for g in (gap_info['day_start'] + gap_info['internal'] + gap_info['tail'])
    ]
    old_tail_ts = int(existing_points[-1]['ts'])

    # First pass: determine which existing points to keep vs replace
    kept_existing: list[dict[str, Any]] = []
    replaced_count = 0
    replaced_before_tail = False
    rebuilt_ts_map = {int(rp['ts']): rp for rp in valid_rebuilt}

    for idx, pt in enumerate(existing_points):
        p_ts = int(pt['ts'])
        cls = _point_protection_class(pt)
        prev_pt = existing_points[idx - 1] if idx > 0 else None
        if idx == 0 or cls == 'event':
            kept_existing.append(pt)
            continue
        if cls == 'stale':
            has_covering_bar = (p_ts in rebuilt_ts_map) or any(
                abs(int(rb['ts']) - p_ts) <= 360 and int(rb['ts']) > (int(prev_pt['ts']) if prev_pt else day_start_ts)
                for rb in valid_rebuilt
            )
            if has_covering_bar:
                replaced_count += 1
                if p_ts <= old_tail_ts:
                    replaced_before_tail = True
                # If exact timestamp bar exists, it will be inserted below
                continue
            kept_existing.append(pt)
        elif cls == 'legacy' and _is_legacy_point_corroborated_stale(pt, prev_pt, valid_rebuilt, windows):
            replaced_count += 1
            if p_ts <= old_tail_ts:
                replaced_before_tail = True
            continue
        else:
            kept_existing.append(pt)

    # Recompute gap ranges after removing replaced stale/corroborated-legacy points
    # so newly opened slots fill cleanly with genuine historical bars.
    if replaced_count > 0 and kept_existing:
        refreshed_gaps = _detect_curve_gaps(
            kept_existing,
            target_day,
            active_markets,
            now_ts=cur_ts,
            threshold_sec=threshold_sec,
            tail_threshold_sec=tail_threshold_sec,
        )
        for g in (refreshed_gaps['day_start'] + refreshed_gaps['internal'] + refreshed_gaps['tail']):
            rng = (int(g['from_ts']), int(g['to_ts']))
            if rng not in all_gap_ranges:
                all_gap_ranges.append(rng)

    # Decide which rebuilt bars fill active gaps without colliding with dense trusted points
    kept_by_ts: dict[int, dict[str, Any]] = {int(p['ts']): p for p in kept_existing}
    kept_ts_sorted = sorted(kept_by_ts.keys())
    inserted_count = 0
    inserted_before_tail = False

    def _in_any_gap(ts_val: int) -> bool:
        for g_lo, g_hi in all_gap_ranges:
            if g_lo < ts_val < g_hi:
                return True
        return False

    for rb in valid_rebuilt:
        rb_ts = int(rb['ts'])
        if rb_ts in kept_by_ts:
            continue
        # Insert if inside a detected active gap OR tail beyond old tail (leaving 30s buffer before live tip)
        is_tail_fill = (rb_ts > old_tail_ts) and (rb_ts < cur_ts - 30) and (
            _active_overlap_seconds(old_tail_ts, cur_ts, windows) >= tail_threshold_sec
            or (cur_ts - old_tail_ts > tail_threshold_sec and bool(all_gap_ranges))
        )
        if not (_in_any_gap(rb_ts) or is_tail_fill):
            continue
        # Never clutter an existing dense trusted point neighborhood (< 20s)
        too_close = False
        for kts in kept_ts_sorted:
            if abs(kts - rb_ts) < 20:
                too_close = True
                break
        if too_close:
            continue
        rb_copy = dict(rb)
        rb_copy['backfilled'] = True
        if not rb_copy.get('backfill_source'):
            rb_copy['backfill_source'] = rb_copy.get('quote_source') or 'history_rebuild'
        kept_by_ts[rb_ts] = rb_copy
        inserted_count += 1
        if rb_ts < old_tail_ts:
            inserted_before_tail = True

    if inserted_count == 0 and replaced_count == 0:
        return list(existing_points), False, 0, 0

    merged = [kept_by_ts[t] for t in sorted(kept_by_ts.keys())]
    internal_changed = inserted_before_tail or replaced_before_tail
    return merged, internal_changed, inserted_count, replaced_count


def _annotate_curve_gaps(
    points: list[dict[str, Any]],
    target_day: date,
    active_markets: set[str],
    *,
    threshold_sec: int = TRUE_GAP_THRESHOLD_SEC,
) -> list[dict[str, Any]]:
    """Annotate true unbacked sampling gaps during active trading sessions without harming closed/lunch/normal cadence."""
    windows = _active_market_windows_for_day(target_day, active_markets)
    gap_segments: list[dict[str, Any]] = []
    for idx, pt in enumerate(points):
        if idx == 0:
            pt['gap_before'] = False
            pt.pop('gap_from_ts', None)
            pt.pop('gap_duration_sec', None)
            pt.pop('gap_active_sec', None)
            continue
        prev = points[idx - 1]
        prev_ts = int(prev['ts'])
        cur_ts = int(pt['ts'])
        active_sec = _active_overlap_seconds(prev_ts, cur_ts, windows)
        if active_sec >= threshold_sec:
            dur_sec = max(0, cur_ts - prev_ts)
            pt['gap_before'] = True
            pt['gap_from_ts'] = prev_ts
            pt['gap_duration_sec'] = dur_sec
            pt['gap_active_sec'] = active_sec
            gap_segments.append({
                'from_ts': prev_ts,
                'to_ts': cur_ts,
                'from_t': prev.get('t') or '',
                'to_t': pt.get('t') or '',
                'duration_sec': dur_sec,
                'active_sec': active_sec,
                'reason': f'{prev.get("t", "")}–{pt.get("t", "")} 交易时段缺少可信采样/回补依据（约 {max(1, active_sec // 60)} 分钟），已留断点不连线',
            })
        else:
            pt['gap_before'] = False
            pt.pop('gap_from_ts', None)
            pt.pop('gap_duration_sec', None)
            pt.pop('gap_active_sec', None)
    return gap_segments


def _clear_shared_quote_cache() -> None:
    with _QUOTE_CACHE_LOCK:
        _QUOTE_CACHE.clear()
        _LAST_TRUSTED_QUOTES.clear()
    live_eng.clear_live_engine_state()


def _infer_yahoo_exchange_market(sym: str, hint_market: str | None = None) -> str | None:
    return market_sessions.infer_market(sym, hint_market=hint_market)


def _exchange_market_session_info(mkt: str | None, now_utc: datetime, *, symbol: str | None = None) -> dict[str, Any]:
    """Return authoritative exchange open/auction/closed/degraded state via `market_sessions`."""
    return market_sessions.get_session_info(mkt, now_utc, symbol=symbol)


def _had_trading_minutes_on_day_so_far(mkt: str | None, target_day: date, ref_now_utc: datetime) -> bool:
    """Return True if `mkt` had ANY active trading minute inside Beijing `target_day` up to `ref_now_utc`."""
    return market_sessions.had_trading_minutes_on_day_so_far(mkt, target_day, ref_now_utc)


def _normalize_legacy_close_bar_utc(real_q_utc: datetime, session_end_utc: datetime) -> datetime:
    """Compatibility ONLY for the exact legacy +4m59.999999s artifact (old pnl_calendar.py:578 added +5m-1us
    to exact session close ticks like 16:00 ET -> 05:04:59.999999 BJ).
    NEVER relaxes to arbitrary after-hours timestamps (16:02/16:03/16:05/16:15 ET remain strictly rejected!).
    """
    legacy_artifact_utc = session_end_utc + timedelta(minutes=FINAL_CLOSE_BAR_MINUTES, microseconds=-1)
    if real_q_utc == legacy_artifact_utc:
        return session_end_utc
    return real_q_utc


def _is_completed_session_close_quote(
    real_q_bj: datetime | None,
    fetched_at_utc: datetime | None,
    session_end_utc: datetime | None,
    ref_now_utc: datetime,
    *,
    session_close_utc: datetime | None = None,
    has_closing_auction: bool = False,
) -> bool:
    """Strictly validate that a quote is a genuine completed closing bar of the most recent trading session:
    1. Rejects missing or future quote timestamps (`real_q_utc > ref_now_utc + 60s` or beyond close/auction end).
    2. Accepts ONLY the exact legacy +4m59.999999s close-tick artifact from pre-fix persisted caches, without
       loosening to arbitrary after-hours prices (e.g. 16:02/16:05/16:15 ET are strictly rejected).
    3. Requires the quote was ACTUALLY fetched at or after `session_end_utc` (including any closing auction end!).
    4. Requires the bar timestamp falls inside `[session_close - 5m, auction_end]` (accepts HK CAS / LSE auction
       prints while rejecting 14:50 / 11:20 / 15:50 feed drops and post-auction prints!).
    """
    if real_q_bj is None or fetched_at_utc is None or session_end_utc is None:
        return False
    raw_q_utc = real_q_bj.astimezone(timezone.utc)
    fetched_utc = fetched_at_utc.astimezone(timezone.utc)
    now_u = ref_now_utc.astimezone(timezone.utc)
    base_close = (session_close_utc or session_end_utc).astimezone(timezone.utc)
    end_u = session_end_utc.astimezone(timezone.utc)
    real_q_utc = _normalize_legacy_close_bar_utc(raw_q_utc, base_close)
    # 1. Reject future timestamps relative to either current clock or session/auction end
    if real_q_utc > now_u + timedelta(seconds=60):
        return False
    upper_bound = end_u if (has_closing_auction or end_u > base_close) else (end_u + timedelta(minutes=1))
    if real_q_utc > upper_bound:
        return False
    # 2. Must have been fetched AT OR AFTER session (and closing auction) ended
    if fetched_utc < end_u:
        return False
    # 3. Must be at or after final 5-minute window before continuous close (14:50 drop fails!)
    if real_q_utc < base_close - timedelta(minutes=FINAL_CLOSE_BAR_MINUTES):
        return False
    return True


def _most_recent_cn_trading_day(ref_day: date) -> date:
    cur = ref_day
    for _ in range(30):
        if _is_cn_trading_day(cur):
            return cur
        cur -= timedelta(days=1)
    return ref_day


def _extract_real_quote_dt_bj(kind: str, val: Any) -> datetime | None:
    """Extract the REAL market quote/bar/NAV timestamp (NEVER cache write time!)."""
    if kind == 'yahoo':
        if isinstance(val, tuple) and val and isinstance(val[0], list) and val[0]:
            last_dt = val[0][-1][0]
            if isinstance(last_dt, datetime):
                return last_dt.astimezone(BJ_TZ)
        return None
    if kind == 'okx':
        if isinstance(val, list) and val:
            last_dt = val[-1][0]
            if isinstance(last_dt, datetime):
                return last_dt.astimezone(BJ_TZ)
        return None
    if kind == 'fund_cn':
        if isinstance(val, list) and val:
            latest_d = max(d for d, _ in val if isinstance(d, date))
            return datetime(latest_d.year, latest_d.month, latest_d.day, 15, 0, tzinfo=BJ_TZ)
        return None
    return None


def _format_trusted_quote_label(kind: str, real_q_bj: datetime | None, target_day: date) -> str:
    if real_q_bj is None:
        return '最近'
    if kind == 'fund_cn':
        return f'{real_q_bj.strftime("%m-%d")} 净值'
    if real_q_bj.date() == target_day:
        return real_q_bj.strftime('%H:%M')
    return real_q_bj.strftime('%m-%d %H:%M')


def _get_last_trusted(kind: str, sym_key: str, target_day: date) -> tuple[datetime | None, Any] | None:
    """Return `(real_quote_dt_bj, val)` for same-day fallback (NEVER returns cache write time as quote time!)."""
    with _QUOTE_CACHE_LOCK:
        hit = _LAST_TRUSTED_QUOTES.get((kind, sym_key))
    if not hit:
        return None
    cached_at_utc, real_q_bj, val = hit
    cached_bj_date = cached_at_utc.astimezone(BJ_TZ).date()
    real_bj_date = real_q_bj.date() if real_q_bj is not None else None
    if cached_bj_date != target_day and real_bj_date != target_day:
        return None
    return real_q_bj, val


def _has_verified_closed_session_quote(
    kind: str,
    sym_key: str,
    mkt: str | None,
    now_utc: datetime,
    target_day: date,
) -> tuple[bool, Any | None]:
    """Return `(True, val)` ONLY when exchange is genuinely CLOSED right now, `target_day` is today,
    AND cached real quote time strictly passes `_is_completed_session_close_quote` (final 5m bar fetched
    after close, non-future).

    NEVER suppresses Crypto (24/7), open sessions (including Saturday early-morning BJ US trading),
    14:50 feed drops, unfinished 14:55 candles, historical day refreshes, or genuinely stale/expired quotes!
    """
    if kind == 'okx' or (mkt or '').strip().upper() == 'CRYPTO':
        return False, None
    now_bj_date = now_utc.astimezone(BJ_TZ).date()
    # Never borrow today's/future closed quote when explicitly sampling a historical date!
    if target_day < now_bj_date:
        return False, None
    with _QUOTE_CACHE_LOCK:
        hit = _LAST_TRUSTED_QUOTES.get((kind, sym_key))
    if not hit:
        return False, None
    cached_at_utc, real_q_bj, val = hit

    if kind == 'yahoo':
        sess = _exchange_market_session_info(mkt, now_utc, symbol=sym_key)
        if sess['is_open'] or sess['session_end_utc'] is None or sess.get('calendar_degraded') or sess.get('is_anomaly'):
            return False, None
        if not _is_completed_session_close_quote(
            real_q_bj,
            cached_at_utc,
            sess['session_end_utc'],
            now_utc,
            session_close_utc=sess.get('session_close_utc'),
            has_closing_auction=bool(sess.get('has_closing_auction')),
        ):
            return False, None
        return True, val

    if kind == 'fund_cn':
        # Never treat calendar-degraded or anomaly days as verified closed without official calendar!
        cn_td = market_sessions.is_trading_day_detailed('CN_SH', target_day)
        now_td = market_sessions.is_trading_day_detailed('CN_SH', now_bj_date)
        if cn_td.get('calendar_degraded') or now_td.get('calendar_degraded') or cn_td.get('is_anomaly') or now_td.get('is_anomaly'):
            return False, None
        # Only skip Eastmoney polling when CN market is closed today AND we already hold the latest CN trading day's official NAV
        if cn_td['is_trading_day'] or now_td['is_trading_day']:
            return False, None
        if not isinstance(val, list) or not val:
            return False, None
        latest_nav_d = max(d for d, _ in val if isinstance(d, date))
        last_cn_day = _most_recent_cn_trading_day(now_bj_date)
        if latest_nav_d > now_bj_date:
            return False, None
        if latest_nav_d >= last_cn_day:
            return True, val
        return False, None

    return False, None


def _load_persisted_verified_closed_quote(
    session,
    owner: str,
    target_day: date,
    asset_key: str,
    mkt: str | None,
    now_utc: datetime,
) -> dict[str, Any] | None:
    """Weekend/holiday cold-restart helper with strict anti-PnL-wiping & anti-future-close invariants:
    - Evaluates session state at `ref_now_utc = min(now_utc, target_day_end_utc)` so historical dates NEVER borrow future closes.
    - If `target_day` HAD any trading minutes for `mkt` (e.g. Saturday 00:00–05:00 BJ US session, or a weekday),
      ONLY accepts an exact same-day (`target_day`) snapshot preserving real `ref_price`, `end_price`, `pnl` & `points`
      (NEVER turns `end_price` into `open=close, pnl=0`!). Returns None (explicitly unvalued) if no reliable same-day snapshot exists.
    - Only when `target_day` had ZERO trading minutes for `mkt` (e.g. Sunday 00:45 BJ, pre-open Monday US, public holiday)
      does it carry a verified completed close from `d <= target_day` (up to 10 days back).
    """
    day_start_utc = datetime(target_day.year, target_day.month, target_day.day, 0, 0, 0, tzinfo=BJ_TZ).astimezone(timezone.utc)
    day_end_utc = day_start_utc + timedelta(days=1)
    ref_now_utc = min(now_utc.astimezone(timezone.utc), day_end_utc)
    sess = _exchange_market_session_info(mkt, ref_now_utc)
    if sess['is_open'] or sess['session_end_utc'] is None or sess.get('calendar_degraded') or sess.get('is_anomaly'):
        return None
    session_end_utc: datetime = sess['session_end_utc']
    session_close_utc: datetime = sess.get('session_close_utc') or session_end_utc
    has_closing_auction: bool = bool(sess.get('has_closing_auction'))
    had_session = _had_trading_minutes_on_day_so_far(mkt, target_day, ref_now_utc)

    offsets = (0,) if had_session else range(0, 11)
    for offset in offsets:
        d = target_day - timedelta(days=offset)
        adoc = subp.load_per_asset_live_doc(session, owner, d.isoformat())
        if not adoc:
            continue
        rec = (adoc.get('assets') or {}).get(asset_key)
        if not isinstance(rec, dict) or rec.get('is_unvalued'):
            continue
        end_px = _d_opt(rec.get('end_price'))
        q_iso = rec.get('latest_quote_at')
        q_dt_bj = vc.parse_iso_bj(q_iso) if q_iso else None
        upd_dt_bj = vc.parse_iso_bj(adoc.get('updated_at')) if adoc.get('updated_at') else None
        if end_px is None or end_px <= 0 or q_dt_bj is None or upd_dt_bj is None:
            continue
        # Normalize legacy +4m59.999999s persisted close timestamp before checking day boundary
        norm_q_utc = _normalize_legacy_close_bar_utc(q_dt_bj.astimezone(timezone.utc), session_close_utc)
        if norm_q_utc > day_end_utc:
            continue
        if not _is_completed_session_close_quote(
            q_dt_bj,
            upd_dt_bj.astimezone(timezone.utc),
            session_end_utc,
            ref_now_utc,
            session_close_utc=session_close_utc,
            has_closing_auction=has_closing_auction,
        ):
            continue
        clean_q_bj = norm_q_utc.astimezone(BJ_TZ)
        if had_session:
            ref_px = _d_opt(rec.get('ref_price'))
            if ref_px is None or ref_px <= 0:
                continue
            return {
                'mode': 'same_day_snapshot',
                'quote_dt_bj': clean_q_bj,
                'fetched_at_utc': upd_dt_bj.astimezone(timezone.utc),
                'ref_price': ref_px,
                'end_price': end_px,
                'saved_start_qty': _d_opt(rec.get('start_qty')),
                'saved_pnl': _d_opt(rec.get('pnl')),
                'saved_points': list(rec.get('points') or []),
                'saved_flows': list(rec.get('capital_flows') or []),
            }
        return {
            'mode': 'carry',
            'quote_dt_bj': clean_q_bj,
            'fetched_at_utc': upd_dt_bj.astimezone(timezone.utc),
            'end_price': end_px,
        }
    return None


def _load_persisted_verified_closed_fund_nav(
    session,
    owner: str,
    target_day: date,
    fund_code: str,
    now_utc: datetime,
) -> tuple[date, Decimal] | None:
    """Weekend/holiday cold-restart helper for CN funds: ONLY when CN market is closed today and live Eastmoney
    fetch failed, check recent persisted `portfolio_live` docs (up to 10 days back) for an official NAV covering
    the most recent completed CN trading day. Returns None if missing/stale or on any CN trading day!
    """
    now_bj_date = now_utc.astimezone(BJ_TZ).date()
    if _is_cn_trading_day(target_day) or _is_cn_trading_day(now_bj_date):
        return None
    last_cn_day = _most_recent_cn_trading_day(now_bj_date)
    for offset in range(0, 11):
        d = target_day - timedelta(days=offset)
        row = session.get(Setting, live_setting_key(owner, d.isoformat()))
        if not row or not isinstance(row.value, dict):
            continue
        for fd in row.value.get('fund_details') or []:
            if str(fd.get('fund_code') or '') != fund_code:
                continue
            nav_d_str = fd.get('official_nav_date')
            cur_nav = _d_opt(fd.get('current_nav')) if fd.get('valuation_tier') == 'official_nav' else _d_opt(fd.get('ref_nav'))
            if not nav_d_str or cur_nav is None or cur_nav <= 0:
                continue
            try:
                nav_d = date.fromisoformat(str(nav_d_str))
            except ValueError:
                continue
            if nav_d >= last_cn_day:
                return nav_d, cur_nav
    return None


def _get_cached_yahoo(sym: str, range_str: str = '10d', *, force_live: bool = False) -> tuple[list[tuple[datetime, Decimal]], Decimal | None]:
    key = ('yahoo', f'{sym}:{range_str}')
    cur_now = cal.now()
    if not force_live:
        with _QUOTE_CACHE_LOCK:
            hit = _QUOTE_CACHE.get(key)
            if hit and (cur_now - hit[0]).total_seconds() < _QUOTE_CACHE_TTL_SEC:
                return hit[1]
    val = cal.fetch_yahoo_intraday(sym, range_str=range_str)
    # Merge fresher open-session fast-poller tick from LiveQuoteHub if newer than last bar & passes session filter
    hub_tick = live_eng.LIVE_QUOTE_HUB.get_yahoo_tick(sym, max_age_sec=15.0, now_utc=cur_now)
    if hub_tick is not None and isinstance(val, tuple) and len(val) == 2:
        inferred_mkt = _infer_yahoo_exchange_market(sym)
        valid_u = market_sessions.filter_fast_tick(
            sym,
            hub_tick.quote_dt_bj.astimezone(timezone.utc),
            hub_tick.price,
            mkt=inferred_mkt,
            interval_sec=0,
            is_tick=True,
            now_utc=cur_now.astimezone(timezone.utc),
        )
        if valid_u is not None:
            valid_bj = valid_u.astimezone(BJ_TZ)
            bars_list, prev_c = val
            if not bars_list or valid_bj >= bars_list[-1][0]:
                bars_list = list(bars_list) + [(valid_bj, hub_tick.price)]
                bars_list.sort(key=lambda item: item[0])
                val = (bars_list, prev_c)
    real_q_bj = _extract_real_quote_dt_bj('yahoo', val)
    has_bars = isinstance(val, tuple) and len(val) == 2 and bool(val[0])
    if has_bars:
        with _QUOTE_CACHE_LOCK:
            _QUOTE_CACHE[key] = (cur_now, val)
            _LAST_TRUSTED_QUOTES[('yahoo', sym)] = (cur_now, real_q_bj, val)
    return val


def _get_cached_fund_nav(code: str, *, force_live: bool = False) -> list[tuple[date, Decimal]]:
    key = ('fund_cn', code)
    cur_now = cal.now()
    if not force_live:
        with _QUOTE_CACHE_LOCK:
            hit = _QUOTE_CACHE.get(key)
            if hit and (cur_now - hit[0]).total_seconds() < _FUND_NAV_CACHE_TTL_SEC:
                return hit[1]
    val = cal.fetch_eastmoney_fund_nav_history(code)
    real_q_bj = _extract_real_quote_dt_bj('fund_cn', val)
    if val:
        with _QUOTE_CACHE_LOCK:
            _QUOTE_CACHE[key] = (cur_now, val)
            _LAST_TRUSTED_QUOTES[('fund_cn', code)] = (cur_now, real_q_bj, val)
    return val


def _get_cached_okx(inst_id: str, target_day: date, *, force_live: bool = False) -> list[tuple[datetime, Decimal]]:
    candle_key = ('okx', f'{inst_id}:{target_day.isoformat()}')
    spot_key = ('okx_spot', inst_id)
    cur_now = cal.now()
    today = cur_now.astimezone(BJ_TZ).date()
    bars: list[tuple[datetime, Decimal]] | None = None
    if not force_live:
        with _QUOTE_CACHE_LOCK:
            hit = _QUOTE_CACHE.get(candle_key)
            if hit and (cur_now - hit[0]).total_seconds() < _OKX_CANDLE_TTL_SEC:
                bars = list(hit[1])
    if bars is None:
        bars = cal.fetch_okx_intraday_for_day(inst_id, target_day)
        if bars:
            with _QUOTE_CACHE_LOCK:
                _QUOTE_CACHE[candle_key] = (cur_now, list(bars))

    # Merge fast OKX public spot ticker on today (prefer live WS tick from LiveQuoteHub before REST!)
    if target_day == today:
        spot_hit_val: tuple[datetime, Decimal] | None = None
        hub_tick = live_eng.LIVE_QUOTE_HUB.get_crypto_tick(inst_id, max_age_sec=15.0, now_utc=cur_now)
        if hub_tick is not None:
            spot_hit_val = (hub_tick.quote_dt_bj, hub_tick.price)
        if spot_hit_val is None and not force_live:
            with _QUOTE_CACHE_LOCK:
                shit = _QUOTE_CACHE.get(spot_key)
                if shit and (cur_now - shit[0]).total_seconds() < _OKX_SPOT_TTL_SEC:
                    spot_hit_val = shit[1]
        if spot_hit_val is None:
            try:
                spot_hit_val = cal.fetch_okx_spot_ticker(inst_id)
                if spot_hit_val is not None:
                    with _QUOTE_CACHE_LOCK:
                        _QUOTE_CACHE[spot_key] = (cur_now, spot_hit_val)
            except Exception:
                spot_hit_val = None
        if spot_hit_val is not None:
            spot_dt, spot_px = spot_hit_val
            if not bars or spot_dt >= bars[-1][0]:
                bars = list(bars) + [(spot_dt, spot_px)]
                bars.sort(key=lambda item: item[0])

    real_q_bj = _extract_real_quote_dt_bj('okx', bars)
    if bars:
        with _QUOTE_CACHE_LOCK:
            _LAST_TRUSTED_QUOTES[('okx', f'{inst_id}:{target_day.isoformat()}')] = (cur_now, real_q_bj, list(bars))
    return bars


def _prefetch_quotes_parallel(
    *,
    yahoo_syms: set[str],
    fund_codes: set[str],
    okx_insts: set[str],
    target_day: date,
    force_live: bool = False,
    timeout_sec: float | None = None,
    yahoo_markets: dict[str, str] | None = None,
) -> tuple[
    dict[str, tuple[list[tuple[datetime, Decimal]], Decimal | None] | Exception],
    dict[str, list[tuple[date, Decimal]] | Exception],
    dict[str, list[tuple[datetime, Decimal]] | Exception],
    list[str],
    set[str],
]:
    """Fetch all distinct quotes in parallel under a strict overall wall-clock timeout.

    - Closed markets with a verified recent close covering the last completed session skip unnecessary
      repeated fetches (on scheduled ticks) and never emit false orange failure/timeout/degraded warnings.
    - Open markets (including Saturday early-morning BJ US sessions), 24/7 crypto, and truly stale/missing
      quotes always fetch and report genuine failures using REAL quote timestamps (never cache write time).
    """
    yahoo_out: dict[str, tuple[list[tuple[datetime, Decimal]], Decimal | None] | Exception] = {}
    fund_out: dict[str, list[tuple[date, Decimal]] | Exception] = {}
    okx_out: dict[str, list[tuple[datetime, Decimal]] | Exception] = {}
    stale_notes: list[str] = []
    fallback_syms: set[str] = set()

    cur_now = cal.now()
    ymap = yahoo_markets or {}

    yahoo_to_fetch: list[str] = []
    closed_verified_fallback: dict[tuple[str, str], Any] = {}
    for sym in sorted(yahoo_syms):
        mkt = _infer_yahoo_exchange_market(sym, ymap.get(sym))
        closed_ok, closed_val = _has_verified_closed_session_quote('yahoo', sym, mkt, cur_now, target_day)
        if closed_ok and not force_live:
            yahoo_out[sym] = closed_val
            continue
        if closed_ok:
            closed_verified_fallback[('yahoo', sym)] = closed_val
        yahoo_to_fetch.append(sym)

    funds_to_fetch: list[str] = []
    for code in sorted(fund_codes):
        closed_ok, closed_val = _has_verified_closed_session_quote('fund_cn', code, 'CN_SH', cur_now, target_day)
        if closed_ok and not force_live:
            fund_out[code] = closed_val
            continue
        if closed_ok:
            closed_verified_fallback[('fund_cn', code)] = closed_val
        funds_to_fetch.append(code)

    okx_to_fetch = sorted(okx_insts)  # 24/7 crypto is NEVER skipped!

    if not yahoo_to_fetch and not funds_to_fetch and not okx_to_fetch:
        return yahoo_out, fund_out, okx_out, stale_notes, fallback_syms

    budget = BATCH_FETCH_TIMEOUT_SEC if timeout_sec is None else max(0.2, float(timeout_sec))
    # Separate concurrency lanes so Yahoo never starves Eastmoney/OKX, while capping Yahoo cold TLS burst to 4.
    # Prioritize symbols that do NOT yet have a trusted quote today so cold-start unvalued items converge first!
    yahoo_list = sorted(yahoo_to_fetch, key=lambda s: (_get_last_trusted('yahoo', s, target_day) is not None, s))
    other_tasks = [('fund_cn', c) for c in funds_to_fetch] + [('okx', i) for i in okx_to_fetch]

    yahoo_pool = ThreadPoolExecutor(max_workers=min(4, max(1, len(yahoo_list))), thread_name_prefix='live-yf') if yahoo_list else None
    other_pool = ThreadPoolExecutor(max_workers=min(5, max(1, len(other_tasks))), thread_name_prefix='live-ot') if other_tasks else None
    future_map = {}

    def _assign(kind: str, ident: str, val: Any) -> None:
        if kind == 'yahoo':
            yahoo_out[ident] = val
        elif kind == 'fund_cn':
            fund_out[ident] = val
        else:
            okx_out[ident] = val

    try:
        if other_pool is not None:
            for kind, ident in other_tasks:
                if kind == 'fund_cn':
                    fut = other_pool.submit(_get_cached_fund_nav, ident, force_live=force_live)
                else:
                    fut = other_pool.submit(_get_cached_okx, ident, target_day, force_live=force_live)
                future_map[fut] = (kind, ident)
        if yahoo_pool is not None:
            for sym in yahoo_list:
                fut = yahoo_pool.submit(_get_cached_yahoo, sym, '5d', force_live=force_live)
                future_map[fut] = ('yahoo', sym)

        done, not_done = cf_wait(future_map.keys(), timeout=budget)
        for fut in done:
            kind, ident = future_map[fut]
            try:
                val = fut.result()
                _assign(kind, ident, val)
            except Exception as exc:
                if (kind, ident) in closed_verified_fallback:
                    # Exchange is closed & we already hold a verified recent close: reuse cleanly without false orange warning!
                    _assign(kind, ident, closed_verified_fallback[(kind, ident)])
                    continue
                tkey = f'{ident}:{target_day.isoformat()}' if kind == 'okx' else ident
                trusted = _get_last_trusted(kind, tkey, target_day)
                if trusted is not None:
                    real_q_bj, last_val = trusted
                    q_lbl = _format_trusted_quote_label(kind, real_q_bj, target_day)
                    stale_notes.append(f'{ident} 最新行情获取失败，已沿用 {q_lbl} 可信报价')
                    fallback_syms.add(ident)
                    _assign(kind, ident, last_val)
                else:
                    _assign(kind, ident, exc)

        for fut in not_done:
            fut.cancel()
            kind, ident = future_map[fut]
            if (kind, ident) in closed_verified_fallback:
                _assign(kind, ident, closed_verified_fallback[(kind, ident)])
                continue
            tkey = f'{ident}:{target_day.isoformat()}' if kind == 'okx' else ident
            trusted = _get_last_trusted(kind, tkey, target_day)
            if trusted is not None:
                real_q_bj, last_val = trusted
                q_lbl = _format_trusted_quote_label(kind, real_q_bj, target_day)
                stale_notes.append(f'{ident} 报价请求超时，已沿用 {q_lbl} 可信报价')
                fallback_syms.add(ident)
                _assign(kind, ident, last_val)
            else:
                _assign(kind, ident, TimeoutError(f'{ident} 行情请求超过 {budget:.0f}s 超时'))
    finally:
        # Never block caller waiting on hung network sockets!
        if yahoo_pool is not None:
            yahoo_pool.shutdown(wait=False, cancel_futures=True)
        if other_pool is not None:
            other_pool.shutdown(wait=False, cancel_futures=True)

    return yahoo_out, fund_out, okx_out, stale_notes, fallback_syms


def _notify_subscribers(owner: str, event: dict[str, Any]) -> None:
    with _SUB_LOCK:
        subs = list(_SUBSCRIBERS.get(owner) or [])
    for loop, q in subs:
        try:
            loop.call_soon_threadsafe(_enqueue_latest, q, event)
        except Exception:
            continue


def _enqueue_latest(q: asyncio.Queue[dict[str, Any]], event: dict[str, Any]) -> None:
    if q.full():
        try:
            q.get_nowait()
        except asyncio.QueueEmpty:
            pass
    try:
        q.put_nowait(event)
    except asyncio.QueueFull:
        pass


def _load_same_day_calendar_fallback_map(
    session,
    owner: str,
    target_day: date,
    currencies: set[str],
) -> dict[tuple[str, str], tuple[dict[str, Any], str | None]]:
    """Load persisted same-day `pnlcal:{owner}:{cur}:{YYYY-MM-DD}` per-asset entries for cold-start fallback.

    Strictly scoped to `target_day` only (never reads another day's calendar doc).
    """
    day_str = target_day.isoformat()
    out: dict[tuple[str, str], tuple[dict[str, Any], str | None]] = {}
    for cur in sorted(currencies):
        row = session.get(Setting, cal.day_setting_key(owner, cur, day_str))
        if not row or not isinstance(row.value, dict):
            continue
        doc = row.value
        if str(doc.get('date') or '') != day_str:
            continue
        doc_updated = doc.get('updated_at') if isinstance(doc.get('updated_at'), str) else None
        for entry in doc.get('assets') or []:
            if not isinstance(entry, dict):
                continue
            akey = str(entry.get('asset_key') or '').strip()
            if akey:
                out[(cur, akey)] = (entry, doc_updated)
    return out


def _parse_cal_hhmm_bars(target_day: date, raw_points: Any) -> list[tuple[datetime, Decimal]]:
    """Parse `pnlcal` per-asset `points=[{'t': 'HH:MM', 'price': '...'}]` into Beijing-tz intraday bars."""
    bars: list[tuple[datetime, Decimal]] = []
    if not isinstance(raw_points, list):
        return bars
    for pt in raw_points:
        if not isinstance(pt, dict):
            continue
        t_str = str(pt.get('t') or '').strip()
        px = _d_opt(pt.get('price'))
        if px is None or px <= 0 or ':' not in t_str:
            continue
        parts = t_str.split(':', 1)
        try:
            hh = int(parts[0])
            mm = int(parts[1])
        except ValueError:
            continue
        if not (0 <= hh <= 23 and 0 <= mm <= 59):
            continue
        bars.append((datetime(target_day.year, target_day.month, target_day.day, hh, mm, tzinfo=BJ_TZ), px))
    bars.sort(key=lambda item: item[0])
    return bars


def _calendar_orig_dt_bj(target_day: date, *iso_candidates: str | None) -> datetime:
    """Resolve original timestamp from persisted same-day calendar metadata, staying on target_day."""
    for raw in iso_candidates:
        dt_bj = vc.parse_iso_bj(raw)
        if dt_bj is not None and dt_bj.date() == target_day:
            return dt_bj
    return datetime(target_day.year, target_day.month, target_day.day, 0, 0, tzinfo=BJ_TZ)


def _resolve_asset_quantity(
    session,
    owner: str,
    asset: dict[str, Any],
    manual_history: dict,
    day_start: datetime,
    day_end: datetime,
    *,
    yahoo_bars: list[tuple[datetime, Decimal]],
    okx_bars: list[tuple[datetime, Decimal]],
    fund_navs: list[tuple[date, Decimal]],
    fund_cn_code: str | None,
    yahoo_sym: str | None,
    okx_inst: str | None,
    fetch_error: str | None,
) -> tuple[Decimal, list[tuple[Any, ...]], bool, str, bool, str | None, dict[str, Any]]:
    """Shared fixed-share, liquidation, effective-date FUND_CN, and intraday-delta resolver matching pnl_calendar."""
    rows = asset.get('rows') or []
    target_day = day_start.date()
    start_qty = Decimal(0)
    intraday_deltas: list[tuple[Any, ...]] = []
    fund_adj_combined: dict[str, Any] = {
        'start_qty_undo': Decimal(0),
        'day_buy_qty': Decimal(0),
        'day_buy_amount': Decimal(0),
        'day_buy_fee': Decimal(0),
        'day_buys': [],
        'day_sells': [],
        'has_day_activity': False,
    }
    has_qty_missing = False
    qty_missing_reason = '缺少持仓数量或净值基准，请补填份额或净值日期'
    asset_estimated = False
    basis_tags: set[str] = set()
    cutoff = min(day_end, cal.bj_now())
    is_liq_asset = bool(asset.get('liquidated_on_or_after_day'))

    for r in rows:
        if r.get('source') == 'ledger':
            l_start, l_deltas = cal.ledger_quantity_timeline(session, r['account_id'], r['symbol'], day_start, day_end)
            if l_start > 0 or l_deltas:
                start_qty += l_start
                intraday_deltas.extend(l_deltas)
                basis_tags.add('ledger_historical')
        else:
            record: ManualSnapshot | None = cal.snapshot_for_day(
                manual_history,
                r,
                cutoff,
                day_start=day_start,
                allow_archived_for_day=is_liq_asset,
            )
            if record is None:
                continue
            hist_list = manual_history.get((r['account_id'], r['symbol']), [])
            entered_q = _d_opt(record.quantity)
            share_key = 'pnlcal_qty:' + sha256(f'{owner}:{record.id}:{record.value}:{record.as_of}'.encode()).hexdigest()
            cached_shares = session.get(Setting, share_key) if entered_q is None else None
            q: Decimal | None = None
            row_basis = 'manual_snapshot'

            if entered_q is not None and (entered_q > 0 or (record.archived and entered_q == 0)):
                q = entered_q
            elif cached_shares is not None and isinstance(cached_shares.value, dict):
                q = _d_opt(cached_shares.value.get('quantity'))
                asset_estimated = True
                row_basis = 'snapshot_implied_shares'
            else:
                snap_val = _d_opt(record.value)
                snap_dt = record.as_of.astimezone(BJ_TZ)
                if snap_val is not None and snap_val > 0 and not fetch_error:
                    snap_price: Decimal | None = None
                    if fund_cn_code and fund_navs:
                        nav_hit = cal.nav_at_or_before(fund_navs, snap_dt.date())
                        snap_price = nav_hit[1] if nav_hit else None
                    elif yahoo_sym and yahoo_bars:
                        snap_price = cal.price_at_or_before(yahoo_bars, snap_dt)
                    elif okx_inst and okx_bars:
                        snap_price = cal.price_at_or_before(okx_bars, snap_dt)
                    if snap_price is not None and snap_price > 0:
                        q = vc.divide_fixed_shares(snap_val, snap_price)
                        if q > 0:
                            _upsert_setting(session, share_key, {'quantity': decimal_text(q)})
                        asset_estimated = True
                        row_basis = 'snapshot_implied_shares'
                    else:
                        has_qty_missing = True
                        qty_missing_reason = '缺少快照时点或之前的参考净值/行情，无法反推固定份额'
                        continue
                else:
                    has_qty_missing = True
                    continue

            if q is None or (q <= 0 and not record.archived):
                has_qty_missing = True
                continue

            if fund_cn_code:
                f_adj = cal.manual_fund_cn_day_adjustments(
                    session, owner, r['account_id'], r['symbol'], target_day, record, hist_list
                )
                row_start = max(Decimal(0), q - f_adj['start_qty_undo'])
                if record.archived and row_start <= 0 and not f_adj['has_day_activity']:
                    continue
                start_qty += row_start
                fund_adj_combined['day_buy_qty'] += f_adj['day_buy_qty']
                fund_adj_combined['day_buy_amount'] += f_adj['day_buy_amount']
                fund_adj_combined['day_buy_fee'] += f_adj['day_buy_fee']
                if 'day_buys' in f_adj:
                    fund_adj_combined['day_buys'].extend(f_adj['day_buys'])
                elif f_adj['day_buy_qty'] != 0 or f_adj['day_buy_amount'] != 0 or f_adj['day_buy_fee'] != 0:
                    fund_adj_combined['day_buys'].append({
                        'qty': f_adj['day_buy_qty'],
                        'amount': f_adj['day_buy_amount'],
                        'fee': f_adj['day_buy_fee'],
                        'has_intraday_time': False,
                    })
                fund_adj_combined['day_sells'].extend(f_adj['day_sells'])
                if f_adj['has_day_activity']:
                    fund_adj_combined['has_day_activity'] = True
                    basis_tags.add('position_action_split')
            else:
                m_deltas = cal.manual_action_intraday_deltas(session, owner, r['account_id'], r['symbol'], day_start, day_end)
                row_start = q
                if m_deltas:
                    delta_sum = sum((d[1] for d in m_deltas), Decimal(0))
                    if record.as_of.astimezone(BJ_TZ) >= m_deltas[-1][0]:
                        row_start = max(Decimal(0), row_start - delta_sum)
                    intraday_deltas.extend(m_deltas)
                    basis_tags.add('position_action_split')
                elif record.archived and row_start <= 0:
                    continue
                start_qty += row_start
            if record.as_of >= day_start:
                asset_estimated = True
                basis_tags.add('same_day_snapshot')
            basis_tags.add(row_basis)

    basis_str = ','.join(sorted(basis_tags)) or 'unknown'
    return (
        start_qty,
        intraday_deltas,
        has_qty_missing,
        basis_str,
        asset_estimated,
        qty_missing_reason if has_qty_missing else None,
        fund_adj_combined,
    )


def _build_asset_series_and_snapshot(
    session,
    owner: str,
    target_day: date,
    holding_view: dict[str, Any],
    manual_history: dict,
    *,
    force_live: bool = False,
    allow_network: bool = True,
) -> dict[str, Any]:
    """Evaluate all effective holdings and cash across all currencies for `target_day`.

    Returns rich canonical structure (in original currencies) ready to build intraday points,
    persist, check evening NAV settlement, and convert to any display currency consistently.
    """
    now_bj = cal.bj_now()
    today = now_bj.date()
    is_today = target_day == today
    day_start = datetime(target_day.year, target_day.month, target_day.day, 0, 0, 0, tzinfo=BJ_TZ)
    day_end = day_start + timedelta(days=1)

    yahoo_local: dict[str, tuple[list[tuple[datetime, Decimal]], Decimal | None] | Exception] = {}
    fund_local: dict[str, list[tuple[date, Decimal]] | Exception] = {}
    okx_local: dict[str, list[tuple[datetime, Decimal]] | Exception] = {}

    raw_current_holding_assets = copy.deepcopy(list(holding_view.get('assets') or []))
    raw_current_keys = {str(a['key']) for a in raw_current_holding_assets if a.get('key')}
    holding_view = cal.augment_holding_view_with_day_liquidated_assets(
        session, owner, target_day, holding_view, manual_history
    )

    # Collect currencies from holdings, cash groups, and in-transit/receivable records, and pre-plan deduplicated fetches
    assets_by_cur: dict[str, list[dict[str, Any]]] = {}
    need_yahoo: set[str] = set()
    yahoo_markets: dict[str, str] = {}
    need_funds: set[str] = set(cal.collect_in_transit_needed_funds(session, owner, target_day))
    need_okx: set[str] = set()
    cn_is_trading_day = _is_cn_trading_day(target_day)
    for asset in holding_view.get('assets') or []:
        cur = str(asset.get('currency') or '').upper()
        if cur:
            assets_by_cur.setdefault(cur, []).append(asset)
        ys = cal.resolve_yahoo_symbol(asset)
        fc = cal.resolve_fund_cn_code(asset) if not ys else None
        oi = cal.resolve_okx_inst_id(asset) if (not ys and not fc) else None
        if ys:
            need_yahoo.add(ys)
            inferred_mkt = _infer_yahoo_exchange_market(ys, asset.get('market'))
            if inferred_mkt:
                yahoo_markets[ys] = inferred_mkt
        elif fc:
            need_funds.add(fc)
            # On CN weekends/holidays, CN feeder funds carry official NAV directly — no need to fetch proxy ETF!
            if cn_is_trading_day:
                pcfg = cal.get_effective_fund_proxy(session, owner, fc)
                if pcfg and pcfg.get('proxy_symbol'):
                    psym = str(pcfg['proxy_symbol']).strip().upper()
                    need_yahoo.add(psym)
                    yahoo_markets.setdefault(psym, _infer_yahoo_exchange_market(psym, 'CN_SH') or 'CN_SH')
        elif oi:
            need_okx.add(oi)
    for grp in holding_view.get('groups') or []:
        cur = str(grp.get('currency') or '').upper()
        if cur:
            assets_by_cur.setdefault(cur, [])
    for cur in cal.collect_in_transit_currencies(session, owner, target_day):
        assets_by_cur.setdefault(cur, [])

    per_currency: dict[str, dict[str, Any]] = {}
    fund_details: list[dict[str, Any]] = []
    close_estimate_metas: list[dict[str, Any]] = []
    active_markets: set[str] = set()
    unvalued_items: list[dict[str, Any]] = []
    pending_verification: list[dict[str, Any]] = []
    valued_asset_keys: list[str] = []
    quote_timestamps: list[datetime] = []
    stale_warnings: list[str] = []
    fallback_syms: set[str] = set()
    all_asset_timelines: list[dict[str, Any]] = []  # for building/backfilling canonical points
    per_asset_records: dict[str, dict[str, Any]] = {}  # real per-asset data for P2 sub-portfolio
    live_recompute_assets: list[dict[str, Any]] = []  # compact descriptors for 1–3s in-memory recomputation
    calendar_degraded = False
    cal_fallback_map = _load_same_day_calendar_fallback_map(session, owner, target_day, set(assets_by_cur.keys()))

    def _record_per_asset(
        asset_obj: dict[str, Any],
        cur_code: str,
        *,
        category: str,
        asset_type: str,
        active_market: str | None,
        valuation_tier: str,
        valuation_label: str,
        is_feeder_est: bool = False,
        is_unvalued: bool = False,
        unvalued_reason: str | None = None,
        known_val_dec: Decimal | None = None,
        open_v: Decimal = Decimal(0),
        close_v: Decimal = Decimal(0),
        close_v_no_est: Decimal | None = None,
        pnl_v: Decimal = Decimal(0),
        pnl_no_est_v: Decimal | None = None,
        start_q: Decimal | None = None,
        end_q: Decimal | None = None,
        ref_p: Decimal | None = None,
        end_p: Decimal | None = None,
        fund_code: str | None = None,
        proxy_symbol: str | None = None,
        proxy_ratio: str | None = None,
        latest_quote_iso: str | None = None,
        warning_text: str | None = None,
        points_list: list[dict[str, Any]] | None = None,
        capital_flows_list: list[dict[str, Any]] | None = None,
    ) -> None:
        akey = str(asset_obj['key'])
        per_asset_records[akey] = {
            'asset_key': akey,
            'symbol': str(asset_obj.get('symbol') or akey),
            'currency': cur_code,
            'market': str(asset_obj.get('market') or ''),
            'asset_type': asset_type,
            'category': category,
            'active_market': active_market,
            'valuation_tier': valuation_tier,
            'valuation_label': valuation_label,
            'is_feeder_est': is_feeder_est,
            'is_unvalued': is_unvalued,
            'unvalued_reason': unvalued_reason,
            'known_value': _fmt(known_val_dec, 4) if known_val_dec is not None else None,
            'in_current_holdings': akey in raw_current_keys,
            'open_val': _fmt(open_v, 6) or '0',
            'close_val': _fmt(close_v, 6) or '0',
            'close_val_no_fund_est': _fmt(close_v_no_est if close_v_no_est is not None else close_v, 6) or '0',
            'pnl': _fmt(pnl_v, 6) or '0',
            'pnl_no_fund_est': _fmt(pnl_no_est_v if pnl_no_est_v is not None else pnl_v, 6) or '0',
            'start_qty': decimal_text(start_q) if start_q is not None else None,
            'end_qty': decimal_text(end_q) if end_q is not None else None,
            'ref_price': decimal_text(ref_p) if ref_p is not None else None,
            'end_price': decimal_text(end_p) if end_p is not None else None,
            'fund_code': fund_code,
            'proxy_symbol': proxy_symbol,
            'proxy_ratio': proxy_ratio,
            'latest_quote_at': latest_quote_iso,
            'warning': warning_text,
            'points': points_list or [],
            'capital_flows': capital_flows_list or [],
        }

    if allow_network and (need_yahoo or need_funds or need_okx):
        yahoo_local, fund_local, okx_local, batch_stale, fallback_syms = _prefetch_quotes_parallel(
            yahoo_syms=need_yahoo,
            fund_codes=need_funds,
            okx_insts=need_okx,
            target_day=target_day,
            force_live=force_live,
            yahoo_markets=yahoo_markets,
        )
        stale_warnings.extend(batch_stale)

    for cur, cur_assets in sorted(assets_by_cur.items()):
        group_meta = next((g for g in (holding_view.get('groups') or []) if str(g.get('currency') or '').upper() == cur), None)
        cur_cash_now = _d(group_meta.get('cash')) if group_meta else Decimal(0)
        day_flows = cal.collect_day_external_flows(session, owner, cur, day_start, day_end)
        day_cash_delta = cal.collect_day_cash_delta(session, owner, cur, day_start, day_end)
        cash_after = cal.collect_cash_delta_after(session, owner, cur, day_end) if target_day < today else Decimal(0)
        cash_close = max(Decimal(0), cur_cash_now - cash_after)
        cash_open = max(Decimal(0), cash_close - day_cash_delta)

        opening_mkt = Decimal(0)
        closing_mkt = Decimal(0)
        closing_mkt_no_fund_est = Decimal(0)
        cn_fund_pnl = Decimal(0)
        feeder_proxy_pnl = Decimal(0)
        equity_pnl = Decimal(0)
        crypto_pnl = Decimal(0)
        effective_day_sell_proceeds: dict[str, Decimal] = {}
        effective_day_sell_proceeds_no_est: dict[str, Decimal] = {}

        tier_values: dict[str, Decimal] = {
            'market_quote': Decimal(0),
            'feeder_estimate': Decimal(0),
            'carry_nav': Decimal(0),
            'official_nav': Decimal(0),
            'cash': cash_close,
            'in_transit': Decimal(0),
        }

        cur_fund_settlements: dict[str, dict[str, Any]] = {}

        for asset in cur_assets:
            yahoo_sym = cal.resolve_yahoo_symbol(asset)
            fund_cn_code = cal.resolve_fund_cn_code(asset) if not yahoo_sym else None
            okx_inst = cal.resolve_okx_inst_id(asset) if (not yahoo_sym and not fund_cn_code) else None

            fetch_error: str | None = None
            yahoo_bars: list[tuple[datetime, Decimal]] = []
            yahoo_prev_close: Decimal | None = None
            okx_bars: list[tuple[datetime, Decimal]] = []
            fund_navs: list[tuple[date, Decimal]] = []

            if allow_network:
                if yahoo_sym:
                    if yahoo_sym not in yahoo_local:
                        try:
                            yahoo_local[yahoo_sym] = _get_cached_yahoo(yahoo_sym, '10d', force_live=force_live)
                        except Exception as exc:
                            yahoo_local[yahoo_sym] = exc
                    hit = yahoo_local[yahoo_sym]
                    if isinstance(hit, Exception):
                        fetch_error = str(hit)
                    else:
                        yahoo_bars, yahoo_prev_close = hit
                elif fund_cn_code:
                    if fund_cn_code not in fund_local:
                        try:
                            fund_local[fund_cn_code] = _get_cached_fund_nav(fund_cn_code, force_live=force_live)
                        except Exception as exc:
                            fund_local[fund_cn_code] = exc
                    hit = fund_local[fund_cn_code]
                    if isinstance(hit, Exception):
                        fetch_error = str(hit)
                    else:
                        fund_navs = hit
                elif okx_inst:
                    if okx_inst not in okx_local:
                        try:
                            okx_local[okx_inst] = _get_cached_okx(okx_inst, target_day, force_live=force_live)
                        except Exception as exc:
                            okx_local[okx_inst] = exc
                    hit = okx_local[okx_inst]
                    if isinstance(hit, Exception):
                        fetch_error = str(hit)
                    else:
                        okx_bars = hit
                else:
                    fetch_error = '暂不支持该资产实时行情（缺少市场标识）'
            else:
                fetch_error = '离线只读模式'

            start_qty, intraday_deltas, has_qty_missing, basis_str, asset_estimated, qty_err, fund_adj = _resolve_asset_quantity(
                session, owner, asset, manual_history, day_start, day_end,
                yahoo_bars=yahoo_bars, okx_bars=okx_bars, fund_navs=fund_navs,
                fund_cn_code=fund_cn_code, yahoo_sym=yahoo_sym, okx_inst=okx_inst,
                fetch_error=fetch_error,
            )

            # Fallback known market value for unvalued items (Section 3.1: show known value, never fabricate shares)
            known_val = _d_opt(asset.get('value'))
            cal_hit = cal_fallback_map.get((cur, asset['key']))
            if has_qty_missing and fetch_error and cal_hit is not None:
                c_entry, _ = cal_hit
                c_qty = _d_opt(c_entry.get('quantity'))
                c_tier = str(c_entry.get('valuation_tier') or '')
                if c_qty is not None and c_qty > 0 and c_tier != 'unvalued':
                    start_qty = c_qty
                    has_qty_missing = False
                    basis_str = str(c_entry.get('quantity_basis') or 'calendar_cached')

            if has_qty_missing or (start_qty <= 0 and not intraday_deltas and not fund_adj['has_day_activity']):
                if not has_qty_missing:
                    continue
                miss_reason = fetch_error or qty_err or '缺少持仓份额或净值日期'
                unvalued_items.append({
                    'asset_key': asset['key'],
                    'symbol': asset['symbol'],
                    'currency': cur,
                    'known_value': _fmt(known_val, 4) if known_val is not None else None,
                    'reason': miss_reason,
                })
                _record_per_asset(
                    asset, cur,
                    category='cn_fund' if fund_cn_code else ('crypto' if okx_inst else 'equity'),
                    asset_type=subp._infer_asset_type(asset, fund_cn_code=fund_cn_code, okx_inst=okx_inst),
                    active_market=None,
                    valuation_tier='unvalued',
                    valuation_label='未计价',
                    is_unvalued=True,
                    unvalued_reason=miss_reason,
                    known_val_dec=known_val,
                    fund_code=fund_cn_code,
                )
                continue

            end_qty = max(Decimal(0), start_qty + sum((d[1] for d in intraday_deltas), Decimal(0)))

            if fetch_error:
                # Cold-start fallback: ONLY when live fetch + in-memory last-trusted both failed,
                # reuse persisted same-day `pnlcal` trusted per-asset data with original timestamp & stale warning.
                # Never overwrites fresher live data; stays unvalued if no trusted same-day calendar record exists.
                cal_reused = False
                if cal_hit is not None:
                    c_entry, c_doc_updated = cal_hit
                    c_status = str(c_entry.get('status') or '')
                    c_tier = str(c_entry.get('valuation_tier') or '')
                    c_ref = _d_opt(c_entry.get('ref_price'))
                    c_end = _d_opt(c_entry.get('end_price'))
                    if fund_cn_code:
                        if c_tier in {'official_nav', 'feeder_estimate', 'carry_nav'} and c_ref is not None and c_ref > 0:
                            eff_end = c_end if (c_end is not None and c_end > 0) else (c_ref if c_tier == 'carry_nav' else None)
                            if eff_end is not None and eff_end > 0:
                                orig_dt = _calendar_orig_dt_bj(target_day, c_entry.get('proxy_last_time'), c_doc_updated)
                                orig_time_str = orig_dt.strftime('%H:%M')
                                open_v = c_ref * start_qty
                                close_v = eff_end * end_qty
                                c_saved_qty = _d_opt(c_entry.get('quantity'))
                                c_saved_pnl = _d_opt(c_entry.get('pnl'))
                                if c_tier == 'carry_nav':
                                    a_pnl = Decimal(0)
                                elif c_saved_pnl is not None and c_saved_qty is not None and c_saved_qty == start_qty and end_qty == start_qty:
                                    a_pnl = c_saved_pnl
                                    close_v = open_v + a_pnl
                                else:
                                    a_pnl = (eff_end - c_ref) * start_qty
                                opening_mkt += open_v
                                closing_mkt += close_v
                                closing_mkt_no_fund_est += (open_v if c_tier == 'feeder_estimate' else close_v)
                                cn_fund_pnl += a_pnl
                                tier_values[c_tier] += close_v
                                quote_timestamps.append(orig_dt)
                                warn_msg = f'{asset["symbol"]} 实时行情不可用，已复用当日 {orig_time_str} 已保存日历可信数据（待更新）'
                                stale_warnings.append(warn_msg)
                                qstate_cal = _classify_cn_fund_quote_state(
                                    target_day=target_day, is_today=is_today, now_bj=now_bj,
                                    valuation_tier=c_tier, proxy_symbol=c_entry.get('proxy_symbol'),
                                    quote_dt_bj=orig_dt, used_fallback=True,
                                )
                                fund_details.append({
                                    'asset_key': asset['key'],
                                    'fund_code': fund_cn_code,
                                    'symbol': asset['symbol'],
                                    'currency': cur,
                                    'valuation_tier': c_tier,
                                    'valuation_label': '复用当日日历（待更新）',
                                    'proxy_symbol': c_entry.get('proxy_symbol'),
                                    'proxy_label': c_entry.get('proxy_symbol'),
                                    'proxy_ratio': c_entry.get('proxy_ratio'),
                                    'proxy_source': 'calendar_cache',
                                    'proxy_last_time': c_entry.get('proxy_last_time') or orig_dt.isoformat(),
                                    'proxy_return_pct': c_entry.get('proxy_return_pct'),
                                    'ex_div_amount': c_entry.get('ex_div_amount'),
                                    'ex_div_source': c_entry.get('ex_div_source'),
                                    'ex_div_evidence_url': c_entry.get('ex_div_evidence_url'),
                                    'quantity': decimal_text(start_qty),
                                    'quantity_basis': basis_str,
                                    'official_nav_date': c_entry.get('official_nav_date'),
                                    'ref_nav': decimal_text(c_ref),
                                    'current_nav': decimal_text(eff_end),
                                    'market_value': _fmt(close_v, 4),
                                    'pnl': _fmt(a_pnl, 6),
                                    'basis_text': warn_msg,
                                    'warning': warn_msg,
                                    **qstate_cal,
                                })
                                if c_tier == 'official_nav':
                                    all_asset_timelines.append({
                                        'currency': cur,
                                        'category': 'cn_fund',
                                        'is_feeder_est': False,
                                        'open_val': open_v,
                                        'close_val': close_v,
                                        'points': [],
                                        'constant_pnl': a_pnl,
                                    })
                                elif c_tier == 'feeder_estimate' and a_pnl != 0:
                                    all_asset_timelines.append({
                                        'currency': cur,
                                        'category': 'cn_fund',
                                        'is_feeder_est': True,
                                        'open_val': open_v,
                                        'close_val': close_v,
                                        'points': [{
                                            'ts': int(orig_dt.timestamp()),
                                            't': orig_time_str,
                                            'price': decimal_text(eff_end),
                                            'pnl': _fmt(a_pnl, 6) or '0',
                                        }],
                                        'constant_pnl': Decimal(0),
                                    })
                                valued_asset_keys.append(asset['key'])
                                _record_per_asset(
                                    asset, cur,
                                    category='cn_fund',
                                    asset_type='fund',
                                    active_market='CN' if c_tier == 'feeder_estimate' else None,
                                    valuation_tier=c_tier,
                                    valuation_label='复用当日日历（待更新）',
                                    is_feeder_est=(c_tier == 'feeder_estimate'),
                                    open_v=open_v,
                                    close_v=close_v,
                                    close_v_no_est=(open_v if c_tier == 'feeder_estimate' else close_v),
                                    pnl_v=a_pnl,
                                    pnl_no_est_v=(Decimal(0) if c_tier == 'feeder_estimate' else a_pnl),
                                    start_q=start_qty,
                                    end_q=end_qty,
                                    ref_p=c_ref,
                                    end_p=eff_end,
                                    fund_code=fund_cn_code,
                                    proxy_symbol=c_entry.get('proxy_symbol'),
                                    proxy_ratio=c_entry.get('proxy_ratio'),
                                    latest_quote_iso=c_entry.get('proxy_last_time') or orig_dt.isoformat(),
                                    warning_text=warn_msg,
                                    points_list=(
                                        [{
                                            'ts': int(orig_dt.timestamp()),
                                            't': orig_time_str,
                                            'val': _fmt(close_v, 6) or '0',
                                            'pnl': _fmt(a_pnl, 6) or '0',
                                        }]
                                        if (c_tier == 'feeder_estimate' and a_pnl != 0)
                                        else []
                                    ),
                                )
                                cal_reused = True
                    elif (yahoo_sym or okx_inst) and c_status in {'ok', 'provisional', 'closed'} and c_tier != 'unvalued':
                        if c_ref is not None and c_ref > 0:
                            eff_end = c_end if (c_end is not None and c_end > 0) else (c_ref if c_status == 'closed' else None)
                            if eff_end is not None and eff_end > 0:
                                category = 'crypto' if okx_inst else 'equity'
                                c_bars = _parse_cal_hhmm_bars(target_day, c_entry.get('points'))
                                if c_bars:
                                    a_pnl, end_price, raw_pts = cal.compute_asset_intraday_pnl(c_ref, c_bars, start_qty, intraday_deltas)
                                    open_v = c_ref * start_qty
                                    close_v = end_price * end_qty
                                    orig_dt = c_bars[-1][0]
                                    enriched_pts = [
                                        {
                                            'ts': int(dt_bj.timestamp()),
                                            't': pdict['t'],
                                            'price': pdict['price'],
                                            'pnl': pdict['pnl'],
                                        }
                                        for (dt_bj, _), pdict in zip(c_bars, raw_pts)
                                    ]
                                else:
                                    open_v = c_ref * start_qty
                                    close_v = eff_end * end_qty
                                    a_pnl = Decimal(0) if c_status == 'closed' else (eff_end - c_ref) * start_qty
                                    orig_dt = _calendar_orig_dt_bj(target_day, c_doc_updated)
                                    enriched_pts = (
                                        [{
                                            'ts': int(orig_dt.timestamp()),
                                            't': orig_dt.strftime('%H:%M'),
                                            'price': decimal_text(eff_end),
                                            'pnl': _fmt(a_pnl, 6) or '0',
                                        }]
                                        if a_pnl != 0
                                        else []
                                    )
                                opening_mkt += open_v
                                closing_mkt += close_v
                                closing_mkt_no_fund_est += close_v
                                if category == 'crypto':
                                    crypto_pnl += a_pnl
                                else:
                                    equity_pnl += a_pnl
                                tier_values['market_quote'] += close_v
                                quote_timestamps.append(orig_dt)
                                orig_time_str = orig_dt.strftime('%H:%M')
                                stale_warnings.append(
                                    f'{asset["symbol"]} 实时行情不可用，已复用当日 {orig_time_str} 已保存日历可信数据（待更新）'
                                )
                                if enriched_pts:
                                    all_asset_timelines.append({
                                        'currency': cur,
                                        'category': category,
                                        'is_feeder_est': False,
                                        'open_val': open_v,
                                        'close_val': close_v,
                                        'points': enriched_pts,
                                        'constant_pnl': Decimal(0),
                                    })
                                valued_asset_keys.append(asset['key'])
                                cal_sub_pts, cal_sub_flows = (
                                    subp.extract_asset_intraday_series_and_flows(c_ref, c_bars, start_qty, intraday_deltas)
                                    if c_bars
                                    else (
                                        [{
                                            'ts': int(orig_dt.timestamp()),
                                            't': orig_time_str,
                                            'val': _fmt(close_v, 6) or '0',
                                            'pnl': _fmt(a_pnl, 6) or '0',
                                        }] if a_pnl != 0 else [],
                                        [],
                                    )
                                )
                                cal_asset_mkt = str(asset.get('market') or '').upper()
                                cal_active_mkt = (
                                    'CRYPTO' if okx_inst
                                    else ('CN' if cal_asset_mkt in {'CN_SH', 'CN_SZ'} else (cal_asset_mkt if cal_asset_mkt in {'HK', 'US'} else None))
                                )
                                _record_per_asset(
                                    asset, cur,
                                    category=category,
                                    asset_type=subp._infer_asset_type(asset, fund_cn_code=None, okx_inst=okx_inst),
                                    active_market=cal_active_mkt,
                                    valuation_tier='market_quote',
                                    valuation_label='复用当日日历（待更新）',
                                    open_v=open_v,
                                    close_v=close_v,
                                    pnl_v=a_pnl,
                                    start_q=start_qty,
                                    end_q=end_qty,
                                    ref_p=c_ref,
                                    end_p=end_price if c_bars else eff_end,
                                    latest_quote_iso=orig_dt.isoformat(),
                                    warning_text=f'{asset["symbol"]} 实时行情不可用，已复用当日 {orig_time_str} 已保存日历可信数据（待更新）',
                                    points_list=cal_sub_pts,
                                    capital_flows_list=cal_sub_flows,
                                )
                                cal_reused = True

                if cal_reused:
                    continue
                # Weekend/holiday cold-restart guard: if exchange is CLOSED and live fetch failed, check persisted
                # `livepnl_assets` for a verified completed close (preserving same-day ref/pnl when target_day had trading!).
                if yahoo_sym and not okx_inst:
                    ex_mkt = _infer_yahoo_exchange_market(yahoo_sym, asset.get('market'))
                    persisted_close = _load_persisted_verified_closed_quote(
                        session, owner, target_day, asset['key'], ex_mkt, cal.now()
                    )
                    if persisted_close is not None and not intraday_deltas:
                        q_dt_bj = persisted_close['quote_dt_bj']
                        fetched_u = persisted_close['fetched_at_utc']
                        closed_px = persisted_close['end_price']
                        a_mkt_u = str(asset.get('market') or '').upper()
                        a_act_mkt = 'CN' if a_mkt_u in {'CN_SH', 'CN_SZ'} else (a_mkt_u if a_mkt_u in {'HK', 'US'} else None)
                        if persisted_close['mode'] == 'same_day_snapshot':
                            ref_px = persisted_close['ref_price']
                            open_v = ref_px * start_qty
                            close_v = closed_px * start_qty
                            saved_q = persisted_close.get('saved_start_qty')
                            saved_p = persisted_close.get('saved_pnl')
                            if saved_p is not None and saved_q is not None and saved_q == start_qty:
                                a_pnl = saved_p
                                close_v = open_v + a_pnl
                                restored_pts = persisted_close.get('saved_points') or []
                                restored_flows = persisted_close.get('saved_flows') or []
                            else:
                                a_pnl = (closed_px - ref_px) * start_qty
                                restored_pts = [{
                                    'ts': int(q_dt_bj.timestamp()),
                                    't': q_dt_bj.strftime('%H:%M'),
                                    'val': _fmt(close_v, 6) or '0',
                                    'pnl': _fmt(a_pnl, 6) or '0',
                                    'intraday_quote': True,
                                }] if a_pnl != 0 else []
                                restored_flows = []
                            opening_mkt += open_v
                            closing_mkt += close_v
                            closing_mkt_no_fund_est += close_v
                            equity_pnl += a_pnl
                            tier_values['market_quote'] += close_v
                            quote_timestamps.append(q_dt_bj)
                            valued_asset_keys.append(asset['key'])
                            if restored_pts:
                                all_asset_timelines.append({
                                    'currency': cur,
                                    'category': 'equity',
                                    'is_feeder_est': False,
                                    'open_val': open_v,
                                    'close_val': close_v,
                                    'points': [
                                        {
                                            'ts': int(p['ts']),
                                            't': str(p['t']),
                                            'price': decimal_text(closed_px),
                                            'pnl': str(p['pnl']),
                                        }
                                        for p in restored_pts
                                    ],
                                    'constant_pnl': Decimal(0),
                                })
                            _record_per_asset(
                                asset, cur,
                                category='equity',
                                asset_type=subp._infer_asset_type(asset, fund_cn_code=None, okx_inst=None),
                                active_market=a_act_mkt,
                                valuation_tier='market_quote',
                                valuation_label='市场实时报价',
                                open_v=open_v, close_v=close_v, pnl_v=a_pnl,
                                start_q=start_qty, end_q=start_qty, ref_p=ref_px, end_p=closed_px,
                                latest_quote_iso=q_dt_bj.isoformat(),
                                points_list=restored_pts,
                                capital_flows_list=restored_flows,
                            )
                            continue
                        carry_v = closed_px * start_qty
                        opening_mkt += carry_v
                        closing_mkt += carry_v
                        closing_mkt_no_fund_est += carry_v
                        tier_values['market_quote'] += carry_v
                        quote_timestamps.append(q_dt_bj)
                        valued_asset_keys.append(asset['key'])
                        # Seed in-memory trusted close with its original verified fetch timestamp so subsequent closed ticks avoid redundant fetches
                        with _QUOTE_CACHE_LOCK:
                            _LAST_TRUSTED_QUOTES[('yahoo', yahoo_sym)] = (fetched_u, q_dt_bj, ([(q_dt_bj, closed_px)], closed_px))
                        _record_per_asset(
                            asset, cur,
                            category='equity',
                            asset_type=subp._infer_asset_type(asset, fund_cn_code=None, okx_inst=None),
                            active_market=a_act_mkt,
                            valuation_tier='market_quote',
                            valuation_label='休市/盘前 · 沿用昨收',
                            open_v=carry_v, close_v=carry_v, pnl_v=Decimal(0),
                            start_q=start_qty, end_q=start_qty, ref_p=closed_px, end_p=closed_px,
                            latest_quote_iso=q_dt_bj.isoformat(),
                        )
                        continue
                if fund_cn_code:
                    persisted_nav = _load_persisted_verified_closed_fund_nav(
                        session, owner, target_day, fund_cn_code, cal.now()
                    )
                    if persisted_nav is not None and not fund_adj['has_day_activity']:
                        nav_d, ref_nav = persisted_nav
                        carry_v = ref_nav * start_qty
                        opening_mkt += carry_v
                        closing_mkt += carry_v
                        closing_mkt_no_fund_est += carry_v
                        tier_values['carry_nav'] += carry_v
                        valued_asset_keys.append(asset['key'])
                        with _QUOTE_CACHE_LOCK:
                            _LAST_TRUSTED_QUOTES[('fund_cn', fund_cn_code)] = (
                                cal.now(),
                                datetime(nav_d.year, nav_d.month, nav_d.day, 15, 0, tzinfo=BJ_TZ),
                                [(nav_d, ref_nav)],
                            )
                        proxy_cfg_r = cal.get_effective_fund_proxy(session, owner, fund_cn_code)
                        qstate_cls_r = _classify_cn_fund_quote_state(
                            target_day=target_day, is_today=is_today, now_bj=now_bj,
                            valuation_tier='carry_nav', proxy_symbol=proxy_cfg_r['proxy_symbol'] if proxy_cfg_r else None,
                            quote_dt_bj=None,
                        )
                        fund_details.append({
                            'asset_key': asset['key'],
                            'fund_code': fund_cn_code,
                            'symbol': asset['symbol'],
                            'currency': cur,
                            'valuation_tier': 'carry_nav',
                            'valuation_label': '周末休市 · 沿用净值' if target_day.weekday() >= 5 else '节假日休市 · 沿用净值',
                            'proxy_symbol': proxy_cfg_r['proxy_symbol'] if proxy_cfg_r else None,
                            'proxy_label': proxy_cfg_r.get('label') if proxy_cfg_r else None,
                            'proxy_ratio': decimal_text(proxy_cfg_r['ratio']) if (proxy_cfg_r and proxy_cfg_r.get('ratio') is not None) else None,
                            'proxy_source': proxy_cfg_r.get('source') if proxy_cfg_r else None,
                            'proxy_last_time': None,
                            'proxy_return_pct': None,
                            'ex_div_amount': None,
                            'ex_div_source': None,
                            'ex_div_evidence_url': None,
                            'quantity': decimal_text(start_qty),
                            'quantity_basis': basis_str,
                            'official_nav_date': nav_d.isoformat(),
                            'ref_nav': decimal_text(ref_nav),
                            'current_nav': decimal_text(ref_nav),
                            'market_value': _fmt(carry_v, 4),
                            'pnl': '0',
                            'basis_text': f'休市沿用 {nav_d.isoformat()} 正式净值 {decimal_text(ref_nav)}',
                            'warning': None,
                            **qstate_cls_r,
                        })
                        _record_per_asset(
                            asset, cur,
                            category='cn_fund', asset_type='fund', active_market=None,
                            valuation_tier='carry_nav',
                            valuation_label='周末休市 · 沿用净值' if target_day.weekday() >= 5 else '节假日休市 · 沿用净值',
                            open_v=carry_v, close_v=carry_v, pnl_v=Decimal(0),
                            start_q=start_qty, end_q=start_qty, ref_p=ref_nav, end_p=ref_nav,
                            fund_code=fund_cn_code,
                            proxy_symbol=proxy_cfg_r['proxy_symbol'] if proxy_cfg_r else None,
                            proxy_ratio=decimal_text(proxy_cfg_r['ratio']) if (proxy_cfg_r and proxy_cfg_r.get('ratio') is not None) else None,
                        )
                        continue
                unvalued_items.append({
                    'asset_key': asset['key'],
                    'symbol': asset['symbol'],
                    'currency': cur,
                    'known_value': _fmt(known_val, 4) if known_val is not None else None,
                    'reason': fetch_error,
                })
                _record_per_asset(
                    asset, cur,
                    category='cn_fund' if fund_cn_code else ('crypto' if okx_inst else 'equity'),
                    asset_type=subp._infer_asset_type(asset, fund_cn_code=fund_cn_code, okx_inst=okx_inst),
                    active_market=None,
                    valuation_tier='unvalued',
                    valuation_label='未计价',
                    is_unvalued=True,
                    unvalued_reason=fetch_error,
                    known_val_dec=known_val,
                    fund_code=fund_cn_code,
                )
                continue

            # --- Branch A: CN Mutual Funds (FUND_CN) ---
            if fund_cn_code:
                cn_td = market_sessions.is_trading_day_detailed('CN_SH', target_day)
                if cn_td.get('calendar_degraded') or cn_td.get('is_anomaly'):
                    calendar_degraded = True
                nav_map = dict(fund_navs)
                nav_today = nav_map.get(target_day)
                prev_hit = cal.nav_at_or_before(fund_navs, target_day - timedelta(days=1))
                proxy_cfg = cal.get_effective_fund_proxy(session, owner, fund_cn_code)

                if nav_today is not None and prev_hit is not None:
                    # Official NAV disclosed for target_day
                    prev_nav = prev_hit[1]
                    open_v, close_v, a_pnl, fund_end_qty, sell_proc_map = cal.evaluate_fund_cn_day_position(
                        start_qty=start_qty, ref_nav=prev_nav, cur_nav=nav_today, adj=fund_adj
                    )
                    effective_day_sell_proceeds.update(sell_proc_map)
                    opening_mkt += open_v
                    closing_mkt += close_v
                    closing_mkt_no_fund_est += close_v
                    cn_fund_pnl += a_pnl
                    tier_values['official_nav'] += close_v
                    idem_key = f'{fund_cn_code}:{asset["symbol"]}:{target_day.isoformat()}:{decimal_text(nav_today)}'
                    cur_fund_settlements[fund_cn_code] = {
                        'fund_code': fund_cn_code,
                        'symbol': asset['symbol'],
                        'nav_date': target_day.isoformat(),
                        'nav': decimal_text(nav_today),
                        'prev_nav': decimal_text(prev_nav),
                        'quantity': decimal_text(start_qty),
                        'official_pnl': _fmt(a_pnl, 6),
                        'official_value': _fmt(close_v, 6),
                        'idempotency_key': idem_key,
                    }
                    qstate_off = _classify_cn_fund_quote_state(
                        target_day=target_day, is_today=is_today, now_bj=now_bj,
                        valuation_tier='official_nav', proxy_symbol=proxy_cfg['proxy_symbol'] if proxy_cfg else None,
                        quote_dt_bj=None,
                    )
                    fund_details.append({
                        'asset_key': asset['key'],
                        'fund_code': fund_cn_code,
                        'symbol': asset['symbol'],
                        'currency': cur,
                        'valuation_tier': 'official_nav',
                        'valuation_label': '官方净值已确认',
                        'proxy_symbol': proxy_cfg['proxy_symbol'] if proxy_cfg else None,
                        'proxy_label': proxy_cfg.get('label') if proxy_cfg else None,
                        'proxy_ratio': proxy_cfg.get('ratio') if proxy_cfg else None,
                        'proxy_source': proxy_cfg.get('source') if proxy_cfg else None,
                        'proxy_last_time': None,
                        'proxy_return_pct': None,
                        'ex_div_amount': None,
                        'ex_div_source': None,
                        'ex_div_evidence_url': None,
                        'quantity': decimal_text(start_qty),
                        'quantity_basis': basis_str,
                        'official_nav_date': target_day.isoformat(),
                        'ref_nav': decimal_text(prev_nav),
                        'current_nav': decimal_text(nav_today),
                        'market_value': _fmt(close_v, 4),
                        'pnl': _fmt(a_pnl, 6),
                        'basis_text': f'已按 {target_day.isoformat()} 正式单位净值 {decimal_text(nav_today)} 结算',
                        'warning': None,
                        **qstate_off,
                    })
                    all_asset_timelines.append({
                        'currency': cur,
                        'category': 'cn_fund',
                        'is_feeder_est': False,
                        'open_val': open_v,
                        'close_val': close_v,
                        'points': [],  # Official daily NAV applies at settlement timestamp, not fabricated intraday
                        'constant_pnl': a_pnl,
                    })
                    valued_asset_keys.append(asset['key'])
                    fund_flows = _build_cn_fund_cap_flows(
                        cap_flow=close_v - open_v - a_pnl,
                        sub_pts=[],
                        target_day=target_day,
                        is_today=is_today,
                        now_bj=now_bj,
                    )
                    _record_per_asset(
                        asset, cur,
                        category='cn_fund',
                        asset_type='fund',
                        active_market='CN' if proxy_cfg else None,
                        valuation_tier='official_nav',
                        valuation_label='官方净值已确认',
                        open_v=open_v,
                        close_v=close_v,
                        pnl_v=a_pnl,
                        start_q=start_qty,
                        end_q=fund_end_qty,
                        ref_p=prev_nav,
                        end_p=nav_today,
                        fund_code=fund_cn_code,
                        proxy_symbol=proxy_cfg['proxy_symbol'] if proxy_cfg else None,
                        proxy_ratio=decimal_text(proxy_cfg['ratio']) if (proxy_cfg and proxy_cfg.get('ratio') is not None) else None,
                        latest_quote_iso=None,
                        points_list=[],
                        capital_flows_list=fund_flows,
                    )
                elif not _is_cn_trading_day(target_day):
                    # Weekend or CN public holiday: carry last official NAV cleanly with 0 price change
                    if prev_hit is None:
                        unvalued_items.append({
                            'asset_key': asset['key'], 'symbol': asset['symbol'], 'currency': cur,
                            'known_value': _fmt(known_val, 4) if known_val is not None else None,
                            'reason': '缺少最近正式净值',
                        })
                        _record_per_asset(
                            asset, cur,
                            category='cn_fund', asset_type='fund', active_market=None,
                            valuation_tier='unvalued', valuation_label='未计价',
                            is_unvalued=True, unvalued_reason='缺少最近正式净值',
                            known_val_dec=known_val, fund_code=fund_cn_code,
                        )
                        continue
                    ref_nav = prev_hit[1]
                    open_v, close_v, a_pnl, fund_end_qty, sell_proc_map = cal.evaluate_fund_cn_day_position(
                        start_qty=start_qty, ref_nav=ref_nav, cur_nav=ref_nav, adj=fund_adj
                    )
                    effective_day_sell_proceeds.update(sell_proc_map)
                    effective_day_sell_proceeds_no_est.update(sell_proc_map)
                    opening_mkt += open_v
                    closing_mkt += close_v
                    closing_mkt_no_fund_est += close_v
                    cn_fund_pnl += a_pnl
                    tier_values['carry_nav'] += close_v
                    qstate_cls = _classify_cn_fund_quote_state(
                        target_day=target_day, is_today=is_today, now_bj=now_bj,
                        valuation_tier='carry_nav', proxy_symbol=proxy_cfg['proxy_symbol'] if proxy_cfg else None,
                        quote_dt_bj=None,
                    )
                    fund_details.append({
                        'asset_key': asset['key'],
                        'fund_code': fund_cn_code,
                        'symbol': asset['symbol'],
                        'currency': cur,
                        'valuation_tier': 'carry_nav',
                        'valuation_label': '周末休市 · 沿用净值' if target_day.weekday() >= 5 else '节假日休市 · 沿用净值',
                        'proxy_symbol': proxy_cfg['proxy_symbol'] if proxy_cfg else None,
                        'proxy_label': proxy_cfg.get('label') if proxy_cfg else None,
                        'proxy_ratio': proxy_cfg.get('ratio') if proxy_cfg else None,
                        'proxy_source': proxy_cfg.get('source') if proxy_cfg else None,
                        'proxy_last_time': None,
                        'proxy_return_pct': None,
                        'ex_div_amount': None,
                        'ex_div_source': None,
                        'ex_div_evidence_url': None,
                        'quantity': decimal_text(start_qty),
                        'quantity_basis': basis_str,
                        'official_nav_date': prev_hit[0].isoformat(),
                        'ref_nav': decimal_text(ref_nav),
                        'current_nav': decimal_text(ref_nav),
                        'market_value': _fmt(close_v, 4),
                        'pnl': _fmt(a_pnl, 6) or '0',
                        'basis_text': f'休市沿用 {prev_hit[0].isoformat()} 正式净值 {decimal_text(ref_nav)}',
                        'warning': None,
                        **qstate_cls,
                    })
                    valued_asset_keys.append(asset['key'])
                    cls_flows = _build_cn_fund_cap_flows(
                        cap_flow=close_v - open_v - a_pnl,
                        sub_pts=[],
                        target_day=target_day,
                        is_today=is_today,
                        now_bj=now_bj,
                    )
                    _record_per_asset(
                        asset, cur,
                        category='cn_fund', asset_type='fund', active_market=None,
                        valuation_tier='carry_nav',
                        valuation_label='周末休市 · 沿用净值' if target_day.weekday() >= 5 else '节假日休市 · 沿用净值',
                        open_v=open_v, close_v=close_v, pnl_v=a_pnl,
                        start_q=start_qty, end_q=fund_end_qty, ref_p=ref_nav, end_p=ref_nav,
                        fund_code=fund_cn_code,
                        proxy_symbol=proxy_cfg['proxy_symbol'] if proxy_cfg else None,
                        proxy_ratio=decimal_text(proxy_cfg['ratio']) if (proxy_cfg and proxy_cfg.get('ratio') is not None) else None,
                        capital_flows_list=cls_flows,
                    )
                else:
                    # Weekday before official NAV disclosure: ETF feeder proxy estimate OR pure-bond carry_nav
                    if prev_hit is None:
                        unvalued_items.append({
                            'asset_key': asset['key'], 'symbol': asset['symbol'], 'currency': cur,
                            'known_value': _fmt(known_val, 4) if known_val is not None else None,
                            'reason': '缺少前序正式净值，无法估值',
                        })
                        _record_per_asset(
                            asset, cur,
                            category='cn_fund', asset_type='fund', active_market=None,
                            valuation_tier='unvalued', valuation_label='未计价',
                            is_unvalued=True, unvalued_reason='缺少前序正式净值，无法估值',
                            known_val_dec=known_val, fund_code=fund_cn_code,
                        )
                        continue

                    proxy_done = False
                    pause_warning: str | None = None
                    if proxy_cfg:
                        proxy_sym = str(proxy_cfg['proxy_symbol']).strip().upper()
                        ratio = _d_opt(proxy_cfg.get('ratio')) or Decimal('0.95')
                        if proxy_sym not in yahoo_local:
                            try:
                                yahoo_local[proxy_sym] = _get_cached_yahoo(proxy_sym, '10d', force_live=force_live)
                            except Exception as exc:
                                yahoo_local[proxy_sym] = exc
                        p_hit = yahoo_local[proxy_sym]
                        if isinstance(p_hit, Exception):
                            # Cold-start fallback for feeder proxy ETF: reuse same-day saved calendar feeder_estimate if matching
                            if cal_hit is not None:
                                c_entry, c_doc_updated = cal_hit
                                c_ref = _d_opt(c_entry.get('ref_price'))
                                c_end = _d_opt(c_entry.get('end_price'))
                                if (
                                    c_entry.get('valuation_tier') == 'feeder_estimate'
                                    and str(c_entry.get('proxy_symbol') or '').upper() == proxy_sym
                                    and str(c_entry.get('official_nav_date') or '') == prev_hit[0].isoformat()
                                    and c_ref is not None and c_ref > 0
                                    and c_end is not None and c_end > 0
                                ):
                                    orig_dt = _calendar_orig_dt_bj(target_day, c_entry.get('proxy_last_time'), c_doc_updated)
                                    orig_time_str = orig_dt.strftime('%H:%M')
                                    open_v = c_ref * start_qty
                                    c_saved_qty = _d_opt(c_entry.get('quantity'))
                                    c_saved_pnl = _d_opt(c_entry.get('pnl'))
                                    if c_saved_pnl is not None and c_saved_qty is not None and c_saved_qty == start_qty and end_qty == start_qty:
                                        a_pnl = c_saved_pnl
                                        close_v = open_v + a_pnl
                                    else:
                                        a_pnl = (c_end - c_ref) * start_qty
                                        close_v = c_end * end_qty
                                    opening_mkt += open_v
                                    closing_mkt += close_v
                                    closing_mkt_no_fund_est += open_v
                                    cn_fund_pnl += a_pnl
                                    tier_values['feeder_estimate'] += close_v
                                    quote_timestamps.append(orig_dt)
                                    warn_msg = f'目标 ETF ({proxy_sym}) 实时行情不可用，已复用当日 {orig_time_str} 已保存日历估算数据（待更新）'
                                    stale_warnings.append(warn_msg)
                                    active_markets.add('CN')
                                    qstate_fb = _classify_cn_fund_quote_state(
                                        target_day=target_day, is_today=is_today, now_bj=now_bj,
                                        valuation_tier='feeder_estimate', proxy_symbol=proxy_sym,
                                        quote_dt_bj=orig_dt, used_fallback=True,
                                    )
                                    fund_details.append({
                                        'asset_key': asset['key'],
                                        'fund_code': fund_cn_code,
                                        'symbol': asset['symbol'],
                                        'currency': cur,
                                        'valuation_tier': 'feeder_estimate',
                                        'valuation_label': '复用当日日历估算（待更新）',
                                        'proxy_symbol': proxy_sym,
                                        'proxy_label': proxy_cfg.get('label') or proxy_sym,
                                        'proxy_ratio': c_entry.get('proxy_ratio') or decimal_text(ratio),
                                        'proxy_source': 'calendar_cache',
                                        'proxy_last_time': c_entry.get('proxy_last_time') or orig_dt.isoformat(),
                                        'proxy_return_pct': c_entry.get('proxy_return_pct'),
                                        'ex_div_amount': c_entry.get('ex_div_amount'),
                                        'ex_div_source': c_entry.get('ex_div_source'),
                                        'ex_div_evidence_url': c_entry.get('ex_div_evidence_url'),
                                        'quantity': decimal_text(start_qty),
                                        'quantity_basis': basis_str,
                                        'official_nav_date': prev_hit[0].isoformat(),
                                        'ref_nav': decimal_text(c_ref),
                                        'current_nav': decimal_text(c_end),
                                        'market_value': _fmt(close_v, 4),
                                        'pnl': _fmt(a_pnl, 6),
                                        'basis_text': warn_msg,
                                        'warning': warn_msg,
                                        **qstate_fb,
                                    })
                                    all_asset_timelines.append({
                                        'currency': cur,
                                        'category': 'cn_fund',
                                        'is_feeder_est': True,
                                        'open_val': open_v,
                                        'close_val': close_v,
                                        'points': [{
                                            'ts': int(orig_dt.timestamp()),
                                            't': orig_time_str,
                                            'price': decimal_text(c_end),
                                            'pnl': _fmt(a_pnl, 6) or '0',
                                        }],
                                        'constant_pnl': Decimal(0),
                                    })
                                    valued_asset_keys.append(asset['key'])
                                    _record_per_asset(
                                        asset, cur,
                                        category='cn_fund', asset_type='fund', active_market='CN',
                                        valuation_tier='feeder_estimate',
                                        valuation_label='复用当日日历估算（待更新）',
                                        is_feeder_est=True,
                                        open_v=open_v, close_v=close_v, close_v_no_est=open_v,
                                        pnl_v=a_pnl, pnl_no_est_v=Decimal(0),
                                        start_q=start_qty, end_q=end_qty, ref_p=c_ref, end_p=c_end,
                                        fund_code=fund_cn_code, proxy_symbol=proxy_sym,
                                        proxy_ratio=c_entry.get('proxy_ratio') or decimal_text(ratio),
                                        latest_quote_iso=c_entry.get('proxy_last_time') or orig_dt.isoformat(),
                                        warning_text=warn_msg,
                                        points_list=[{
                                            'ts': int(orig_dt.timestamp()),
                                            't': orig_time_str,
                                            'val': _fmt(close_v, 6) or '0',
                                            'pnl': _fmt(a_pnl, 6) or '0',
                                        }],
                                    )
                                    proxy_done = True
                            if not proxy_done:
                                pause_warning = f'目标 ETF ({proxy_sym}) 行情暂时不可用，沿用前序净值：{p_hit}'
                        else:
                            p_bars, p_prev = p_hit
                            pv = cal.compute_fund_cn_proxy_valuation(
                                proxy_sym=proxy_sym,
                                ratio=ratio,
                                prev_nav_date=prev_hit[0],
                                prev_nav=prev_hit[1],
                                start_qty=start_qty,
                                target_day=target_day,
                                p_bars=p_bars,
                                p_prev_close=p_prev,
                                allow_event_fetch=False,
                            )
                            if pv.get('paused'):
                                pause_warning = pv.get('reason')
                            elif pv.get('ok'):
                                base_nav = pv['base_nav']
                                est_nav = pv['est_nav']
                                est_nav_exact = pv.get('est_nav_exact') or est_nav
                                open_v, close_v, a_pnl, fund_end_qty, sell_proc_map = cal.evaluate_fund_cn_day_position(
                                    start_qty=start_qty, ref_nav=base_nav, cur_nav=est_nav_exact, adj=fund_adj
                                )
                                effective_day_sell_proceeds.update(sell_proc_map)
                                # Baseline "基金维持昨值" holds base_nav for un-redeemed/unpriced shares while retaining buy fees & confirmed redemption PnL
                                _, close_v_no_est, pnl_no_est, _, sell_proc_no_est_map = cal.evaluate_fund_cn_day_position(
                                    start_qty=start_qty, ref_nav=base_nav, cur_nav=base_nav, adj=fund_adj
                                )
                                effective_day_sell_proceeds_no_est.update(sell_proc_no_est_map)
                                opening_mkt += open_v
                                closing_mkt += close_v
                                closing_mkt_no_fund_est += close_v_no_est
                                cn_fund_pnl += a_pnl
                                has_bars = bool(pv.get('has_intraday_bars'))
                                tier_key = 'feeder_estimate' if has_bars else 'carry_nav'
                                if tier_key == 'feeder_estimate':
                                    feeder_proxy_pnl += (a_pnl - pnl_no_est)
                                tier_values[tier_key] += close_v

                                p_last_iso = pv.get('proxy_last_time')
                                p_last_dt = vc.parse_iso_bj(p_last_iso)
                                used_fb_proxy = proxy_sym in fallback_syms
                                qstate_fd = _classify_cn_fund_quote_state(
                                    target_day=target_day, is_today=is_today, now_bj=now_bj,
                                    valuation_tier=tier_key, proxy_symbol=proxy_sym,
                                    quote_dt_bj=p_last_dt, used_fallback=used_fb_proxy,
                                )
                                active_markets.add('CN')
                                fd_warning: str | None = None
                                if p_last_dt is not None:
                                    quote_timestamps.append(p_last_dt)
                                if qstate_fd['delay_frozen']:
                                    lag_min = max(1, int((qstate_fd.get('quote_lag_sec') or STALE_QUOTE_THRESHOLD_SEC) // 60))
                                    fd_warning = f'交易中 {proxy_sym} 报价延迟约 {lag_min} 分钟，已冻结沿用最近可信值'
                                    if not any(proxy_sym in w for w in stale_warnings):
                                        stale_warnings.append(fd_warning)

                                ratio_pct = int((ratio * Decimal('100')).quantize(Decimal('1')))
                                ret_pct = pv['ret_pct']
                                ex_div = pv['ex_div']
                                sign_str = '+' if ret_pct > 0 else ''
                                ex_div_str = f'（含除息 +{decimal_text(ex_div)}）' if ex_div and ex_div > 0 else ''
                                if not has_bars:
                                    val_label = '盘前/休市 · 沿用净值'
                                    basis_text = f'等待 {proxy_sym} 今日开盘报价，暂沿用 {prev_hit[0].isoformat()} 净值 {decimal_text(base_nav)}'
                                elif qstate_fd['delay_frozen']:
                                    val_label = '延迟冻结 · 沿用估算'
                                    basis_text = f'参考 {proxy_sym} {sign_str}{ret_pct}%{ex_div_str} × 模型假设{ratio_pct}%（交易中报价延迟，已冻结最近可信值）'
                                else:
                                    is_closed_now = (not is_today) or (now_bj.hour >= 15)
                                    val_label = '收盘估算' if is_closed_now else ('午休沿用估算' if _is_cn_lunch_break(now_bj) else '联接盘中估算')
                                    basis_text = f'参考 {proxy_sym} {sign_str}{ret_pct}%{ex_div_str} × 模型假设{ratio_pct}%（目标 ETF 仅作报价来源）'

                                if has_bars and p_last_iso:
                                    with localcontext() as ctx:
                                        ctx.prec = 36
                                        est_adj_ret = ratio * (pv.get('proxy_ret') or Decimal(0)) * Decimal('100')
                                        est_raw_ret = ratio * (pv.get('proxy_raw_ret') if pv.get('proxy_raw_ret') is not None else (pv.get('proxy_ret') or Decimal(0))) * Decimal('100')
                                    close_estimate_metas.append({
                                        'fund_code': fund_cn_code,
                                        'symbol': asset['symbol'],
                                        'date': target_day.isoformat(),
                                        'prev_nav_date': prev_hit[0].isoformat(),
                                        'proxy_symbol': proxy_sym,
                                        'ratio': decimal_text(ratio),
                                        'chained_days': int(pv.get('chained_days') or 0),
                                        'est_adj_ret_pct': fer._fmt_pp(est_adj_ret, 4),
                                        'est_raw_ret_pct': fer._fmt_pp(est_raw_ret, 4),
                                        'ex_div_amount': decimal_text(ex_div) if ex_div and ex_div > 0 else '0',
                                        'ex_div_source': pv.get('ex_div_source'),
                                        'proxy_close': decimal_text(pv.get('proxy_last_price')),
                                        'proxy_prev_close': decimal_text(pv.get('proxy_ref_price')),
                                        'proxy_last_time': p_last_iso,
                                    })

                                fund_details.append({
                                    'asset_key': asset['key'],
                                    'fund_code': fund_cn_code,
                                    'symbol': asset['symbol'],
                                    'currency': cur,
                                    'valuation_tier': tier_key,
                                    'valuation_label': val_label,
                                    'proxy_symbol': proxy_sym,
                                    'proxy_label': proxy_cfg.get('label') or proxy_sym,
                                    'proxy_ratio': decimal_text(ratio),
                                    'proxy_source': proxy_cfg.get('source'),
                                    'proxy_last_time': p_last_iso,
                                    'proxy_return_pct': decimal_text(ret_pct),
                                    'ex_div_amount': decimal_text(ex_div) if ex_div and ex_div > 0 else None,
                                    'ex_div_source': pv.get('ex_div_source'),
                                    'ex_div_evidence_url': pv.get('ex_div_evidence_url'),
                                    'quantity': decimal_text(start_qty),
                                    'quantity_basis': basis_str,
                                    'official_nav_date': prev_hit[0].isoformat(),
                                    'ref_nav': decimal_text(base_nav),
                                    'current_nav': decimal_text(est_nav),
                                    'market_value': _fmt(close_v, 4),
                                    'pnl': _fmt(a_pnl, 6),
                                    'basis_text': basis_text,
                                    'warning': fd_warning,
                                    **qstate_fd,
                                })
                                timeline_pts, fd_sub_pts, fd_flows = cal.evaluate_fund_cn_intraday_timeline(
                                    target_day=target_day,
                                    start_qty=start_qty,
                                    base_nav=base_nav,
                                    ratio=ratio,
                                    ex_div=ex_div,
                                    proxy_ref_price=pv.get('proxy_ref_price'),
                                    intraday_points=pv.get('intraday_points') or [],
                                    adj=fund_adj,
                                    is_today=is_today,
                                    now_bj=now_bj,
                                )
                                all_asset_timelines.append({
                                    'currency': cur,
                                    'category': 'cn_fund',
                                    'is_feeder_est': True,
                                    'open_val': open_v,
                                    'close_val': close_v,
                                    'points': timeline_pts,
                                    'constant_pnl': Decimal(0),
                                })
                                valued_asset_keys.append(asset['key'])
                                if is_today and cn_is_trading_day and pv.get('proxy_ref_price') is not None and not qstate_fd.get('delay_frozen'):
                                    live_recompute_assets.append({
                                        'kind': 'feeder_fund',
                                        'asset_key': asset['key'],
                                        'fund_code': fund_cn_code,
                                        'currency': cur,
                                        'proxy_sym': proxy_sym,
                                        'ratio': decimal_text(ratio),
                                        'base_nav': decimal_text(base_nav),
                                        'p_ref': decimal_text(pv['proxy_ref_price']),
                                        'ex_div': decimal_text(ex_div) if ex_div else '0',
                                        'start_qty': decimal_text(start_qty),
                                        'base_tier': tier_key,
                                        'base_est_nav': decimal_text(est_nav_exact),
                                        'base_pnl': decimal_text(a_pnl),
                                        'base_close_val': decimal_text(close_v),
                                        'base_no_est_pnl': decimal_text(pnl_no_est),
                                        'base_no_est_close_val': decimal_text(close_v_no_est),
                                        'base_sell_proceeds': {k: decimal_text(v) for k, v in sell_proc_map.items()},
                                        'fund_adj': _serialize_fund_adj(fund_adj),
                                        'base_quote_at': p_last_iso,
                                    })
                                if not fd_sub_pts and not fd_flows:
                                    fd_flows = _build_cn_fund_cap_flows(
                                        cap_flow=close_v - open_v - a_pnl,
                                        sub_pts=[],
                                        target_day=target_day,
                                        is_today=is_today,
                                        now_bj=now_bj,
                                    )
                                _record_per_asset(
                                    asset, cur,
                                    category='cn_fund', asset_type='fund', active_market='CN',
                                    valuation_tier=tier_key,
                                    valuation_label=val_label,
                                    is_feeder_est=(tier_key == 'feeder_estimate'),
                                    open_v=open_v, close_v=close_v, close_v_no_est=close_v_no_est,
                                    pnl_v=a_pnl, pnl_no_est_v=pnl_no_est,
                                    start_q=start_qty, end_q=fund_end_qty, ref_p=base_nav, end_p=est_nav,
                                    fund_code=fund_cn_code, proxy_symbol=proxy_sym,
                                    proxy_ratio=decimal_text(ratio),
                                    latest_quote_iso=p_last_iso,
                                    warning_text=fd_warning,
                                    points_list=fd_sub_pts,
                                    capital_flows_list=fd_flows,
                                )
                                proxy_done = True

                    if not proxy_done:
                        # Pure bond fund (e.g. 007169) or unmapped/paused fund: carry last official NAV in total assets!
                        ref_nav = prev_hit[1]
                        open_v, close_v, a_pnl, fund_end_qty, sell_proc_map = cal.evaluate_fund_cn_day_position(
                            start_qty=start_qty, ref_nav=ref_nav, cur_nav=ref_nav, adj=fund_adj
                        )
                        effective_day_sell_proceeds.update(sell_proc_map)
                        effective_day_sell_proceeds_no_est.update(sell_proc_map)
                        opening_mkt += open_v
                        closing_mkt += close_v
                        closing_mkt_no_fund_est += close_v
                        cn_fund_pnl += a_pnl
                        tier_values['carry_nav'] += close_v
                        qstate_carry = _classify_cn_fund_quote_state(
                            target_day=target_day, is_today=is_today, now_bj=now_bj,
                            valuation_tier='carry_nav', proxy_symbol=proxy_cfg['proxy_symbol'] if proxy_cfg else None,
                            quote_dt_bj=None, paused=bool(pause_warning),
                        )
                        fund_details.append({
                            'asset_key': asset['key'],
                            'fund_code': fund_cn_code,
                            'symbol': asset['symbol'],
                            'currency': cur,
                            'valuation_tier': 'carry_nav',
                            'valuation_label': '暂停代理 · 沿用净值' if pause_warning else '日更基金 · 待晚间净值',
                            'proxy_symbol': proxy_cfg['proxy_symbol'] if proxy_cfg else None,
                            'proxy_label': proxy_cfg.get('label') if proxy_cfg else None,
                            'proxy_ratio': proxy_cfg.get('ratio') if proxy_cfg else None,
                            'proxy_source': proxy_cfg.get('source') if proxy_cfg else None,
                            'proxy_last_time': None,
                            'proxy_return_pct': None,
                            'ex_div_amount': None,
                            'ex_div_source': None,
                            'ex_div_evidence_url': None,
                            'quantity': decimal_text(start_qty),
                            'quantity_basis': basis_str,
                            'official_nav_date': prev_hit[0].isoformat(),
                            'ref_nav': decimal_text(ref_nav),
                            'current_nav': decimal_text(ref_nav),
                            'market_value': _fmt(close_v, 4),
                            'pnl': _fmt(a_pnl, 6) or '0',
                            'basis_text': pause_warning or f'纯债/未配代理基金原币市值沿用 {prev_hit[0].isoformat()} 官方净值 {decimal_text(ref_nav)}，晚间公布净值后统一更新',
                            'warning': pause_warning,
                            **qstate_carry,
                        })
                        if pause_warning:
                            stale_warnings.append(f'{asset["symbol"]}: {pause_warning}')
                        valued_asset_keys.append(asset['key'])
                        carry_flows = _build_cn_fund_cap_flows(
                            cap_flow=close_v - open_v - a_pnl,
                            sub_pts=[],
                            target_day=target_day,
                            is_today=is_today,
                            now_bj=now_bj,
                        )
                        _record_per_asset(
                            asset, cur,
                            category='cn_fund', asset_type='fund',
                            active_market=None,
                            valuation_tier='carry_nav',
                            valuation_label='暂停代理 · 沿用净值' if pause_warning else '日更基金 · 待晚间净值',
                            open_v=open_v, close_v=close_v, pnl_v=a_pnl,
                            start_q=start_qty, end_q=fund_end_qty, ref_p=ref_nav, end_p=ref_nav,
                            fund_code=fund_cn_code,
                            proxy_symbol=proxy_cfg['proxy_symbol'] if proxy_cfg else None,
                            proxy_ratio=decimal_text(proxy_cfg['ratio']) if (proxy_cfg and proxy_cfg.get('ratio') is not None) else None,
                            warning_text=pause_warning,
                            capital_flows_list=carry_flows,
                        )
                continue

            # --- Branch B: Stocks / ETFs (Yahoo) & Crypto (OKX) ---
            category = 'crypto' if okx_inst else 'equity'
            asset_mkt = str(asset.get('market') or '').upper()
            inferred_b_mkt = _infer_yahoo_exchange_market(yahoo_sym, asset_mkt) if yahoo_sym else None
            eff_b_mkt = inferred_b_mkt or asset_mkt
            asset_active_mkt: str | None = None
            if okx_inst or inferred_b_mkt == 'CRYPTO':
                asset_active_mkt = 'CRYPTO'
                active_markets.add('CRYPTO')
            else:
                asset_active_mkt = market_sessions.active_market_key(eff_b_mkt)
                if asset_active_mkt:
                    active_markets.add(asset_active_mkt)
            if eff_b_mkt:
                td_b = market_sessions.is_trading_day_detailed(eff_b_mkt, target_day)
                if td_b.get('calendar_degraded') or td_b.get('is_anomaly'):
                    calendar_degraded = True
            if yahoo_sym:
                ref_price, day_bars = cal.slice_day_bars(yahoo_bars, target_day, fallback_prev_close=yahoo_prev_close)
            else:
                ref_price, day_bars = cal.slice_day_bars(okx_bars, target_day)

            if ref_price is None or ref_price <= 0:
                unvalued_items.append({
                    'asset_key': asset['key'], 'symbol': asset['symbol'], 'currency': cur,
                    'known_value': _fmt(known_val, 4) if known_val is not None else None,
                    'reason': '缺少日初参考价',
                })
                _record_per_asset(
                    asset, cur,
                    category=category,
                    asset_type=subp._infer_asset_type(asset, fund_cn_code=None, okx_inst=okx_inst),
                    active_market=None,
                    valuation_tier='unvalued', valuation_label='未计价',
                    is_unvalued=True, unvalued_reason='缺少日初参考价',
                    known_val_dec=known_val,
                )
                continue

            if not day_bars and not intraday_deltas:
                # Market closed / before open: keep ref_price value cleanly in total assets with REAL last bar quote time!
                carry_v = ref_price * start_qty
                opening_mkt += carry_v
                closing_mkt += carry_v
                closing_mkt_no_fund_est += carry_v
                tier_values['market_quote'] += carry_v
                last_hist_dt = yahoo_bars[-1][0] if yahoo_bars else (okx_bars[-1][0] if okx_bars else None)
                if last_hist_dt is not None:
                    quote_timestamps.append(last_hist_dt)
                valued_asset_keys.append(asset['key'])
                if is_today and (okx_inst or yahoo_sym):
                    live_recompute_assets.append({
                        'kind': 'crypto' if okx_inst else 'equity',
                        'asset_key': asset['key'],
                        'currency': cur,
                        'okx_inst': okx_inst,
                        'yahoo_sym': yahoo_sym,
                        'base_price': decimal_text(ref_price),
                        'end_qty': decimal_text(start_qty),
                        'base_quote_at': last_hist_dt.isoformat() if last_hist_dt is not None else None,
                    })
                _record_per_asset(
                    asset, cur,
                    category=category,
                    asset_type=subp._infer_asset_type(asset, fund_cn_code=None, okx_inst=okx_inst),
                    active_market=asset_active_mkt,
                    valuation_tier='market_quote', valuation_label='休市/盘前 · 沿用昨收',
                    open_v=carry_v, close_v=carry_v, pnl_v=Decimal(0),
                    start_q=start_qty, end_q=start_qty, ref_p=ref_price, end_p=ref_price,
                    latest_quote_iso=last_hist_dt.isoformat() if last_hist_dt is not None else None,
                )
                continue

            a_pnl, end_price, raw_pts = cal.compute_asset_intraday_pnl(ref_price, day_bars, start_qty, intraday_deltas)
            open_v = ref_price * start_qty
            close_v = end_price * end_qty
            opening_mkt += open_v
            closing_mkt += close_v
            closing_mkt_no_fund_est += close_v
            if category == 'crypto':
                crypto_pnl += a_pnl
            else:
                equity_pnl += a_pnl
            tier_values['market_quote'] += close_v

            last_bar_dt: datetime | None = None
            if day_bars:
                last_bar_dt = day_bars[-1][0]
                quote_timestamps.append(last_bar_dt)

            sorted_deltas = sorted(intraday_deltas, key=lambda ch: ch[0])
            post_bar_deltas = [d for d in sorted_deltas if (not day_bars) or d[0] > day_bars[-1][0]]
            pt_dts = [dt_bj for dt_bj, _ in day_bars] + [d[0] for d in post_bar_deltas]
            enriched_pts: list[dict[str, Any]] = []
            for dt_bj, pdict in zip(pt_dts, raw_pts):
                enriched_pts.append({
                    'ts': int(dt_bj.timestamp()),
                    't': pdict['t'],
                    'price': pdict['price'],
                    'pnl': pdict['pnl'],
                })

            all_asset_timelines.append({
                'currency': cur,
                'category': category,
                'is_feeder_est': False,
                'open_val': open_v,
                'close_val': close_v,
                'points': enriched_pts,
                'constant_pnl': Decimal(0),
                'quote_source': 'okx_5m' if okx_inst else 'yahoo_5m',
            })
            valued_asset_keys.append(asset['key'])
            if is_today and (okx_inst or yahoo_sym):
                live_recompute_assets.append({
                    'kind': 'crypto' if okx_inst else 'equity',
                    'asset_key': asset['key'],
                    'currency': cur,
                    'okx_inst': okx_inst,
                    'yahoo_sym': yahoo_sym,
                    'base_price': decimal_text(end_price),
                    'end_qty': decimal_text(end_qty),
                    'base_quote_at': last_bar_dt.isoformat() if last_bar_dt is not None else None,
                })
            sub_pts, sub_flows = subp.extract_asset_intraday_series_and_flows(ref_price, day_bars, start_qty, intraday_deltas)
            _record_per_asset(
                asset, cur,
                category=category,
                asset_type=subp._infer_asset_type(asset, fund_cn_code=None, okx_inst=okx_inst),
                active_market=asset_active_mkt,
                valuation_tier='market_quote', valuation_label='市场实时报价',
                open_v=open_v, close_v=close_v, pnl_v=a_pnl,
                start_q=start_qty, end_q=end_qty, ref_p=ref_price, end_p=end_price,
                latest_quote_iso=last_bar_dt.isoformat() if last_bar_dt is not None else None,
                points_list=sub_pts,
                capital_flows_list=sub_flows,
            )

        fund_navs_by_code = {code: val for code, val in fund_local.items() if isinstance(val, list)}
        it_state = cal.compute_day_in_transit_state(
            session,
            owner,
            cur,
            target_day,
            fund_navs_by_code=fund_navs_by_code,
            effective_day_sell_proceeds=effective_day_sell_proceeds,
        )
        in_transit_open = it_state['in_transit_open']
        in_transit_close = it_state['in_transit_close']
        in_transit_close_no_est = in_transit_close
        for it_item in it_state['in_transit_items']:
            it_id = str(it_item.get('id') or '')
            if it_item.get('kind') == 'receivable' and it_id in effective_day_sell_proceeds_no_est and it_id in effective_day_sell_proceeds:
                in_transit_close_no_est -= (effective_day_sell_proceeds[it_id] - effective_day_sell_proceeds_no_est[it_id])
        tier_values['in_transit'] = in_transit_close
        pending_verification.extend(it_state['pending_verification'])
        for pv_item in it_state['pending_verification']:
            stale_warnings.append(f'{pv_item.get("symbol") or cur}: {pv_item["reason"]}')

        net_flow_orig = sum((_d(f.get('amount')) for f in day_flows), Decimal(0))
        per_currency[cur] = {
            'opening_mkt': opening_mkt,
            'closing_mkt': closing_mkt,
            'closing_mkt_no_fund_est': closing_mkt_no_fund_est,
            'cash_open': cash_open,
            'cash_close': cash_close,
            'in_transit_open': in_transit_open,
            'in_transit_close': in_transit_close,
            'in_transit_subscription': it_state['sub_close'],
            'in_transit_receivable': it_state['rec_close'],
            'in_transit_items': it_state['in_transit_items'],
            'opening_total': opening_mkt + cash_open + in_transit_open,
            'closing_total': closing_mkt + cash_close + in_transit_close,
            'closing_total_no_fund_est': closing_mkt_no_fund_est + cash_close + in_transit_close_no_est,
            'net_flow': net_flow_orig,
            'flows': day_flows,
            'cn_fund_pnl': cn_fund_pnl,
            'feeder_proxy_pnl': feeder_proxy_pnl,
            'equity_pnl': equity_pnl,
            'crypto_pnl': crypto_pnl,
            'tier_values': tier_values,
            'fund_settlements': cur_fund_settlements,
        }

    if calendar_degraded:
        degraded_msg = '沪深交易日历已超出官方覆盖范围，当前按工作日时段降级运行并禁止正式结算，请补充官方本地日历。'
        if degraded_msg not in stale_warnings:
            stale_warnings.append(degraded_msg)

    cov_descriptor = {
        'valued': sorted(set(valued_asset_keys)),
        'unvalued': sorted(str(u.get('asset_key') or '') for u in unvalued_items),
        'pending_ver': sorted(str(p.get('id') or p.get('reason') or '') for p in pending_verification),
        'currencies': sorted(per_currency.keys()),
    }
    coverage_sig = sha256(json.dumps(cov_descriptor, sort_keys=True, separators=(',', ':')).encode()).hexdigest()[:16]

    # Compute P3-A active-session quote health & provenance metadata
    active_quote_syms: list[str] = []
    fresh_active_syms: list[str] = []
    fallback_active_syms: list[str] = []
    failed_active_syms: list[str] = []
    quote_sources_used: set[str] = set()
    cur_eval_ts = int(now_bj.timestamp())

    def _is_market_active_now(mkt_code: str | None) -> bool:
        if not mkt_code:
            return False
        if mkt_code == 'CRYPTO':
            return True
        if not is_today:
            return False
        wins = _active_market_windows_for_day(target_day, {mkt_code})
        return any(w_s - 60 <= cur_eval_ts <= w_e + 60 for w_s, w_e in wins)

    for oi in sorted(need_okx):
        active_quote_syms.append(oi)
        hit = okx_local.get(oi)
        if isinstance(hit, Exception) or hit is None:
            failed_active_syms.append(oi)
        elif oi in fallback_syms:
            fallback_active_syms.append(oi)
            quote_sources_used.add('okx')
        else:
            real_q_dt = _extract_real_quote_dt_bj('okx', hit)
            if real_q_dt is not None and (cur_eval_ts - int(real_q_dt.timestamp())) > (STALE_QUOTE_THRESHOLD_SEC + 90) and is_today:
                fallback_active_syms.append(oi)
                quote_sources_used.add('okx')
            else:
                fresh_active_syms.append(oi)
                quote_sources_used.add('okx')

    for ys in sorted(need_yahoo):
        ymkt = market_sessions.active_market_key(_infer_yahoo_exchange_market(ys, yahoo_markets.get(ys)))
        if not _is_market_active_now(ymkt):
            continue
        active_quote_syms.append(ys)
        hit = yahoo_local.get(ys)
        if isinstance(hit, Exception) or hit is None:
            failed_active_syms.append(ys)
        elif ys in fallback_syms:
            fallback_active_syms.append(ys)
            quote_sources_used.add('yahoo')
        else:
            real_q_dt = _extract_real_quote_dt_bj('yahoo', hit)
            if real_q_dt is not None and (cur_eval_ts - int(real_q_dt.timestamp())) > (STALE_QUOTE_THRESHOLD_SEC + 90) and is_today:
                fallback_active_syms.append(ys)
                quote_sources_used.add('yahoo')
            else:
                fresh_active_syms.append(ys)
                quote_sources_used.add('yahoo')

    if allow_network and need_funds and any(not isinstance(v, Exception) for v in fund_local.values()):
        quote_sources_used.add('eastmoney')

    all_active_stale_or_failed = bool(active_quote_syms) and (len(fresh_active_syms) == 0)
    partial_active_stale = bool(active_quote_syms) and (len(fresh_active_syms) > 0) and bool(fallback_active_syms or failed_active_syms)
    primary_quote_source = '+'.join(sorted(quote_sources_used)) if quote_sources_used else ('cache' if fallback_syms else 'none')

    return {
        'date': target_day.isoformat(),
        'is_today': is_today,
        'evaluated_at': now_bj.isoformat(),
        'latest_quote_at': max(quote_timestamps).isoformat() if quote_timestamps else None,
        'quote_source': primary_quote_source,
        'active_quote_syms': active_quote_syms,
        'fresh_active_syms': fresh_active_syms,
        'fallback_active_syms': fallback_active_syms,
        'failed_active_syms': failed_active_syms,
        'fallback_syms': sorted(fallback_syms),
        'all_active_stale_or_failed': all_active_stale_or_failed,
        'partial_active_stale': partial_active_stale,
        'per_currency': per_currency,
        'fund_details': fund_details,
        'close_estimate_metas': close_estimate_metas,
        'active_markets': sorted(active_markets),
        'calendar_degraded': calendar_degraded,
        'settlement_allowed': not calendar_degraded,
        'unvalued_items': unvalued_items,
        'pending_verification': pending_verification,
        'valued_asset_keys': cov_descriptor['valued'],
        'coverage_sig': coverage_sig,
        'stale_warnings': stale_warnings,
        'all_asset_timelines': all_asset_timelines,
        'per_asset_records': per_asset_records,
        'raw_current_holding_assets': raw_current_holding_assets,
        'live_recompute_assets': live_recompute_assets,
        'watched_okx': sorted(need_okx),
        'watched_yahoo': sorted(need_yahoo),
        'yahoo_markets': yahoo_markets,
        'yahoo_cache': yahoo_local,
        'fund_cache': fund_local,
        'okx_cache': okx_local,
    }


def _annotate_flows_with_occurrence_fx(
    eval_res: dict[str, Any],
    fx_open_doc: dict[str, Any] | None,
    fx_current_doc: dict[str, Any] | None,
    target_day: date,
) -> bool:
    """Fix each external flow's FX snapshot to the rate available at its occurrence timestamp.

    When historical intraday FX is unavailable at flow time, carries opening FX (`fx_open_doc`)
    and marks `fx_estimated=True` (never retroactively applying future FX to earlier flows).
    Returns True if any flow used estimated opening FX.
    """
    fx_open_rates = (fx_open_doc or {}).get('rates') or {}
    fx_cur_rates = (fx_current_doc or {}).get('rates') or fx_open_rates
    fx_open_date = (fx_open_doc or {}).get('fx_as_of_date') or (target_day - timedelta(days=1)).isoformat()
    fx_cur_date = (fx_current_doc or {}).get('fx_as_of_date') or target_day.isoformat()
    fx_cutoff_bj = cal.fx_effective_cutoff_bj(fx_open_doc, fx_current_doc, target_day)
    fx_cutoff_ts = int(fx_cutoff_bj.timestamp()) if fx_cutoff_bj is not None else None
    rates_differ = bool(fx_open_rates and fx_cur_rates and fx_open_rates != fx_cur_rates)

    any_flow_fx_est = False
    for cdata in eval_res['per_currency'].values():
        annotated: list[dict[str, Any]] = []
        for fl in cdata.get('flows') or []:
            dt_f = vc.parse_iso_bj(fl.get('occurred_at'))
            f_ts = int(dt_f.timestamp()) if dt_f is not None else int(
                datetime(target_day.year, target_day.month, target_day.day, 0, 0, tzinfo=BJ_TZ).timestamp()
            )
            use_cur = (fx_cutoff_ts is None) or (f_ts >= fx_cutoff_ts)
            f_rates = fx_cur_rates if (use_cur and not rates_differ) or (fx_cutoff_ts is not None and f_ts >= fx_cutoff_ts) else fx_open_rates
            f_date = fx_cur_date if f_rates is fx_cur_rates else fx_open_date
            f_est = bool(rates_differ and f_rates is fx_open_rates)
            if f_est:
                any_flow_fx_est = True
            annotated.append({
                **fl,
                'ts': f_ts,
                'fx_rates': f_rates,
                'fx_as_of_date': f_date,
                'fx_estimated': f_est,
            })
        cdata['flows'] = annotated
    return any_flow_fx_est


def _reconstruct_intraday_points(
    eval_res: dict[str, Any],
    fx_open_doc: dict[str, Any] | None,
    fx_current_doc: dict[str, Any] | None,
    target_day: date,
    *,
    mark_backfilled: bool = False,
) -> list[dict[str, Any]]:
    """Build strictly future-free canonical intraday points from Beijing 00:00 through latest market bar.

    Strict anti-lookahead invariants:
    - At 00:00, net_pnl == 0 and FX == fx_open.
    - Evening official-NAV `constant_pnl` (points=[]) is NEVER back-projected onto intraday bars;
      it enters only at the dedicated settlement/correction point appended by the caller.
    - Latest/EOD FX (`fx_current_doc`) is NEVER back-projected onto bars before `fx_cutoff_ts`;
      when intraday FX is unavailable, bars carry `fx_open_rates` and set `fx_estimated=True`.
    """
    per_cur = eval_res['per_currency']
    day_start = datetime(target_day.year, target_day.month, target_day.day, 0, 0, 0, tzinfo=BJ_TZ)
    fx_open_rates = (fx_open_doc or {}).get('rates') or {}
    fx_cur_rates = (fx_current_doc or {}).get('rates') or fx_open_rates
    fx_open_date = (fx_open_doc or {}).get('fx_as_of_date') or (target_day - timedelta(days=1)).isoformat()
    fx_cur_date = (fx_current_doc or {}).get('fx_as_of_date') or target_day.isoformat()
    fx_cutoff_bj = cal.fx_effective_cutoff_bj(fx_open_doc, fx_current_doc, target_day)
    fx_cutoff_ts = int(fx_cutoff_bj.timestamp()) if fx_cutoff_bj is not None else None
    rates_differ = bool(fx_open_rates and fx_cur_rates and fx_open_rates != fx_cur_rates)

    # Collect only genuine historical bar timestamps & external flow timestamps (no future settlement leak!)
    ts_set: set[int] = {int(day_start.timestamp())}
    for item in eval_res['all_asset_timelines']:
        for pt in item['points']:
            ts_set.add(int(pt['ts']))
    for cur_data in per_cur.values():
        for fl in cur_data['flows']:
            f_ts = fl.get('ts')
            if f_ts is not None:
                ts_set.add(int(f_ts))
            else:
                dt_f = vc.parse_iso_bj(fl.get('occurred_at'))
                if dt_f is not None:
                    ts_set.add(int(dt_f.timestamp()))

    sorted_ts = sorted(ts_set)

    # Pre-index each asset's points by ts for O(N) forward-fill sweep
    asset_cursors: list[tuple[dict[str, Any], list[tuple[int, Decimal, Decimal | None]], int, Decimal, Decimal]] = []
    for item in eval_res['all_asset_timelines']:
        pts_sorted = sorted(
            (
                (
                    int(p['ts']),
                    _d(p['pnl']),
                    _d_opt(p.get('pnl_no_est')) if 'pnl_no_est' in p else None,
                )
                for p in item['points']
            ),
            key=lambda x: x[0],
        )
        asset_cursors.append((item, pts_sorted, 0, Decimal(0), Decimal(0)))

    points: list[dict[str, Any]] = []
    seq = 0
    for idx_t, ts in enumerate(sorted_ts):
        dt_bj = datetime.fromtimestamp(ts, timezone.utc).astimezone(BJ_TZ)
        is_start = idx_t == 0

        # Advance asset cursors
        cur_cn_pnl: dict[str, Decimal] = {c: Decimal(0) for c in per_cur}
        cur_cn_no_est_pnl: dict[str, Decimal] = {c: Decimal(0) for c in per_cur}
        cur_eq_pnl: dict[str, Decimal] = {c: Decimal(0) for c in per_cur}
        cur_cr_pnl: dict[str, Decimal] = {c: Decimal(0) for c in per_cur}

        for i in range(len(asset_cursors)):
            item, pts_sorted, ptr, last_p, last_p_no_est = asset_cursors[i]
            while ptr < len(pts_sorted) and pts_sorted[ptr][0] <= ts:
                last_p = pts_sorted[ptr][1]
                p_no_est = pts_sorted[ptr][2]
                if p_no_est is not None:
                    last_p_no_est = p_no_est
                elif not item['is_feeder_est']:
                    last_p_no_est = last_p
                ptr += 1
            asset_cursors[i] = (item, pts_sorted, ptr, last_p, last_p_no_est)

            c = item['currency']
            cat = item['category']
            # Strictly future-free: only intraday bar prices apply here; evening official NAV (pts_sorted==[])
            # stays 0 across intraday bars and is reconciled at the final settlement/correction point!
            eff_p = last_p if pts_sorted else Decimal(0)
            eff_p_no_est = last_p_no_est if pts_sorted else Decimal(0)
            if cat == 'cn_fund':
                cur_cn_pnl[c] += eff_p
                cur_cn_no_est_pnl[c] += eff_p_no_est
            elif cat == 'crypto':
                cur_cr_pnl[c] += eff_p
            else:
                cur_eq_pnl[c] += eff_p

        by_cur_payload: dict[str, dict[str, str]] = {}
        for c, cdata in per_cur.items():
            # Cumulative external flow in original currency up to ts
            flow_so_far = Decimal(0)
            for fl in cdata['flows']:
                f_ts = fl.get('ts')
                if f_ts is None:
                    dt_f = vc.parse_iso_bj(fl.get('occurred_at'))
                    f_ts = int(dt_f.timestamp()) if dt_f is not None else None
                if f_ts is not None and int(f_ts) <= ts:
                    flow_so_far += _d(fl.get('amount'))

            open_t = cdata['opening_total']
            pnl_all = cur_cn_pnl[c] + cur_eq_pnl[c] + cur_cr_pnl[c]
            pnl_no_est = cur_cn_no_est_pnl[c] + cur_eq_pnl[c] + cur_cr_pnl[c]
            tot_t = open_t + flow_so_far + pnl_all
            tot_no_est_t = open_t + flow_so_far + pnl_no_est

            by_cur_payload[c] = {
                'opening_total': _fmt(open_t, 6) or '0',
                'total_assets': _fmt(tot_t, 6) or '0',
                'total_assets_no_fund_est': _fmt(tot_no_est_t, 6) or '0',
                'net_flow': _fmt(flow_so_far, 6) or '0',
                'cn_fund_pnl': _fmt(cur_cn_pnl[c], 6) or '0',
                'equity_pnl': _fmt(cur_eq_pnl[c], 6) or '0',
                'crypto_pnl': _fmt(cur_cr_pnl[c], 6) or '0',
            }

        seq += 1
        # Strictly future-free FX: only use fx_cur_rates at or after a genuine fx_cutoff_ts (never on 00:00 or earlier bars!)
        use_cur_fx = (not is_start) and (not rates_differ or (fx_cutoff_ts is not None and ts >= fx_cutoff_ts))
        pt_fx_rates = fx_cur_rates if use_cur_fx else fx_open_rates
        pt_fx_date = fx_cur_date if use_cur_fx else fx_open_date
        pt_fx_est = bool((not is_start) and rates_differ and not use_cur_fx)
        bar_sources = sorted({
            str(item.get('quote_source') or '')
            for item in eval_res['all_asset_timelines']
            if item.get('quote_source') and any(int(p['ts']) == ts for p in item['points'])
        })
        bf_src = '+'.join(bar_sources) if bar_sources else (str(eval_res.get('quote_source') or 'history_rebuild') if (mark_backfilled and not is_start) else None)
        is_bf = bool(mark_backfilled and not is_start)
        points.append({
            'seq': seq,
            'ts': ts,
            't': dt_bj.strftime('%H:%M'),
            'backfilled': is_bf,
            'backfill_source': bf_src if is_bf else None,
            'quote_at': dt_bj.isoformat() if not is_start else None,
            'sampled_at': eval_res.get('evaluated_at'),
            'quote_source': bf_src or str(eval_res.get('quote_source') or 'baseline'),
            'is_fallback': False,
            'is_stale': False,
            'marker': None,
            'by_currency': by_cur_payload,
            'fx': {'rates': pt_fx_rates, 'as_of_date': pt_fx_date, 'is_estimated': pt_fx_est},
        })

    return points


def _build_current_point_snapshot(
    eval_res: dict[str, Any],
    fx_cur_doc: dict[str, Any] | None,
    target_day: date,
    ts: int,
    seq: int,
    *,
    marker: dict[str, Any] | None = None,
) -> dict[str, Any]:
    dt_bj = datetime.fromtimestamp(ts, timezone.utc).astimezone(BJ_TZ)
    fx_rates = (fx_cur_doc or {}).get('rates') or {}
    fx_date = (fx_cur_doc or {}).get('fx_as_of_date') or target_day.isoformat()
    by_cur_payload: dict[str, dict[str, str]] = {}
    for c, cdata in eval_res['per_currency'].items():
        open_t = cdata['opening_total']
        flow_all = cdata['net_flow']
        pnl_all = cdata['cn_fund_pnl'] + cdata['equity_pnl'] + cdata['crypto_pnl']
        # No-fund-est total removes ONLY feeder proxy estimate PnL while retaining buy fees, confirmed sells, official NAV, equity & crypto
        feeder_est_pnl = cdata.get('feeder_proxy_pnl')
        if feeder_est_pnl is None:
            feeder_est_pnl = sum(
                (_d(fd.get('pnl')) for fd in eval_res['fund_details'] if fd['currency'] == c and fd['valuation_tier'] == 'feeder_estimate'),
                Decimal(0),
            )
        tot_t = open_t + flow_all + pnl_all
        tot_no_est_t = open_t + flow_all + (pnl_all - feeder_est_pnl)
        by_cur_payload[c] = {
            'opening_total': _fmt(open_t, 6) or '0',
            'total_assets': _fmt(tot_t, 6) or '0',
            'total_assets_no_fund_est': _fmt(tot_no_est_t, 6) or '0',
            'net_flow': _fmt(flow_all, 6) or '0',
            'cn_fund_pnl': _fmt(cdata['cn_fund_pnl'], 6) or '0',
            'equity_pnl': _fmt(cdata['equity_pnl'], 6) or '0',
            'crypto_pnl': _fmt(cdata['crypto_pnl'], 6) or '0',
        }
    is_fb = bool(eval_res.get('all_active_stale_or_failed') and eval_res.get('fallback_active_syms')) or bool(eval_res.get('fallback_active_syms'))
    is_st = bool(eval_res.get('all_active_stale_or_failed') or eval_res.get('partial_active_stale'))
    return {
        'seq': seq,
        'ts': ts,
        't': dt_bj.strftime('%H:%M'),
        'backfilled': False,
        'backfill_source': None,
        'quote_at': eval_res.get('latest_quote_at'),
        'sampled_at': eval_res.get('evaluated_at'),
        'quote_source': str(eval_res.get('quote_source') or 'unknown'),
        'is_fallback': is_fb,
        'is_stale': is_st,
        'marker': marker,
        'by_currency': by_cur_payload,
        'fx': {'rates': fx_rates, 'as_of_date': fx_date},
    }


def _serialize_per_currency_summary(eval_res: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for c, d in eval_res['per_currency'].items():
        out[c] = {
            'opening_total': _fmt(d['opening_total'], 6) or '0',
            'closing_total': _fmt(d['closing_total'], 6) or '0',
            'closing_total_no_fund_est': _fmt(d['closing_total_no_fund_est'], 6) or '0',
            'cash_open': _fmt(d['cash_open'], 6) or '0',
            'cash_close': _fmt(d['cash_close'], 6) or '0',
            'in_transit_open': _fmt(d.get('in_transit_open'), 6) or '0',
            'in_transit_close': _fmt(d.get('in_transit_close'), 6) or '0',
            'in_transit_subscription': _fmt(d.get('in_transit_subscription'), 6) or '0',
            'in_transit_receivable': _fmt(d.get('in_transit_receivable'), 6) or '0',
            'in_transit_items': d.get('in_transit_items') or [],
            'net_flow': _fmt(d['net_flow'], 6) or '0',
            'flows': d['flows'],
            'cn_fund_pnl': _fmt(d['cn_fund_pnl'], 6) or '0',
            'equity_pnl': _fmt(d['equity_pnl'], 6) or '0',
            'crypto_pnl': _fmt(d['crypto_pnl'], 6) or '0',
            'tier_values': {k: (_fmt(v, 6) or '0') for k, v in d['tier_values'].items()},
        }
    return out


def _merge_staged_live_callbacks(
    target: list[tuple[str | None, Callable[[], None]]],
    incoming: list[tuple[str | None, Callable[[], None]]],
) -> None:
    for key, cb in incoming:
        if key is not None:
            for idx, (existing_key, _) in enumerate(target):
                if existing_key == key:
                    target[idx] = (key, cb)
                    break
            else:
                target.append((key, cb))
        else:
            target.append((None, cb))


@sa_event.listens_for(Session, 'after_transaction_create')
def _p0c_on_tx_create(ses, tx):
    ses.info.setdefault('_p0c_tx_stack', []).append(tx)


@sa_event.listens_for(Session, 'after_transaction_end')
def _p0c_on_tx_end(ses, tx):
    st = ses.info.get('_p0c_tx_stack')
    if st:
        if st[-1] is tx:
            st.pop()
        elif tx in st:
            st.remove(tx)
    staged: dict[int, list[tuple[str | None, Callable[[], None]]]] = ses.info.get('_p0c_live_staged') or {}
    if tx is not None:
        staged.pop(id(tx), None)


@sa_event.listens_for(Session, 'after_soft_rollback')
def _p0c_on_soft_rollback(ses, previous_transaction):
    staged: dict[int, list[tuple[str | None, Callable[[], None]]]] = ses.info.get('_p0c_live_staged') or {}
    if previous_transaction is not None:
        staged.pop(id(previous_transaction), None)


@sa_event.listens_for(Session, 'after_commit')
def _p0c_on_after_commit(ses):
    staged: dict[int, list[tuple[str | None, Callable[[], None]]]] = ses.info.get('_p0c_live_staged') or {}
    st = ses.info.get('_p0c_tx_stack') or []
    tx = st[-1] if st else ses.get_transaction()
    if tx is None:
        return
    items = staged.pop(id(tx), [])
    if not items:
        return
    if (tx.nested or ses.in_nested_transaction()) and tx.parent is not None:
        parent_list = staged.setdefault(id(tx.parent), [])
        _merge_staged_live_callbacks(parent_list, items)
        return
    for _, cb in items:
        cb()


_P1_HOLDING_MODELS = (Account, Batch, Event, Instrument, ManualSnapshot)
_P1_HOLDING_SETTING_PREFIXES = (
    'pos_actions:',
    'dca_plans:',
    'dca_execs:',
    'portfolio_cash:',
    'fund_proxy:',
    'pnlcal_qty:',
)
_P1_REVIEW_SETTING_PREFIX = f'{fer.REVIEW_PREFIX}:'
_P1_LIVE_SETTING_PREFIX = f'{LIVE_PREFIX}:'
_P1_SUB_ASSETS_PREFIX = f'{subp.SUB_ASSETS_PREFIX}:'


def _stage_setting_key_invalidation(ses, key: str | None) -> None:
    if not key or not isinstance(key, str):
        return
    if key in (ses.info.get('_p1_self_live_keys') or ()):
        return
    if key.startswith(_P1_HOLDING_SETTING_PREFIXES):
        parts = key.split(':', 2)
        owner = parts[1] if len(parts) >= 2 and not key.startswith('pnlcal_qty:') else request_owner.get()
        _stage_post_commit_live_callback(
            ses,
            f'p1_inv_h:{owner or "*"}',
            lambda o=owner: live_eng.invalidate_owner_cache(o, holdings=True),
        )
    elif key.startswith(_P1_REVIEW_SETTING_PREFIX):
        owner = key.split(':', 1)[1] if ':' in key else request_owner.get()
        _stage_post_commit_live_callback(
            ses,
            f'p1_inv_r:{owner or "*"}',
            lambda o=owner: live_eng.invalidate_owner_cache(o, review=True),
        )
    elif key.startswith(_P1_LIVE_SETTING_PREFIX) or key.startswith(_P1_SUB_ASSETS_PREFIX):
        parts = key.split(':', 2)
        owner = parts[1] if len(parts) >= 2 else request_owner.get()
        _stage_post_commit_live_callback(
            ses,
            f'p1_inv_d:{owner or "*"}',
            lambda o=owner: live_eng.invalidate_owner_cache(o, docs=True),
        )


def _extract_setting_key_from_stmt(stmt) -> str | None:
    try:
        vals = getattr(stmt, '_values', None)
        if isinstance(vals, dict):
            for col_k, bind_v in vals.items():
                col_name = getattr(col_k, 'name', None) or (str(col_k) if isinstance(col_k, str) else '')
                if col_name == 'key':
                    v = getattr(bind_v, 'value', bind_v)
                    return v if isinstance(v, str) else None
    except Exception:
        return None
    return None


@sa_event.listens_for(Session, 'before_flush')
def _p1_on_before_flush(ses, flush_context, instances):
    if ses.info.get('_p1_skip_invalidation'):
        return
    try:
        for obj in (*ses.new, *ses.dirty, *ses.deleted):
            if isinstance(obj, _P1_HOLDING_MODELS):
                owner = getattr(obj, 'owner_id', None) or request_owner.get()
                _stage_post_commit_live_callback(
                    ses,
                    f'p1_inv_h:{owner or "*"}',
                    lambda o=owner: live_eng.invalidate_owner_cache(o, holdings=True),
                )
            elif isinstance(obj, Setting):
                _stage_setting_key_invalidation(ses, getattr(obj, 'key', None))
    except Exception:
        pass


@sa_event.listens_for(Session, 'do_orm_execute')
def _p1_on_execute(state):
    if state.is_select:
        return
    ses = state.session
    if ses.info.get('_p1_skip_invalidation'):
        return
    if not (state.is_insert or state.is_update or state.is_delete):
        return
    try:
        stmt = state.statement
        tbl = getattr(stmt, 'table', None)
        tname = getattr(tbl, 'name', None)
        if tname == 'settings':
            skey = _extract_setting_key_from_stmt(stmt)
            if skey is not None:
                _stage_setting_key_invalidation(ses, skey)
            elif state.is_update or state.is_delete:
                owner = request_owner.get()
                _stage_post_commit_live_callback(
                    ses,
                    f'p1_inv_all:{owner or "*"}',
                    lambda o=owner: live_eng.invalidate_owner_cache(o, holdings=True, docs=True, review=True),
                )
        elif tname in {'accounts', 'import_batches', 'events', 'instruments', 'manual_snapshots'}:
            owner = request_owner.get()
            _stage_post_commit_live_callback(
                ses,
                f'p1_inv_h:{owner or "*"}',
                lambda o=owner: live_eng.invalidate_owner_cache(o, holdings=True),
            )
    except Exception:
        pass


def _stage_post_commit_live_callback(session, key: str | None, cb: Callable[[], None]) -> None:
    st = session.info.get('_p0c_tx_stack') or [] if hasattr(session, 'info') else []
    tx = st[-1] if st else (getattr(session, 'get_transaction', lambda: None)())
    if tx is None:
        cb()
        return
    staged: dict[int, list[tuple[str | None, Callable[[], None]]]] = session.info.setdefault('_p0c_live_staged', {})
    tx_items = staged.setdefault(id(tx), [])
    _merge_staged_live_callbacks(tx_items, [(key, cb)])


def sample_and_persist_live_day(
    session,
    owner: str,
    target_day: date | None = None,
    *,
    force_live: bool = False,
    allow_network: bool = True,
    sync_calendar_on_settle: bool = True,
    reset_opening_baseline: bool = False,
    review_backfill_out: dict[str, Any] | None = None,
    publish_sse: bool = True,
) -> dict[str, Any]:
    """Compute, atomically persist main+per-asset curve, and publish baseline/subscriptions/SSE strictly after outermost commit."""
    sample_started_at_utc = cal.now().astimezone(timezone.utc)
    start_holding_ver, start_docs_ver = live_eng.get_owner_invalidation_versions(owner)
    now_bj = sample_started_at_utc.astimezone(BJ_TZ)
    today = now_bj.date()
    day = target_day or today
    if day > today:
        raise HTTPException(422, '不能采样未来日期的实时组合数据。')

    day_str = day.isoformat()
    skey = live_setting_key(owner, day_str)
    existing_row = session.get(Setting, skey)
    existing: dict[str, Any] | None = (
        inflate_live_doc(existing_row.value)
        if existing_row and isinstance(existing_row.value, dict) and existing_row.value.get('schema') == LIVE_SCHEMA_VERSION
        else None
    )
    start_cver = int(existing.get('curve_version') or 1) if existing else 0
    start_seq = int(existing.get('latest_seq') or 0) if existing else 0

    fx_open_doc = fx_mod.get_historical_fx_rates(session, day - timedelta(days=1), allow_fetch=allow_network)
    fx_cur_doc = fx_mod.get_historical_fx_rates(session, day, allow_fetch=allow_network)

    portfolio = cal.load_portfolio(session)
    holding_view = build_holding_view(session, portfolio)
    manual_history = cal.manual_history(session)

    eval_res = _build_asset_series_and_snapshot(
        session, owner, day, holding_view, manual_history,
        force_live=force_live, allow_network=allow_network,
    )
    flow_fx_estimated = _annotate_flows_with_occurrence_fx(eval_res, fx_open_doc, fx_cur_doc, day)

    # Detect newly settled official CN fund NAVs (strictly idempotent per fund_code+symbol+nav_date+nav)
    prev_settled: dict[str, dict[str, Any]] = dict((existing or {}).get('settled_funds') or {})
    prev_fund_est: dict[str, dict[str, Any]] = dict((existing or {}).get('last_fund_estimates') or {})
    newly_settled: list[dict[str, Any]] = []

    for cdata in eval_res['per_currency'].values():
        for fcode, s_info in (cdata.get('fund_settlements') or {}).items():
            old_s = prev_settled.get(fcode)
            if old_s and old_s.get('idempotency_key') == s_info['idempotency_key']:
                continue  # Strict idempotency: already settled at this exact NAV
            est_prev = prev_fund_est.get(fcode)
            est_pnl = _d(est_prev.get('pnl')) if est_prev else Decimal(0)
            off_pnl = _d(s_info.get('official_pnl'))
            delta_pnl = off_pnl - est_pnl
            settled_entry = {
                **s_info,
                'settled_at': now_bj.isoformat(),
                'est_pnl_before': _fmt(est_pnl, 6) if est_prev else None,
                'delta_pnl': _fmt(delta_pnl, 6),
            }
            prev_settled[fcode] = settled_entry
            newly_settled.append(settled_entry)

    # Track latest intraday estimate for each feeder/carry fund BEFORE official NAV arrives
    for fd in eval_res['fund_details']:
        if fd['valuation_tier'] in {'feeder_estimate', 'carry_nav'}:
            prev_fund_est[fd['fund_code']] = {
                'fund_code': fd['fund_code'],
                'symbol': fd['symbol'],
                'valuation_tier': fd['valuation_tier'],
                'pnl': fd['pnl'],
                'market_value': fd['market_value'],
                'current_nav': fd['current_nav'],
                'captured_at': now_bj.isoformat(),
            }

    # Preserve pre-settlement estimate snapshot so user can toggle「当时估算」vs「最终结算」.
    # Freeze estimate_snapshot as soon as ANY fund settles to official NAV!
    estimate_snapshot = (existing or {}).get('estimate_snapshot')
    has_any_feeder_or_carry = any(fd['valuation_tier'] in {'feeder_estimate', 'carry_nav'} for fd in eval_res['fund_details'])
    if has_any_feeder_or_carry and not prev_settled:
        estimate_snapshot = {
            'captured_at': now_bj.isoformat(),
            'per_currency': _serialize_per_currency_summary(eval_res),
            'fund_details': eval_res['fund_details'],
            'fx_open': fx_open_doc,
            'fx_close': fx_cur_doc,
        }

    # Build or append canonical intraday points.
    # CRITICAL: NEVER stitch points across differing asset coverage scopes (e.g. 4 assets -> 8 assets -> 15 assets),
    # which would create fake vertical jumps in total_assets / net_pnl! Whenever coverage_sig changes, rebuild a
    # brand-new clean curve from 00:00 and bump curve_version so SSE/GET clients replace their points in full.
    existing_points: list[dict[str, Any]] = [] if reset_opening_baseline else list((existing or {}).get('points') or [])
    prev_curve_version = int((existing or {}).get('curve_version') or 1)
    prev_coverage_sig = (existing or {}).get('coverage_sig')
    new_coverage_sig = str(eval_res.get('coverage_sig') or '')
    coverage_changed = bool(existing_points) and (prev_coverage_sig != new_coverage_sig)
    need_full_rebuild = (not existing_points) or reset_opening_baseline or coverage_changed
    if existing is None:
        curve_version = 1
    elif coverage_changed or reset_opening_baseline:
        curve_version = prev_curve_version + 1
    else:
        curve_version = prev_curve_version

    markers: list[dict[str, Any]] = [] if reset_opening_baseline else list((existing or {}).get('markers') or [])

    def _merge_point_marker_and_gap(prev_pt: dict[str, Any], next_pt: dict[str, Any], new_events: list[dict[str, Any]]) -> dict[str, Any]:
        if prev_pt.get('gap_before'):
            next_pt['gap_before'] = True
            for gk in ('gap_from_ts', 'gap_duration_sec', 'gap_active_sec'):
                if prev_pt.get(gk) is not None:
                    next_pt[gk] = prev_pt[gk]
        if prev_pt.get('backfilled') and 'backfilled' not in next_pt:
            next_pt['backfilled'] = True
        existing_mk = prev_pt.get('marker')
        combined_events: list[dict[str, Any]] = []
        if isinstance(existing_mk, dict):
            if isinstance(existing_mk.get('events'), list):
                combined_events.extend(existing_mk['events'])
            else:
                combined_events.append(existing_mk)
        combined_events.extend(new_events)
        if combined_events:
            merged_mk = dict(combined_events[0])
            if len(combined_events) > 1:
                merged_mk['events'] = [dict(em) for em in combined_events]
            next_pt['marker'] = merged_mk
        return next_pt

    internal_history_changed = False
    repaired_inserted = 0
    repaired_replaced = 0
    skip_stale_append = False
    if need_full_rebuild:
        points = _reconstruct_intraday_points(
            eval_res, fx_open_doc, fx_cur_doc, day,
            mark_backfilled=(day < today or now_bj.hour > 0 or now_bj.minute >= 5),
        )
        # ALWAYS ensure the final current/reconciliation point reflects headline net_pnl & total_assets
        # WITHOUT fabricating any future timestamp beyond cur_ts / last_pt['ts'].
        cur_ts = (
            int(now_bj.timestamp())
            if day == today
            else int(datetime(day.year, day.month, day.day, 20, 0, 0, tzinfo=BJ_TZ).timestamp())
        )
        last_pt = points[-1] if points else None
        final_ts = max(cur_ts, int(last_pt['ts'])) if last_pt is not None else cur_ts
        same_second_rebuild = (last_pt is not None) and (final_ts <= int(last_pt['ts']))
        final_seq = int(last_pt.get('seq') or len(points)) if same_second_rebuild else (len(points) + 1)
        final_cand = _build_current_point_snapshot(eval_res, fx_cur_doc, day, final_ts, final_seq)
        by_cur_diff = (last_pt is None) or (last_pt.get('by_currency') != final_cand.get('by_currency'))
        fx_diff = (last_pt is None) or ((last_pt.get('fx') or {}).get('rates') != (final_cand.get('fx') or {}).get('rates'))
        time_gap = (last_pt is not None) and (day == today) and (cur_ts - int(last_pt['ts']) >= 60)
        if by_cur_diff or fx_diff or (time_gap and not eval_res.get('all_active_stale_or_failed')):
            event_markers: list[dict[str, Any]] = []
            if last_pt is not None and (by_cur_diff or fx_diff):
                has_official = any(fd['valuation_tier'] == 'official_nav' for fd in eval_res['fund_details'])
                if has_official and newly_settled:
                    parts = []
                    for ns in newly_settled:
                        d_val = _d(ns['delta_pnl'])
                        sign = '+' if d_val > 0 else ''
                        parts.append(f'{ns["symbol"]} 净值 {ns["nav"]}（校正 {sign}{ns["delta_pnl"]}）')
                    reconcile_marker = {
                        'kind': 'nav_settlement',
                        'label': '净值校正',
                        'detail': '；'.join(parts),
                        'ts': final_ts,
                        't': datetime.fromtimestamp(final_ts, timezone.utc).astimezone(BJ_TZ).strftime('%H:%M'),
                        'funds': [ns['fund_code'] for ns in newly_settled],
                    }
                    event_markers.append(reconcile_marker)
                    markers.append(reconcile_marker)
                if fx_diff:
                    fx_marker = {
                        'kind': 'fx_reconcile',
                        'label': '汇率校正',
                        'detail': f'按最新可得汇率（{(fx_cur_doc or {}).get("fx_as_of_date") or day_str}）校准末值',
                        'ts': final_ts,
                        't': datetime.fromtimestamp(final_ts, timezone.utc).astimezone(BJ_TZ).strftime('%H:%M'),
                    }
                    event_markers.append(fx_marker)
                    markers.append(fx_marker)
            if same_second_rebuild and last_pt is not None:
                points[-1] = _merge_point_marker_and_gap(last_pt, final_cand, event_markers)
            else:
                if event_markers:
                    primary_mk = dict(event_markers[0])
                    if len(event_markers) > 1:
                        primary_mk['events'] = [dict(em) for em in event_markers]
                    final_cand['marker'] = primary_mk
                points.append(final_cand)
    else:
        points = list(existing_points)
        prev_db_seq = max(
            max(int(p.get('seq') or 0) for p in points),
            int((existing or {}).get('latest_seq') or 0),
        )
        last_seq = max(prev_db_seq, live_eng.get_memory_seq(owner, day_str, curve_version))
        last_ts = int(points[-1]['ts'])
        cur_ts = int(now_bj.timestamp()) if day == today else int(datetime(day.year, day.month, day.day, 23, 59, tzinfo=BJ_TZ).timestamp())
        check_markets = set(eval_res.get('active_markets') or []) | set((existing or {}).get('active_markets') or [])

        # P3-B: Detect ALL 3 active gap classes (day-start, internal, tail) and backfill with genuine bars only!
        detected_gaps = _detect_curve_gaps(points, day, check_markets, now_ts=cur_ts)
        if detected_gaps['has_any'] or (cur_ts - last_ts > 330):
            rebuilt = _reconstruct_intraday_points(eval_res, fx_open_doc, fx_cur_doc, day, mark_backfilled=True)
            merged_pts, internal_history_changed, repaired_inserted, repaired_replaced = _merge_reconstructed_into_existing_points(
                points,
                rebuilt,
                cur_ts=cur_ts,
                target_day=day,
                active_markets=check_markets,
            )
            if repaired_inserted > 0 or repaired_replaced > 0:
                points = merged_pts
                if internal_history_changed:
                    # P3-C: Bump curve_version ONCE and re-number seq monotonically above old max seq
                    old_mem_seq = live_eng.get_memory_seq(owner, day_str, curve_version)
                    curve_version = prev_curve_version + 1
                    new_mem_seq = live_eng.get_memory_seq(owner, day_str, curve_version)
                    seq_base = max(prev_db_seq, old_mem_seq, new_mem_seq)
                    for idx_p, pt_obj in enumerate(points, start=1):
                        pt_obj['seq'] = seq_base + idx_p
                    last_seq = seq_base + len(points)
                else:
                    # Tail-only append: preserve existing point seqs and give inserted tail points monotonic seqs
                    for pt_obj in points:
                        if int(pt_obj.get('ts') or 0) > last_ts and pt_obj.get('backfilled'):
                            last_seq += 1
                            pt_obj['seq'] = last_seq
                last_ts = int(points[-1]['ts'])

        # Detect all business events occurring on this tick without fabricating future timestamps
        event_markers = []
        ev_pt_ts = max(cur_ts, last_ts) if points else cur_ts
        if newly_settled:
            parts = []
            for ns in newly_settled:
                d_val = _d(ns['delta_pnl'])
                sign = '+' if d_val > 0 else ''
                parts.append(f'{ns["symbol"]} 净值 {ns["nav"]}（校正 {sign}{ns["delta_pnl"]}）')
            nav_mk = {
                'kind': 'nav_settlement',
                'label': '净值校正',
                'detail': '；'.join(parts),
                'ts': ev_pt_ts,
                't': datetime.fromtimestamp(ev_pt_ts, timezone.utc).astimezone(BJ_TZ).strftime('%H:%M'),
                'funds': [ns['fund_code'] for ns in newly_settled],
            }
            event_markers.append(nav_mk)
            markers.append(nav_mk)

        prev_fx_rates = (points[-1].get('fx') or {}).get('rates') or {}
        cur_fx_rates = (fx_cur_doc or {}).get('rates') or {}
        if points and prev_fx_rates and cur_fx_rates and prev_fx_rates != cur_fx_rates:
            fx_mk = {
                'kind': 'fx_reconcile',
                'label': '汇率校正',
                'detail': f'按最新可得汇率（{(fx_cur_doc or {}).get("fx_as_of_date") or day_str}）校准末值',
                'ts': ev_pt_ts,
                't': datetime.fromtimestamp(ev_pt_ts, timezone.utc).astimezone(BJ_TZ).strftime('%H:%M'),
            }
            event_markers.append(fx_mk)
            markers.append(fx_mk)

        # Detect real intraday trade/flow changes numerically (must ALWAYS persist even when live quotes are stale)
        prev_per_cur_doc = (existing or {}).get('per_currency') or {}
        cur_per_cur_eval = eval_res.get('per_currency') or {}
        all_flow_curs = set(prev_per_cur_doc.keys()) | set(cur_per_cur_eval.keys())
        has_new_trade_flow = any(
            _d((prev_per_cur_doc.get(c) or {}).get('net_flow')) != _d((cur_per_cur_eval.get(c) or {}).get('net_flow'))
            for c in all_flow_curs
        )

        # P3-A: FORBID stale/expired cache quotes from fabricating fake intraday points!
        latest_q_dt = vc.parse_iso_bj(eval_res.get('latest_quote_at'))
        latest_q_ts = int(latest_q_dt.timestamp()) if latest_q_dt is not None else None
        quote_not_advanced = (
            latest_q_ts is not None
            and latest_q_ts <= last_ts
            and (cur_ts - latest_q_ts) > STALE_QUOTE_THRESHOLD_SEC
        )
        all_stale_or_failed = bool(eval_res.get('all_active_stale_or_failed')) or (
            bool(eval_res.get('fallback_syms')) and quote_not_advanced
        )
        if day == today and all_stale_or_failed and not event_markers and not has_new_trade_flow:
            skip_stale_append = True
            stale_note = '当前活跃资产行情不可用或仅返回旧缓存，已保留最近可信采样点，未生成虚假行情点。'
            if stale_note not in eval_res['stale_warnings']:
                eval_res['stale_warnings'].append(stale_note)

        if not skip_stale_append:
            cand_preview = _build_current_point_snapshot(eval_res, fx_cur_doc, day, cur_ts, last_seq + 1)
            prev_by_cur = points[-1].get('by_currency') if points else None
            changed = (not points) or (cand_preview['by_currency'] != prev_by_cur) or bool(event_markers)
            prev_protected = bool(points and (points[-1].get('marker') is not None or points[-1].get('gap_before')))
            same_second = bool(points and cur_ts <= last_ts)

            if same_second and points and (changed or event_markers):
                merged_pt = _build_current_point_snapshot(eval_res, fx_cur_doc, day, last_ts, last_seq + 1)
                points[-1] = _merge_point_marker_and_gap(points[-1], merged_pt, event_markers)
            elif event_markers:
                primary_mk = dict(event_markers[0])
                if len(event_markers) > 1:
                    primary_mk['events'] = [dict(em) for em in event_markers]
                points.append(_build_current_point_snapshot(eval_res, fx_cur_doc, day, cur_ts, last_seq + 1, marker=primary_mk))
            elif (cur_ts - last_ts >= 55) or changed:
                if points and not prev_protected and (cur_ts - last_ts < 5):
                    # Ordinary rapid sample across close seconds: coalesce cleanly
                    points[-1] = _build_current_point_snapshot(eval_res, fx_cur_doc, day, cur_ts, last_seq + 1)
                else:
                    points.append(_build_current_point_snapshot(eval_res, fx_cur_doc, day, cur_ts, last_seq + 1))

    # Guarantee latest_seq stays strictly monotonic above prior memory watermark even on no-change DB commit
    min_seq = live_eng.get_memory_seq(owner, day_str, curve_version)
    if points and min_seq > 0 and int(points[-1].get('seq') or 0) <= min_seq:
        points[-1]['seq'] = min_seq + 1

    active_markets = set(eval_res.get('active_markets') or [])
    if not need_full_rebuild and existing:
        active_markets |= set(existing.get('active_markets') or [])
    gap_segments = _annotate_curve_gaps(points, day, active_markets)

    # Soft-cap stored points to 2000 per day while strictly preserving opening baseline, ALL markers/gaps, and latest point
    if len(points) > 2000:
        excess = len(points) - 2000
        drop_indices: set[int] = set()
        for idx in range(1, len(points) - 1):
            if excess <= 0:
                break
            pt = points[idx]
            if pt.get('marker') is None and not pt.get('gap_before'):
                drop_indices.add(idx)
                excess -= 1
        if drop_indices:
            points = [p for idx, p in enumerate(points) if idx not in drop_indices]

    backfilled_count = sum(1 for p in points if p.get('backfilled'))

    all_funds_settled = (
        len(eval_res['fund_details']) > 0
        and all(fd['valuation_tier'] == 'official_nav' for fd in eval_res['fund_details'])
    )
    settled_snapshot = (existing or {}).get('settled_snapshot')
    if all_funds_settled or newly_settled:
        settled_snapshot = {
            'captured_at': now_bj.isoformat(),
            'per_currency': _serialize_per_currency_summary(eval_res),
            'fund_details': eval_res['fund_details'],
            'fx_open': fx_open_doc,
            'fx_close': fx_cur_doc,
        }

    stored_doc: dict[str, Any] = {
        'schema': LIVE_SCHEMA_VERSION,
        'date': day_str,
        'timezone': 'Asia/Shanghai',
        'latest_seq': max(
            int(points[-1]['seq']) if points else 0,
            live_eng.get_memory_seq(owner, day_str, curve_version),
        ),
        'curve_version': curve_version,
        'coverage_sig': new_coverage_sig,
        'valued_count': len(eval_res.get('valued_asset_keys') or []),
        'active_markets': sorted(active_markets),
        'calendar_degraded': bool(eval_res.get('calendar_degraded')),
        'settlement_allowed': not bool(eval_res.get('calendar_degraded')),
        'fx_open': fx_open_doc,
        'fx_close': fx_cur_doc,
        'per_currency': _serialize_per_currency_summary(eval_res),
        'fund_details': eval_res['fund_details'],
        'unvalued_items': eval_res['unvalued_items'],
        'pending_verification': eval_res.get('pending_verification') or [],
        'stale_warnings': eval_res['stale_warnings'],
        'flow_fx_estimated': flow_fx_estimated,
        'latest_quote_at': eval_res['latest_quote_at'],
        'settled_funds': prev_settled,
        'last_fund_estimates': prev_fund_est,
        'estimate_snapshot': estimate_snapshot,
        'settled_snapshot': settled_snapshot,
        'markers': markers,
        'points': points,
        'gap_segments': gap_segments,
        'backfilled_count': backfilled_count,
        'sampled_at': eval_res.get('evaluated_at'),
        'persisted_at': now().isoformat(),
        'quote_source': eval_res.get('quote_source'),
        'all_active_stale': bool(eval_res.get('all_active_stale_or_failed')),
        'repaired_inserted': repaired_inserted,
        'repaired_replaced': repaired_replaced,
        'updated_at': now().isoformat(),
    }
    # Reject stale/expired commit if a newer baseline was committed concurrently during network I/O
    db_latest_row = session.execute(
        select(Setting.value).where(Setting.key == skey).with_for_update()
    ).scalar_one_or_none()
    if isinstance(db_latest_row, dict) and db_latest_row.get('schema') == LIVE_SCHEMA_VERSION and not reset_opening_baseline:
        db_cver = int(db_latest_row.get('curve_version') or 1)
        db_seq = int(db_latest_row.get('latest_seq') or 0)
        if (start_cver == 0) or (db_cver > start_cver) or (db_cver == start_cver and db_seq > start_seq):
            return inflate_live_doc(db_latest_row) or dict(db_latest_row)

    # Atomic savepoint wrapping main doc + per-asset doc + staged post-commit publish:
    # Even if an outer caller catches exceptions inside an open transaction, partial state rolls back cleanly!
    sub_skey = subp.sub_assets_setting_key(owner, day_str)
    self_keys: set[str] = session.info.setdefault('_p1_self_live_keys', set())
    self_keys.update((skey, sub_skey))
    try:
        with session.begin_nested():
            _upsert_setting(session, skey, compact_live_doc(stored_doc))
            sub_changed_info: dict[str, Any] = {}
            sub_doc_saved = subp.persist_per_asset_live_day(
                session,
                owner,
                day,
                eval_res,
                stored_doc,
                need_full_rebuild=need_full_rebuild,
                mark_backfilled=(day < today or now_bj.hour > 0 or now_bj.minute >= 5),
                newly_settled_codes={str(ns.get('fund_code') or '') for ns in newly_settled if ns.get('fund_code')},
                sub_changed_out=sub_changed_info,
            )
            if not internal_history_changed and sub_changed_info.get('internal_changed'):
                # Independent sub-asset healed an internal gap on its own -> bump curve_version atomically
                new_cv = int(stored_doc.get('curve_version') or 1) + 1
                old_seq = max(
                    int(stored_doc.get('latest_seq') or 0),
                    live_eng.get_memory_seq(owner, day_str, int(stored_doc.get('curve_version') or 1)),
                    live_eng.get_memory_seq(owner, day_str, new_cv),
                )
                bumped_pts = list(stored_doc.get('points') or [])
                for idx_p, pt_obj in enumerate(bumped_pts, start=1):
                    pt_obj['seq'] = old_seq + idx_p
                stored_doc['curve_version'] = new_cv
                stored_doc['points'] = bumped_pts
                stored_doc['latest_seq'] = old_seq + len(bumped_pts) if bumped_pts else (old_seq + 1)
                sub_doc_saved['curve_version'] = new_cv
                sub_doc_saved['latest_seq'] = stored_doc['latest_seq']
                _upsert_setting(session, skey, compact_live_doc(stored_doc))
                _upsert_setting(session, sub_skey, sub_doc_saved)

            # Stage 2 Step 1: atomic incremental dual-write of live curve, per-asset curve & FX snapshots
            from . import v3_relational as _v3r
            _v3r.sync_live_day_v3(
                session,
                owner,
                day_str,
                stored_doc,
                sub_doc_saved,
                full_sync=bool(
                    need_full_rebuild
                    or internal_history_changed
                    or reset_opening_baseline
                    or sub_changed_info.get('internal_changed')
                ),
            )

            # Publish in-memory baseline (main + per-asset + holdings + review), quote subscriptions,
            # and SSE STRICTLY after outermost commit succeeds!
            if day == today:
                doc_snap = copy.deepcopy(stored_doc)
                sub_doc_snap = copy.deepcopy(sub_doc_saved)
                assets_snap = copy.deepcopy(eval_res.get('live_recompute_assets') or [])
                cur_holdings_snap = copy.deepcopy(eval_res.get('raw_current_holding_assets') or [])
                review_snap = fer.load_review_store(session, owner)
                okx_snap = set(eval_res.get('watched_okx') or [])
                yf_snap = set(eval_res.get('watched_yahoo') or [])
                ymkt_snap = dict(eval_res.get('yahoo_markets') or {})
                should_sse = bool(publish_sse)

                def _post_commit_publish():
                    seq_out: dict[str, int] = {}
                    accepted = live_eng.register_owner_baseline(
                        owner,
                        day_str,
                        doc_snap,
                        live_assets=assets_snap,
                        okx_insts=okx_snap,
                        yahoo_syms=yf_snap,
                        yahoo_markets=ymkt_snap,
                        assets_doc=sub_doc_snap,
                        current_holding_assets=cur_holdings_snap,
                        review_store=review_snap,
                        sample_started_at_utc=sample_started_at_utc,
                        reset_opening_baseline=reset_opening_baseline,
                        expected_holding_ver=start_holding_ver,
                        expected_docs_ver=start_docs_ver,
                        published_seq_out=seq_out,
                    )
                    if accepted and should_sse:
                        _notify_subscribers(owner, {
                            'type': 'update',
                            'date': day_str,
                            'seq': int(seq_out.get('seq') or doc_snap.get('latest_seq') or 0),
                            'curve_version': int(doc_snap.get('curve_version') or 1),
                        })
                    # B1: non-blocking post-commit incremental read-only parity check (disabled under pytest)
                    try:
                        from .v3_parity_tracker import schedule_incremental_parity_check
                        schedule_incremental_parity_check(owner, day_str)
                    except Exception:
                        pass

                _stage_post_commit_live_callback(session, f'live_publish:{owner}:{day_str}', _post_commit_publish)
    finally:
        self_keys.discard(skey)
        self_keys.discard(sub_skey)

    # Non-blocking accumulation of feeder estimation review samples (savepoint-isolated optional side effect)
    try:
        with session.begin_nested():
            fer.accumulate_feeder_review_samples(
                session,
                owner,
                target_day=day,
                fund_details=eval_res['fund_details'],
                close_estimate_metas=eval_res.get('close_estimate_metas') or [],
                fund_cache=eval_res.get('fund_cache') or {},
                yahoo_cache=eval_res.get('yahoo_cache') or {},
            )
    except Exception:
        pass
    if review_backfill_out is not None and allow_network:
        review_backfill_out['target_day'] = day
        review_backfill_out['fund_details'] = eval_res['fund_details']
        review_backfill_out['fund_cache'] = eval_res.get('fund_cache') or {}
        review_backfill_out['yahoo_cache'] = eval_res.get('yahoo_cache') or {}

    # Sync shared PnL calendar when official NAV newly settles — savepoint-isolated if optional secondary write fails
    if newly_settled and sync_calendar_on_settle:
        try:
            with session.begin_nested():
                cal.compute_and_store_day(
                    session,
                    owner=owner,
                    target_day=day,
                    holding_view=holding_view,
                    manual_history=manual_history,
                    yahoo_cache=eval_res.get('yahoo_cache') or {},
                    fund_cache=eval_res.get('fund_cache') or {},
                    okx_cache=eval_res.get('okx_cache') or {},
                    force=True,
                )
        except Exception:
            pass
        # Cross-day late NAV: if yesterday settled late, refresh today's opening baseline so yesterday's
        # late NAV adjustment is NEVER booked into today's PnL!
        if day < today:
            next_day = day + timedelta(days=1)
            if session.get(Setting, live_setting_key(owner, next_day.isoformat())) is not None:
                try:
                    with session.begin_nested():
                        sample_and_persist_live_day(
                            session,
                            owner=owner,
                            target_day=next_day,
                            force_live=False,
                            allow_network=allow_network,
                            sync_calendar_on_settle=True,
                            reset_opening_baseline=True,
                            publish_sse=publish_sse,
                        )
                except Exception:
                    pass

    return stored_doc


def _record_quote_health_and_schedule_retry(owner: str, *, all_stale_or_failed: bool, allow_network: bool) -> None:
    """P3-A: Fast wake-recovery retry sequence (3s -> 5s -> 10s -> normal) + outage recovery gap scan."""
    if not allow_network:
        return
    recover_scan = False
    delay_to_schedule: int | None = None
    with _WAKE_LOCK:
        was_outage = _LAST_QUOTE_OUTAGE.get(owner, False)
        _LAST_QUOTE_OUTAGE[owner] = bool(all_stale_or_failed)
        if all_stale_or_failed:
            step = _WAKE_RETRY_STEP.get(owner, 0)
            if step < len(WAKE_RETRY_DELAYS_SEC) and owner not in _WAKE_RETRY_ACTIVE:
                delay_to_schedule = WAKE_RETRY_DELAYS_SEC[step]
                _WAKE_RETRY_STEP[owner] = step + 1
                _WAKE_RETRY_ACTIVE.add(owner)
        else:
            _WAKE_RETRY_STEP.pop(owner, None)
            if was_outage:
                recover_scan = True

    if delay_to_schedule is not None:
        def _retry_worker(wait_s: int = delay_to_schedule) -> None:
            import time as _t
            try:
                _t.sleep(wait_s)
                trigger_background_sample(owner, force_live=True)
            finally:
                with _WAKE_LOCK:
                    _WAKE_RETRY_ACTIVE.discard(owner)

        Thread(target=_retry_worker, daemon=True, name=f'live-wake-retry-{owner[:8]}').start()

    if recover_scan:
        trigger_background_integrity_check(owner, days=HISTORY_INTEGRITY_DAYS, force=False)


def repair_live_day_gaps(
    session,
    owner: str,
    target_day: date,
    *,
    force: bool = False,
    allow_network: bool = True,
) -> dict[str, Any]:
    """P3-B/C/D: Inspect and repair day-start, internal, and tail gaps for a single Beijing date.

    Never mutates real trades, holdings, or cash balances. Leaves existing data untouched if
    no active gaps exist (unless `force=True`) or if upstream returns no historical bars.
    """
    today = cal.bj_today()
    if target_day > today:
        raise HTTPException(422, '不能修复未来日期的历史行情数据。')
    day_str = target_day.isoformat()
    skey = live_setting_key(owner, day_str)
    existing_row = session.get(Setting, skey)
    existing = (
        inflate_live_doc(existing_row.value)
        if existing_row and isinstance(existing_row.value, dict) and existing_row.value.get('schema') == LIVE_SCHEMA_VERSION
        else None
    )
    if existing is None and not force:
        return {'date': day_str, 'status': 'skipped_no_doc', 'repaired': False, 'message': '当日无历史曲线记录，跳过自动修复。'}
    if existing is not None and not force:
        pts = list(existing.get('points') or [])
        mkts = set(existing.get('active_markets') or [])
        now_ts = int(cal.bj_now().timestamp()) if target_day == today else int(datetime(target_day.year, target_day.month, target_day.day, 23, 59, 59, tzinfo=BJ_TZ).timestamp())
        ginfo = _detect_curve_gaps(pts, target_day, mkts, now_ts=now_ts if target_day == today else None)
        has_stale_pts = any(p.get('is_fallback') is True or p.get('is_stale') is True for p in pts)
        if not ginfo['has_any'] and not has_stale_pts:
            return {
                'date': day_str,
                'status': 'healthy',
                'repaired': False,
                'curve_version': int(existing.get('curve_version') or 1),
                'gap_count': 0,
                'message': '当日活跃交易时段无缺失断点。',
            }

    prev_cver = int(existing.get('curve_version') or 0) if existing else 0
    prev_gaps = len((existing or {}).get('gap_segments') or [])
    doc = sample_and_persist_live_day(
        session,
        owner,
        target_day=target_day,
        force_live=bool(allow_network),
        allow_network=allow_network,
        publish_sse=True,
    )
    new_cver = int(doc.get('curve_version') or 1)
    new_gaps = len(doc.get('gap_segments') or [])
    inserted = int(doc.get('repaired_inserted') or 0)
    replaced = int(doc.get('repaired_replaced') or 0)
    repaired = bool(inserted > 0 or replaced > 0 or new_cver > prev_cver or new_gaps < prev_gaps)
    if repaired:
        msg = f'已完成 {day_str} 行情修复（补入 {inserted} 点，替换 {replaced} 点，剩余断点 {new_gaps} 个）。'
        status = 'repaired'
    elif new_gaps > 0:
        msg = f'{day_str} 上游暂无更多可用历史行情，保留 {new_gaps} 个断点并诚实标注缺口。'
        status = 'upstream_unavailable'
    else:
        msg = f'{day_str} 无需变更（已保持一致）。'
        status = 'unchanged'
    return {
        'date': day_str,
        'status': status,
        'repaired': repaired,
        'curve_version': new_cver,
        'inserted_count': inserted,
        'replaced_count': replaced,
        'gap_count': new_gaps,
        'message': msg,
    }


def run_history_integrity_check(
    owner: str,
    *,
    days: int = HISTORY_INTEGRITY_DAYS,
    force: bool = False,
    allow_network: bool = True,
) -> list[dict[str, Any]]:
    """P3-D: Batch-scan the last N Beijing days (today & yesterday first) for active-session gaps."""
    token = request_owner.set(owner)
    results: list[dict[str, Any]] = []
    try:
        today = cal.bj_today()
        span = max(1, min(30, int(days)))
        for offset in range(span):
            tday = today - timedelta(days=offset)
            try:
                with Session.begin() as s:
                    res = repair_live_day_gaps(s, owner, tday, force=force, allow_network=allow_network)
                    results.append(res)
            except Exception as exc:
                results.append({'date': tday.isoformat(), 'status': 'error', 'repaired': False, 'message': str(exc)})
        return results
    finally:
        request_owner.reset(token)


def trigger_background_integrity_check(
    owner: str,
    *,
    days: int = HISTORY_INTEGRITY_DAYS,
    force: bool = False,
) -> bool:
    """Run deduplicated P3-D history integrity scan in background (at most once per BJ day unless forced)."""
    today = cal.bj_today()
    with _INTEGRITY_LOCK:
        if owner in _INTEGRITY_INFLIGHT:
            return False
        if not force and _LAST_INTEGRITY_DAY.get(owner) == today:
            return False
        _INTEGRITY_INFLIGHT.add(owner)
        _LAST_INTEGRITY_DAY[owner] = today

    def _worker() -> None:
        try:
            run_history_integrity_check(owner, days=days, force=False, allow_network=True)
        except Exception:
            pass
        finally:
            with _INTEGRITY_LOCK:
                _INTEGRITY_INFLIGHT.discard(owner)

    Thread(target=_worker, daemon=True, name=f'live-integrity-{owner[:8]}').start()
    return True


def run_live_sampler_tick(owner: str, *, allow_network: bool = True, force_live: bool = False) -> dict[str, Any]:
    """Single background tick: sets request_owner, samples today + yesterday late NAV, commits DB (triggers post-commit publish/SSE)."""
    token = request_owner.set(owner)
    try:
        today = cal.bj_today()
        yesterday = today - timedelta(days=1)
        caught_up_yesterday = False
        backfill_ctx: dict[str, Any] = {}
        with Session.begin() as s:
            if cal.has_pending_fund_cn_nav(s, owner, target_day=yesterday):
                try:
                    with s.begin_nested():
                        sample_and_persist_live_day(
                            s, owner, target_day=yesterday, force_live=True, allow_network=allow_network,
                        )
                        caught_up_yesterday = True
                except Exception:
                    pass
            doc = sample_and_persist_live_day(
                s, owner, target_day=today, force_live=force_live, allow_network=allow_network,
                review_backfill_out=backfill_ctx if allow_network else None,
                publish_sse=True,
            )
        _record_quote_health_and_schedule_retry(
            owner,
            all_stale_or_failed=bool(doc.get('all_active_stale')),
            allow_network=allow_network,
        )
        # Kick off non-blocking, 12h-throttled daily close backfill strictly AFTER commit (never blocks sampler)
        if allow_network and backfill_ctx.get('fund_details'):
            fer.trigger_background_daily_backfill(
                owner,
                backfill_ctx['target_day'],
                backfill_ctx['fund_details'],
                backfill_ctx['fund_cache'],
                backfill_ctx['yahoo_cache'],
            )
        # P3-D: Once per BJ day, scan last 7 days for gaps in background after commit
        if allow_network:
            trigger_background_integrity_check(owner, days=HISTORY_INTEGRITY_DAYS, force=False)
        return {
            'date': doc['date'],
            'seq': doc['latest_seq'],
            'curve_version': int(doc.get('curve_version') or 1),
            'caught_up_yesterday': caught_up_yesterday,
            'updated_at': doc['updated_at'],
        }
    finally:
        request_owner.reset(token)


def trigger_background_sample(owner: str, *, force_live: bool = False) -> bool:
    """Kick off a deduplicated background sample thread for `owner` without blocking GET/SSE."""
    with _INFLIGHT_LOCK:
        if owner in _INFLIGHT_OWNERS:
            return False
        _INFLIGHT_OWNERS.add(owner)

    def _worker():
        try:
            run_live_sampler_tick(owner, allow_network=True, force_live=force_live)
        except Exception:
            pass
        finally:
            with _INFLIGHT_LOCK:
                _INFLIGHT_OWNERS.discard(owner)

    Thread(target=_worker, daemon=True, name=f'live-sample-{owner[:8]}').start()
    return True


def _convert_stored_live_doc(
    doc: dict[str, Any],
    display_currency: str,
    *,
    mode: str = 'auto',
    after_seq: int = 0,
    review_store: dict[str, Any] | None = None,
    owner_fp: str = '',
    available_assets: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Project a canonical stored live day doc into any `display_currency` without changing asset membership."""
    if isinstance(doc.get('fx_dict'), dict):
        doc = inflate_live_doc(doc) or doc
    disp = display_currency.strip().upper() or 'CNY'
    today_str = cal.bj_today().isoformat()
    day_str = str(doc.get('date') or today_str)
    is_today = day_str == today_str

    has_estimate = isinstance(doc.get('estimate_snapshot'), dict)
    has_settled = isinstance(doc.get('settled_snapshot'), dict)
    available_modes: list[str] = []
    if has_settled:
        available_modes.append('settled')
    if has_estimate:
        available_modes.append('estimate')
    if not available_modes:
        available_modes = ['live']

    active_mode = mode
    if mode == 'estimate' and has_estimate:
        snap = doc['estimate_snapshot']
    elif mode == 'settled' and has_settled:
        snap = doc['settled_snapshot']
    else:
        active_mode = 'settled' if (not is_today and has_settled) else ('estimate' if has_estimate and not has_settled else 'live')
        snap = {
            'per_currency': doc.get('per_currency') or {},
            'fund_details': doc.get('fund_details') or [],
            'fx_open': doc.get('fx_open'),
            'fx_close': doc.get('fx_close'),
        }

    per_cur = snap.get('per_currency') or {}
    fx_open_doc = snap.get('fx_open') or doc.get('fx_open') or {}
    fx_close_doc = snap.get('fx_close') or doc.get('fx_close') or fx_open_doc
    rates_open = fx_open_doc.get('rates') or {}
    rates_close = fx_close_doc.get('rates') or rates_open

    missing_fx_currencies: list[str] = []
    opening_total = Decimal(0)
    total_assets = Decimal(0)
    total_assets_no_fund_est = Decimal(0)
    net_flow_total = Decimal(0)
    cn_fund_total = Decimal(0)
    equity_total = Decimal(0)
    crypto_total = Decimal(0)
    tier_totals_disp: dict[str, Decimal] = {
        'market_quote': Decimal(0),
        'feeder_estimate': Decimal(0),
        'carry_nav': Decimal(0),
        'official_nav': Decimal(0),
        'cash': Decimal(0),
        'in_transit': Decimal(0),
    }
    in_transit_sub_disp = Decimal(0)
    in_transit_rec_disp = Decimal(0)
    in_transit_items_out: list[dict[str, Any]] = []

    # Build strictly future-free curve FX timeline from persisted points (supports both inline `fx` and `fx_dict`/`fx_ref`)
    raw_fx_dict = doc.get('fx_dict') if isinstance(doc.get('fx_dict'), dict) else {}
    curve_fx_steps: list[tuple[int, dict[str, Any]]] = []
    for _pt in doc.get('points') or []:
        _p_ts = int(_pt.get('ts') or 0)
        _fx_obj = _pt.get('fx')
        if not isinstance(_fx_obj, dict):
            _ref = _pt.get('fx_ref')
            _fx_obj = raw_fx_dict.get(_ref) if isinstance(_ref, str) else None
        if isinstance(_fx_obj, dict) and isinstance(_fx_obj.get('rates'), dict) and _fx_obj['rates']:
            curve_fx_steps.append((_p_ts, _fx_obj['rates']))
    curve_fx_steps.sort(key=lambda pair: pair[0])

    def _lookup_flow_fx_rates(flow_ts: int) -> dict[str, Any]:
        chosen: dict[str, Any] | None = None
        for st_ts, st_rates in curve_fx_steps:
            if st_ts <= flow_ts:
                chosen = st_rates
            else:
                break
        return chosen if chosen is not None else rates_open

    # Pre-compute each external flow's FIXED display-currency amount using its occurrence-time available FX!
    all_fixed_flows: list[tuple[int, Decimal]] = []
    any_flow_fx_estimated = bool(doc.get('flow_fx_estimated'))
    for cur, cdata in sorted(per_cur.items()):
        r0 = Decimal(1) if cur == disp else fx_mod.cross_rate(cur, disp, rates_open)
        r1 = Decimal(1) if cur == disp else fx_mod.cross_rate(cur, disp, rates_close)
        if r0 is None or r1 is None:
            missing_fx_currencies.append(cur)
            continue
        cur_flows = cdata.get('flows') or []
        cur_flow_disp = Decimal(0)
        if cur_flows:
            for fl in cur_flows:
                f_amt = _d(fl.get('amount'))
                f_ts = fl.get('ts')
                if f_ts is None:
                    dt_f = vc.parse_iso_bj(fl.get('occurred_at'))
                    f_ts = int(dt_f.timestamp()) if dt_f is not None else None
                if isinstance(fl.get('fx_rates'), dict) and fl['fx_rates']:
                    # Explicit occurrence-time FX always takes priority
                    f_rates = fl['fx_rates']
                elif f_ts is not None:
                    # Legacy flow with timestamp but no `fx_rates`: strictly future-free curve FX lookup!
                    f_rates = _lookup_flow_fx_rates(int(f_ts))
                else:
                    f_rates = rates_open
                r_flow = Decimal(1) if cur == disp else fx_mod.cross_rate(cur, disp, f_rates)
                if r_flow is None:
                    r_flow = r0
                f_disp = f_amt * r_flow
                cur_flow_disp += f_disp
                all_fixed_flows.append((int(f_ts) if f_ts is not None else 0, f_disp))
                if fl.get('fx_estimated'):
                    any_flow_fx_estimated = True
        else:
            cur_flow_disp = _d(cdata.get('net_flow')) * r0
        with localcontext() as ctx:
            ctx.prec = 48
            c_flow_orig = _d(cdata.get('net_flow'))
            c_cmp = vc.compute_cross_currency_pnl_components(
                open_val_orig=_d(cdata.get('opening_total')),
                close_val_orig=_d(cdata.get('closing_total')),
                flow_orig=c_flow_orig,
                rate_open=r0,
                rate_close=r1,
                rate_flow=(cur_flow_disp / c_flow_orig) if c_flow_orig != 0 else r1,
            )
            opening_total += c_cmp['open_disp']
            total_assets += c_cmp['close_disp']
            total_assets_no_fund_est += _d(cdata.get('closing_total_no_fund_est')) * r1
            net_flow_total += cur_flow_disp
            cn_fund_total += _d(cdata.get('cn_fund_pnl')) * r1
            equity_total += _d(cdata.get('equity_pnl')) * r1
            crypto_total += _d(cdata.get('crypto_pnl')) * r1
            tvs = cdata.get('tier_values') or {}
            for tk in tier_totals_disp:
                tier_totals_disp[tk] += _d(tvs.get(tk)) * r1
            in_transit_sub_disp += _d(cdata.get('in_transit_subscription')) * r1
            in_transit_rec_disp += _d(cdata.get('in_transit_receivable')) * r1
            for it_item in cdata.get('in_transit_items') or []:
                if isinstance(it_item, dict):
                    in_transit_items_out.append({
                        **it_item,
                        'display_currency': disp,
                        'converted_amount': _fmt(_d(it_item.get('amount')) * r1, 6),
                    })

    net_pnl = total_assets - opening_total - net_flow_total
    net_pnl_no_fund_est = total_assets_no_fund_est - opening_total - net_flow_total
    fx_total = net_pnl - (cn_fund_total + equity_total + crypto_total)

    # Coverage proportions strictly by valued market value (Section 1)
    valued_sum = sum(tier_totals_disp.values(), Decimal(0))
    def _pct(val: Decimal) -> str:
        if valued_sum <= 0:
            return '0'
        with localcontext() as ctx:
            ctx.prec = 24
            return decimal_text(((val / valued_sum) * Decimal('100')).quantize(Decimal('0.1')))

    market_quote_val = tier_totals_disp['market_quote'] + tier_totals_disp['official_nav']
    coverage = {
        'market_quote_pct': _pct(market_quote_val),
        'feeder_estimate_pct': _pct(tier_totals_disp['feeder_estimate']),
        'carry_nav_pct': _pct(tier_totals_disp['carry_nav']),
        'cash_pct': _pct(tier_totals_disp['cash']),
        'in_transit_pct': _pct(tier_totals_disp['in_transit']),
        'unvalued_count': len(doc.get('unvalued_items') or []),
        'unvalued_items': doc.get('unvalued_items') or [],
    }

    # Convert fund details into display_currency alongside original currency
    fund_details_out: list[dict[str, Any]] = []
    feeder_count = 0
    awaiting_nav_count = 0
    carry_closed_count = 0
    carry_waiting_count = 0
    official_nav_count = 0
    try:
        day_obj = date.fromisoformat(day_str)
        is_weekend_day = day_obj.weekday() >= 5
    except ValueError:
        day_obj = cal.bj_today()
        is_weekend_day = False
    for fd in snap.get('fund_details') or []:
        fcur = str(fd.get('currency') or 'CNY').upper()
        r1 = Decimal(1) if fcur == disp else fx_mod.cross_rate(fcur, disp, rates_close)
        f_pnl_orig = _d_opt(fd.get('pnl'))
        f_val_orig = _d_opt(fd.get('market_value'))
        tier = fd.get('valuation_tier')
        if tier == 'feeder_estimate':
            feeder_count += 1
        elif tier == 'carry_nav':
            awaiting_nav_count += 1
            v_lbl = str(fd.get('valuation_label') or '')
            if is_weekend_day or ('休市' in v_lbl) or ('盘前' in v_lbl):
                carry_closed_count += 1
            else:
                carry_waiting_count += 1
        elif tier == 'official_nav':
            official_nav_count += 1
        settled_info = (doc.get('settled_funds') or {}).get(fd.get('fund_code'))
        fund_details_out.append({
            **fd,
            'display_currency': disp,
            'pnl_display': _fmt(f_pnl_orig * r1, 6) if (f_pnl_orig is not None and r1 is not None) else None,
            'market_value_display': _fmt(f_val_orig * r1, 4) if (f_val_orig is not None and r1 is not None) else None,
            'settlement_delta': settled_info.get('delta_pnl') if settled_info else None,
            'est_pnl_before_settle': settled_info.get('est_pnl_before') if settled_info else None,
        })

    # Determine completeness BEFORE projecting points so partial-coverage points NEVER expose misleading total_assets!
    pending_verification = list(doc.get('pending_verification') or [])
    has_pending_ver = len(pending_verification) > 0
    has_unvalued = coverage['unvalued_count'] > 0
    has_missing = has_unvalued or len(missing_fx_currencies) > 0 or has_pending_ver
    can_show_full = not has_missing

    # Convert intraday points using each point's own available FX snapshot (never back-writing with future FX!)
    # and FIXED occurrence-time flow FX (never retroactively revaluing earlier inflows by later FX!).
    converted_points: list[dict[str, Any]] = []
    any_point_fx_estimated = any_flow_fx_estimated
    for pt in doc.get('points') or []:
        seq_i = int(pt.get('seq') or 0)
        if seq_i <= after_seq:
            continue
        pt_ts = int(pt['ts'])
        pt_fx_obj = pt.get('fx') or {}
        pt_fx = pt_fx_obj.get('rates') or rates_open
        if pt_fx_obj.get('is_estimated'):
            any_point_fx_estimated = True
        pt_by_cur = pt.get('by_currency') or {}
        p_open = Decimal(0)
        p_tot = Decimal(0)
        p_tot_no_est = Decimal(0)
        p_cn = Decimal(0)
        p_eq = Decimal(0)
        p_cr = Decimal(0)
        pt_missing_fx = False
        for c, cval in pt_by_cur.items():
            r0 = Decimal(1) if c == disp else fx_mod.cross_rate(c, disp, rates_open)
            rt = Decimal(1) if c == disp else fx_mod.cross_rate(c, disp, pt_fx)
            if r0 is None or rt is None:
                pt_missing_fx = True
                continue
            p_open += _d(cval.get('opening_total')) * r0
            p_tot += _d(cval.get('total_assets')) * rt
            p_tot_no_est += _d(cval.get('total_assets_no_fund_est')) * rt
            p_cn += _d(cval.get('cn_fund_pnl')) * rt
            p_eq += _d(cval.get('equity_pnl')) * rt
            p_cr += _d(cval.get('crypto_pnl')) * rt
        if pt_missing_fx and not pt_by_cur:
            continue
        # Sum fixed occurrence-time converted flows up to pt_ts
        if all_fixed_flows:
            p_flow = sum((f_disp for f_ts, f_disp in all_fixed_flows if f_ts <= pt_ts), Decimal(0))
        else:
            p_flow = Decimal(0)
            for c, cval in pt_by_cur.items():
                r0 = Decimal(1) if c == disp else fx_mod.cross_rate(c, disp, rates_open)
                if r0 is not None:
                    p_flow += _d(cval.get('net_flow')) * r0
        p_net = p_tot - p_open - p_flow
        p_net_no_est = p_tot_no_est - p_open - p_flow
        p_price_pnl = p_cn + p_eq + p_cr
        p_fx_pnl = p_net - p_price_pnl
        converted_points.append({
            'seq': seq_i,
            'ts': pt_ts,
            't': pt['t'],
            'net_pnl': _fmt(p_net, 6) or '0',
            'total_assets': (_fmt(p_tot, 6) or '0') if can_show_full else None,
            'covered_total_assets': _fmt(p_tot, 6) or '0',
            'net_pnl_no_fund_est': _fmt(p_net_no_est, 6) or '0',
            'total_assets_no_fund_est': (_fmt(p_tot_no_est, 6) or '0') if can_show_full else None,
            'cn_fund': _fmt(p_cn, 6) or '0',
            'equity': _fmt(p_eq, 6) or '0',
            'crypto': _fmt(p_cr, 6) or '0',
            'fx': _fmt(p_fx_pnl, 6) or '0',
            'net_flow': _fmt(p_flow, 6) or '0',
            'backfilled': bool(pt.get('backfilled')),
            'backfill_source': pt.get('backfill_source'),
            'quote_at': pt.get('quote_at'),
            'sampled_at': pt.get('sampled_at'),
            'quote_source': pt.get('quote_source'),
            'is_fallback': pt.get('is_fallback'),
            'is_stale': pt.get('is_stale'),
            'gap_before': bool(pt.get('gap_before')),
            'gap_from_ts': pt.get('gap_from_ts'),
            'gap_duration_sec': pt.get('gap_duration_sec'),
            'gap_active_sec': pt.get('gap_active_sec'),
            'is_partial': not can_show_full,
            'fx_estimated': bool(pt_fx_obj.get('is_estimated')),
            'marker': pt.get('marker'),
            'fx_as_of_date': pt_fx_obj.get('as_of_date'),
        })

    # Determine honest status label (NEVER claim "全组合已确认" or show incomplete totals when any asset timed out/is unvalued!)
    stale_warnings = list(doc.get('stale_warnings') or [])
    cal_degraded = bool(doc.get('calendar_degraded'))
    cal_alerts = market_sessions.get_calendar_coverage_alerts(day_obj)
    if has_missing:
        status = 'partial'
        if has_unvalued:
            bad_syms = '、'.join(sorted({u.get('symbol', '') for u in coverage['unvalued_items'] if u.get('symbol')}))
            status_label = f'部分行情缺失（{bad_syms}），总额暂不可用' if bad_syms else '部分行情缺失，总额暂不可用'
        elif has_pending_ver:
            status_label = f'存在 {len(pending_verification)} 项在途/资金记录待核对，完整净收益暂不可用'
        else:
            status_label = '缺少汇率，总额暂不可用'
    elif cal_degraded:
        status = 'degraded'
        status_label = '日历越界降级运行（禁止正式结算）'
    elif stale_warnings:
        status = 'degraded'
        status_label = '部分报价延迟（已沿用可信值）'
    elif feeder_count > 0:
        status = 'estimated'
        if carry_waiting_count > 0 and carry_closed_count > 0:
            status_label = f'联接估算中（{feeder_count} 只估算，{carry_closed_count} 只休市，{carry_waiting_count} 只待净值）'
        elif carry_waiting_count > 0:
            status_label = f'联接估算中（{feeder_count} 只估算，{carry_waiting_count} 只待净值）'
        elif carry_closed_count > 0:
            status_label = f'联接估算中（{feeder_count} 只估算，{carry_closed_count} 只沿用最近净值）'
        else:
            status_label = f'联接估算中（{feeder_count} 只待官方净值）'
    elif awaiting_nav_count > 0:
        status = 'provisional' if is_today else ('settled' if carry_waiting_count == 0 else 'estimated')
        if carry_waiting_count == 0:
            status_label = f'沿用最近净值（{carry_closed_count} 只休市）'
        elif carry_closed_count == 0:
            status_label = f'沿用最近净值（{carry_waiting_count} 只待净值）'
        else:
            status_label = f'沿用最近净值（{carry_closed_count} 只休市，{carry_waiting_count} 只待净值）'
    elif is_today:
        status = 'provisional'
        status_label = '今日实时暂估'
    else:
        status = 'settled'
        status_label = '当日已结算'

    covered_price_pnl = cn_fund_total + equity_total + crypto_total
    return {
        'date': day_str,
        'is_today': is_today,
        'display_currency': disp,
        'owner_fingerprint': owner_fp,
        'mode': active_mode,
        'available_modes': available_modes,
        'seq': int(doc.get('latest_seq') or 0),
        'curve_version': int(doc.get('curve_version') or 1),
        'coverage_sig': doc.get('coverage_sig'),
        'replace_points': False,
        'status': status,
        'status_label': status_label,
        'is_complete_portfolio': can_show_full,
        'net_pnl': _fmt(net_pnl, 6) if can_show_full else None,
        'net_pnl_no_fund_est': _fmt(net_pnl_no_fund_est, 6) if can_show_full else None,
        'total_assets': _fmt(total_assets, 6) if can_show_full else None,
        'total_assets_no_fund_est': _fmt(total_assets_no_fund_est, 6) if can_show_full else None,
        'opening_total': _fmt(opening_total, 6) if can_show_full else None,
        'net_flow': _fmt(net_flow_total, 6) if not missing_fx_currencies else None,
        'covered_net_pnl': _fmt(net_pnl, 6) if not missing_fx_currencies else None,
        'covered_total_assets': _fmt(total_assets, 6) if not missing_fx_currencies else None,
        'covered_price_pnl': _fmt(covered_price_pnl, 6) if not missing_fx_currencies else None,
        'breakdown': {
            'cn_fund': _fmt(cn_fund_total, 6) or '0',
            'equity': _fmt(equity_total, 6) or '0',
            'crypto': _fmt(crypto_total, 6) or '0',
            'fx': _fmt(fx_total, 6) or '0',
        },
        'fund_summary': {
            'total_count': len(fund_details_out),
            'feeder_estimate_count': feeder_count,
            'awaiting_nav_count': awaiting_nav_count,
            'carry_closed_count': carry_closed_count,
            'carry_waiting_count': carry_waiting_count,
            'official_nav_count': official_nav_count,
            'cn_fund_pnl': _fmt(cn_fund_total, 6) or '0',
        },
        'fund_details': fund_details_out,
        'available_assets': available_assets if available_assets is not None else [],
        'feeder_error_review': fer.build_feeder_error_review(
            review_store if review_store is not None else fer._empty_store(),
            fund_details_out,
            as_of_day=day_obj,
        ),
        'valued_count': int(doc.get('valued_count') or 0),
        'coverage': coverage,
        'in_transit': {
            'subscription_total': _fmt(in_transit_sub_disp, 6) or '0',
            'receivable_total': _fmt(in_transit_rec_disp, 6) or '0',
            'total': _fmt(in_transit_sub_disp + in_transit_rec_disp, 6) or '0',
            'items': in_transit_items_out,
        },
        'pending_verification_count': len(pending_verification),
        'pending_verification': pending_verification,
        'missing_fx_currencies': missing_fx_currencies,
        'markers': doc.get('markers') or [],
        'points': converted_points,
        'data_quality': {
            'latest_quote_at': doc.get('latest_quote_at'),
            'sampled_at': doc.get('updated_at'),
            'fx_open_date': fx_open_doc.get('fx_as_of_date'),
            'fx_close_date': fx_close_doc.get('fx_as_of_date'),
            'fx_is_estimated': bool(fx_open_doc.get('is_estimated') or fx_close_doc.get('is_estimated') or any_point_fx_estimated),
            'flow_fx_estimated': any_flow_fx_estimated,
            'stale_warnings': stale_warnings,
            'backfilled_count': int(
                doc.get('backfilled_count')
                if doc.get('backfilled_count') is not None
                else sum(1 for p in (doc.get('points') or []) if p.get('backfilled'))
            ),
            'gap_segments': list(doc.get('gap_segments') or []),
            'calendar_degraded': cal_degraded,
            'settlement_allowed': not cal_degraded,
            'calendar_alerts': cal_alerts,
            **live_eng.get_cadence_metadata(),
        },
        'updated_at': doc.get('updated_at'),
    }


def _empty_or_preparing_payload(
    target_day: date,
    display_currency: str,
    *,
    preparing: bool,
    owner_fp: str = '',
    available_assets: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return {
        'date': target_day.isoformat(),
        'is_today': target_day == cal.bj_today(),
        'display_currency': display_currency.upper(),
        'owner_fingerprint': owner_fp,
        'mode': 'preparing' if preparing else 'empty',
        'available_modes': [],
        'seq': 0,
        'curve_version': 0,
        'coverage_sig': None,
        'replace_points': True,
        'status': 'preparing' if preparing else 'empty',
        'status_label': '后台正在采样组合行情，请稍候…' if preparing else '暂无采样数据',
        'is_complete_portfolio': False,
        'net_pnl': None,
        'net_pnl_no_fund_est': None,
        'total_assets': None,
        'total_assets_no_fund_est': None,
        'opening_total': None,
        'net_flow': None,
        'covered_net_pnl': None,
        'covered_total_assets': None,
        'covered_price_pnl': None,
        'breakdown': {'cn_fund': '0', 'equity': '0', 'crypto': '0', 'fx': '0'},
        'fund_summary': {'total_count': 0, 'feeder_estimate_count': 0, 'awaiting_nav_count': 0, 'carry_closed_count': 0, 'carry_waiting_count': 0, 'official_nav_count': 0, 'cn_fund_pnl': '0'},
        'fund_details': [],
        'available_assets': available_assets if available_assets is not None else [],
        'feeder_error_review': None,
        'valued_count': 0,
        'coverage': {'market_quote_pct': '0', 'feeder_estimate_pct': '0', 'carry_nav_pct': '0', 'cash_pct': '0', 'in_transit_pct': '0', 'unvalued_count': 0, 'unvalued_items': []},
        'in_transit': {'subscription_total': '0', 'receivable_total': '0', 'total': '0', 'items': []},
        'pending_verification_count': 0,
        'pending_verification': [],
        'missing_fx_currencies': [],
        'markers': [],
        'points': [],
        'data_quality': {
            'latest_quote_at': None,
            'sampled_at': None,
            'fx_open_date': None,
            'fx_close_date': None,
            'fx_is_estimated': False,
            'stale_warnings': [],
            'backfilled_count': 0,
            'gap_segments': [],
            'calendar_degraded': any(bool(a.get('degraded')) for a in market_sessions.get_calendar_coverage_alerts(target_day)),
            'settlement_allowed': not any(bool(a.get('degraded')) for a in market_sessions.get_calendar_coverage_alerts(target_day)),
            'calendar_alerts': market_sessions.get_calendar_coverage_alerts(target_day),
            **live_eng.get_cadence_metadata(),
        },
        'updated_at': None,
    }


def _load_current_holding_assets_sync(session) -> list[dict[str, Any]]:
    try:
        portfolio = cal.load_portfolio(session)
        hv = build_holding_view(session, portfolio)
        return list(hv.get('assets') or [])
    except Exception:
        return []


def get_or_sample_live_payload(
    session,
    owner: str,
    target_day: date,
    display_currency: str,
    *,
    mode: str = 'auto',
    after_seq: int = 0,
    allow_initial_sample: bool = False,
) -> dict[str, Any]:
    day_str = target_day.isoformat()
    skey = live_setting_key(owner, day_str)
    row = session.get(Setting, skey)
    doc = inflate_live_doc(row.value) if (row and isinstance(row.value, dict) and row.value.get('schema') == LIVE_SCHEMA_VERSION) else None
    if doc is None and allow_initial_sample:
        doc = sample_and_persist_live_day(session, owner, target_day, force_live=False, allow_network=True)
    owner_fp = owner_fingerprint(owner)
    cur_assets = _load_current_holding_assets_sync(session)
    assets_doc = subp.load_per_asset_live_doc(session, owner, day_str)
    avail = subp.build_available_assets(cur_assets, assets_doc, doc, display_currency)
    if doc is None:
        return _empty_or_preparing_payload(
            target_day, display_currency, preparing=False, owner_fp=owner_fp, available_assets=avail
        )
    review_store = fer.load_review_store(session, owner)
    return _convert_stored_live_doc(
        doc, display_currency, mode=mode, after_seq=after_seq,
        review_store=review_store, owner_fp=owner_fp, available_assets=avail,
    )


def _read_cached_live_payload_sync(
    owner: str,
    target_day: date,
    display_currency: str,
    *,
    mode: str = 'auto',
    after_seq: int = 0,
    trigger_if_missing: bool = False,
) -> dict[str, Any]:
    token = request_owner.set(owner)
    try:
        day_str = target_day.isoformat()
        owner_fp = owner_fingerprint(owner)
        is_today = target_day == cal.bj_today()

        # P1 zero-DB hot path: serve matched main + per-asset + holdings atomically from memory baseline
        if is_today:
            bundle = live_eng.get_memory_live_bundle(owner, day_str)
            if bundle is not None:
                doc = bundle['doc']
                assets_doc = bundle['assets_doc']
                cur_assets = bundle['current_holding_assets']
                review_store = bundle['review_store']
                if bundle['review_dirty']:
                    with Session() as s:
                        review_store = fer.load_review_store(s, owner)
                    live_eng.update_cached_owner_metadata(
                        owner, day_str, review_store=review_store, generation=bundle['generation']
                    )
                avail = subp.build_available_assets(cur_assets, assets_doc, doc, display_currency)
                return _convert_stored_live_doc(
                    doc, display_currency, mode=mode, after_seq=after_seq,
                    review_store=review_store, owner_fp=owner_fp, available_assets=avail,
                )

        # Safe DB fallback (cold start, historical date, invalidated/dirty cache, or missing per-asset doc)
        with Session() as s:
            skey = live_setting_key(owner, day_str)
            row = s.get(Setting, skey)
            doc = row.value if (row and isinstance(row.value, dict) and row.value.get('schema') == LIVE_SCHEMA_VERSION) else None
            review_store = fer.load_review_store(s, owner) if doc is not None else None
            assets_doc = subp.load_per_asset_live_doc(s, owner, day_str)
            cur_assets = _load_current_holding_assets_sync(s)
        if doc is not None and is_today:
            bundle_after = live_eng.get_memory_live_bundle(owner, day_str)
            if (
                bundle_after is not None
                and int(bundle_after['curve_version']) == int(doc.get('curve_version') or 1)
                and int(bundle_after['seq']) >= int(doc.get('latest_seq') or 0)
            ):
                doc = bundle_after['doc']
                assets_doc = bundle_after['assets_doc']
                cur_assets = bundle_after['current_holding_assets']
        avail = subp.build_available_assets(cur_assets, assets_doc, doc, display_currency)
        if doc is None:
            if trigger_if_missing and is_today:
                trigger_background_sample(owner)
                return _empty_or_preparing_payload(
                    target_day, display_currency, preparing=True, owner_fp=owner_fp, available_assets=avail
                )
            return _empty_or_preparing_payload(
                target_day, display_currency, preparing=False, owner_fp=owner_fp, available_assets=avail
            )
        return _convert_stored_live_doc(
            doc, display_currency, mode=mode, after_seq=after_seq,
            review_store=review_store, owner_fp=owner_fp, available_assets=avail,
        )
    finally:
        request_owner.reset(token)


def _expand_asset_keys(asset_keys: list[str]) -> list[str]:
    expanded_keys: list[str] = []
    seen: set[str] = set()
    for raw in asset_keys:
        parts = raw.split(',') if ',' in raw else [raw]
        for part in parts:
            k = part.strip()
            if k and k not in seen:
                seen.add(k)
                expanded_keys.append(k)
    return expanded_keys


def _read_subportfolio_payload_sync(
    owner: str,
    target: date,
    expanded_keys: list[str],
    display_currency: str,
    *,
    mode: str = 'auto',
) -> dict[str, Any]:
    """Read matched main + per-asset + holdings atomically (0 DB reads on warm today hot path; safe DB fallback)."""
    token = request_owner.set(owner)
    try:
        day_str = target.isoformat()
        owner_fp = owner_fingerprint(owner)
        is_today = target == cal.bj_today()

        if is_today:
            bundle = live_eng.get_memory_live_bundle(owner, day_str)
            if bundle is not None:
                return subp.build_subportfolio_payload(
                    bundle['doc'],
                    bundle['assets_doc'],
                    bundle['current_holding_assets'],
                    expanded_keys,
                    display_currency,
                    target_day=target,
                    mode=mode,
                    owner_fp=owner_fp,
                    annotate_gaps_fn=_annotate_curve_gaps,
                )

        with Session() as s:
            skey = live_setting_key(owner, day_str)
            row = s.get(Setting, skey)
            stored_doc = (
                row.value
                if (row and isinstance(row.value, dict) and row.value.get('schema') == LIVE_SCHEMA_VERSION)
                else None
            )
            assets_doc = subp.load_per_asset_live_doc(s, owner, day_str)
            cur_assets = _load_current_holding_assets_sync(s)
        return subp.build_subportfolio_payload(
            stored_doc,
            assets_doc,
            cur_assets,
            expanded_keys,
            display_currency,
            target_day=target,
            mode=mode,
            owner_fp=owner_fp,
            annotate_gaps_fn=_annotate_curve_gaps,
        )
    finally:
        request_owner.reset(token)


@router.get('/api/portfolio/live-pnl/subportfolio')
def api_get_portfolio_live_subportfolio(
    asset_keys: list[str] = Query(default=[]),
    date_str: str | None = Query(default=None, alias='date'),
    display_currency: str = Query(default='CNY'),
    mode: str = Query(default='auto', pattern='^(auto|live|estimate|settled)$'),
):
    """Pure read-only mixed-holding sub-portfolio intraday snapshot & curve (0 network calls, excludes cash)."""
    owner = require_active_owner()
    today = cal.bj_today()
    target = vc.parse_date(date_str) if date_str else today
    if target > today:
        raise HTTPException(422, '未来日期暂无子组合收益数据。')
    expanded_keys = _expand_asset_keys(asset_keys)
    return _read_subportfolio_payload_sync(
        owner, target, expanded_keys, display_currency, mode=mode
    )


@router.get('/api/portfolio/live-pnl/subportfolio/stream')
async def api_stream_portfolio_live_subportfolio(
    request: Request,
    asset_keys: list[str] = Query(default=[]),
    display_currency: str = Query(default='CNY'),
    mode: str = Query(default='auto', pattern='^(auto|live|estimate|settled)$'),
    after_seq: int = Query(default=0, ge=0),
    after_ts: int = Query(default=0, ge=0),
    client_first_ts: int | None = Query(default=None, ge=0),
    client_point_count: int | None = Query(default=None, ge=0),
    client_date: str | None = Query(default=None),
    client_curve_version: int | None = Query(default=None, ge=0),
):
    """Non-blocking incremental SSE stream for selected holdings sub-portfolio (same seq/FX as main portfolio)."""
    owner = require_active_owner()
    disp = display_currency.strip().upper() or 'CNY'
    expanded_keys = _expand_asset_keys(asset_keys)

    def _frozen_snapshot_sig(p: dict[str, Any]) -> tuple[Any, ...]:
        dq = p.get('data_quality') or {}
        bd = p.get('breakdown') or {}
        return (
            p.get('date'),
            p.get('mode'),
            tuple(p.get('available_modes') or ()),
            p.get('status'),
            p.get('net_pnl'),
            p.get('total_market_value'),
            p.get('covered_net_pnl'),
            p.get('covered_market_value'),
            tuple(sorted(bd.items())),
            dq.get('fx_open_date'),
            dq.get('fx_close_date'),
            len(p.get('points') or ()),
            p.get('curve_version'),
            tuple(p.get('selected_keys') or ()),
            p.get('has_invalid_selection'),
        )

    def _prefix_timestamps_compatible(prev_ts: tuple[int, ...], cur_ts: tuple[int, ...]) -> bool:
        if not prev_ts:
            return True
        if len(cur_ts) < len(prev_ts):
            return False
        if cur_ts[:len(prev_ts) - 1] != prev_ts[:-1]:
            return False
        if len(cur_ts) == len(prev_ts) and cur_ts[-1] != prev_ts[-1]:
            return False
        return True

    async def event_gen():
        loop = asyncio.get_running_loop()
        q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=16)
        with _SUB_LOCK:
            _SUBSCRIBERS.setdefault(owner, set()).add((loop, q))

        today = cal.bj_today()
        last_sent_date = today.isoformat()
        eff_after_seq = 0 if (client_date and client_date.strip() != last_sent_date) else after_seq
        eff_after_ts = 0 if (client_date and client_date.strip() != last_sent_date) else after_ts
        last_sent_seq = eff_after_seq
        last_sent_ts = eff_after_ts
        last_sent_len = 0
        last_sent_timestamps: tuple[int, ...] = ()
        last_sent_curve_version = int(client_curve_version or 0)
        last_sent_sel = tuple(expanded_keys)
        last_frozen_sig: tuple[Any, ...] | None = None
        last_push_mono = 0.0
        is_frozen_mode = mode in {'estimate', 'settled'}
        try:
            payload = await asyncio.to_thread(
                _read_subportfolio_payload_sync,
                owner, today, expanded_keys, disp, mode=mode,
            )
            cur_seq = int(payload.get('seq') or 0)
            cur_cver = int(payload.get('curve_version') or 0)
            pts = payload.get('points') or []
            cur_ts_tuple = tuple(int(p['ts']) for p in pts)
            cur_last_ts = cur_ts_tuple[-1] if cur_ts_tuple else 0
            version_mismatch = (cur_cver > 0) and (
                (client_curve_version is not None and client_curve_version != cur_cver)
                or (client_curve_version is None and eff_after_seq > 0 and cur_cver > 1)
            )
            shape_mismatch = (
                (client_first_ts is not None and (not cur_ts_tuple or cur_ts_tuple[0] != client_first_ts))
                or (client_point_count is not None and len(cur_ts_tuple) < client_point_count)
                or (eff_after_ts > 0 and eff_after_ts not in cur_ts_tuple)
            )
            can_incremental = (
                not is_frozen_mode
                and eff_after_seq > 0
                and eff_after_ts > 0
                and eff_after_seq <= cur_seq
                and not version_mismatch
                and not shape_mismatch
                and payload.get('status') not in {'unavailable', 'empty_selection'}
            )
            if can_incremental:
                delta_pts = [p for p in pts if int(p['ts']) >= eff_after_ts]
                for pt in delta_pts:
                    yield f"id: {cur_seq}\nevent: point\ndata: {json.dumps(pt, ensure_ascii=False)}\n\n"
                yield f"id: {cur_seq}\nevent: snapshot\ndata: {json.dumps({**payload, 'points': delta_pts, 'replace_points': False}, ensure_ascii=False)}\n\n"
            else:
                yield f"id: {cur_seq}\nevent: snapshot\ndata: {json.dumps({**payload, 'replace_points': True}, ensure_ascii=False)}\n\n"
            last_sent_seq = cur_seq
            last_sent_ts = cur_last_ts
            last_sent_len = len(pts)
            last_sent_timestamps = cur_ts_tuple
            last_sent_curve_version = cur_cver
            last_sent_date = payload.get('date') or last_sent_date
            last_sent_sel = tuple(payload.get('selected_keys') or ())
            if is_frozen_mode:
                last_frozen_sig = _frozen_snapshot_sig(payload)
            last_push_mono = loop.time()

            while True:
                if await request.is_disconnected():
                    break
                got_event = False
                try:
                    await asyncio.wait_for(q.get(), timeout=15.0)
                    got_event = True
                except asyncio.TimeoutError:
                    pass

                cur_today = cal.bj_today()
                cur_today_str = cur_today.isoformat()
                rolled_over = cur_today_str != last_sent_date
                if not got_event and not rolled_over:
                    yield ': keepalive\n\n'
                    continue

                if rolled_over:
                    last_sent_date = cur_today_str
                    last_sent_seq = 0
                    last_sent_ts = 0
                    last_sent_len = 0
                    last_sent_timestamps = ()
                    last_sent_curve_version = 0
                    last_frozen_sig = None

                if not rolled_over:
                    elapsed = loop.time() - last_push_mono
                    if elapsed < MIN_PUSH_INTERVAL_SEC:
                        await asyncio.sleep(MIN_PUSH_INTERVAL_SEC - elapsed)

                full = await asyncio.to_thread(
                    _read_subportfolio_payload_sync,
                    owner, cur_today, expanded_keys, disp, mode=mode,
                )
                cur_seq = int(full.get('seq') or 0)
                cur_cver = int(full.get('curve_version') or 0)
                pts = full.get('points') or []
                cur_ts_tuple = tuple(int(p['ts']) for p in pts)
                cur_last_ts = cur_ts_tuple[-1] if cur_ts_tuple else 0
                cur_sel = tuple(full.get('selected_keys') or ())

                if is_frozen_mode:
                    sig_now = _frozen_snapshot_sig(full)
                    if rolled_over or sig_now != last_frozen_sig:
                        yield f"id: {cur_seq}\nevent: snapshot\ndata: {json.dumps({**full, 'replace_points': True}, ensure_ascii=False)}\n\n"
                        last_frozen_sig = sig_now
                        last_sent_seq = cur_seq
                        last_sent_ts = cur_last_ts
                        last_sent_len = len(pts)
                        last_sent_timestamps = cur_ts_tuple
                        last_sent_curve_version = cur_cver
                        last_sent_sel = cur_sel
                        last_push_mono = loop.time()
                    continue

                need_replace = (
                    rolled_over
                    or cur_seq < last_sent_seq
                    or cur_cver != last_sent_curve_version
                    or len(pts) < last_sent_len
                    or cur_sel != last_sent_sel
                    or not _prefix_timestamps_compatible(last_sent_timestamps, cur_ts_tuple)
                    or full.get('status') in {'unavailable', 'empty_selection'}
                )
                if need_replace:
                    yield f"id: {cur_seq}\nevent: snapshot\ndata: {json.dumps({**full, 'replace_points': True}, ensure_ascii=False)}\n\n"
                    last_sent_seq = cur_seq
                    last_sent_ts = cur_last_ts
                    last_sent_len = len(pts)
                    last_sent_timestamps = cur_ts_tuple
                    last_sent_curve_version = cur_cver
                    last_sent_sel = cur_sel
                    last_push_mono = loop.time()
                elif cur_seq != last_sent_seq or cur_last_ts != last_sent_ts or len(pts) != last_sent_len:
                    delta_pts = [p for p in pts if int(p['ts']) >= last_sent_ts] if last_sent_ts > 0 else pts
                    for pt in delta_pts:
                        yield f"id: {cur_seq}\nevent: point\ndata: {json.dumps(pt, ensure_ascii=False)}\n\n"
                    yield f"id: {cur_seq}\nevent: snapshot\ndata: {json.dumps({**full, 'points': delta_pts, 'replace_points': False}, ensure_ascii=False)}\n\n"
                    last_sent_seq = cur_seq
                    last_sent_ts = cur_last_ts
                    last_sent_len = len(pts)
                    last_sent_timestamps = cur_ts_tuple
                    last_sent_curve_version = cur_cver
                    last_push_mono = loop.time()
        finally:
            with _SUB_LOCK:
                subs = _SUBSCRIBERS.get(owner)
                if subs:
                    subs.discard((loop, q))
                    if not subs:
                        _SUBSCRIBERS.pop(owner, None)

    return StreamingResponse(
        event_gen(),
        media_type='text/event-stream',
        headers={
            'Cache-Control': 'no-cache',
            'Connection': 'keep-alive',
            'X-Accel-Buffering': 'no',
        },
    )


@router.get('/api/portfolio/live-pnl')
def api_get_portfolio_live_pnl(
    date_str: str | None = Query(default=None, alias='date'),
    display_currency: str = Query(default='CNY'),
    mode: str = Query(default='auto', pattern='^(auto|live|estimate|settled)$'),
    allow_sample: bool = Query(default=True),
):
    """Non-blocking cache read. If today is not yet sampled, triggers background worker and returns status='preparing'."""
    owner = require_active_owner()
    today = cal.bj_today()
    target = vc.parse_date(date_str) if date_str else today
    if target > today:
        raise HTTPException(422, '未来日期暂无组合收益数据。')
    return _read_cached_live_payload_sync(
        owner,
        target,
        display_currency,
        mode=mode,
        trigger_if_missing=(allow_sample and target == today),
    )


@router.get('/api/portfolio/feeder-error-review')
def api_get_feeder_error_review(
    date_str: str | None = Query(default=None, alias='date'),
    window_days: int = Query(default=30, ge=1, le=90),
):
    """Pure read-only 30-day feeder estimation deviation review (0 network calls, never blocks)."""
    owner = require_active_owner()
    today = cal.bj_today()
    target = vc.parse_date(date_str) if date_str else today
    if target > today:
        raise HTTPException(422, '未来日期暂无联接估算复盘数据。')
    token = request_owner.set(owner)
    try:
        with Session() as s:
            review_store = fer.load_review_store(s, owner)
            skey = live_setting_key(owner, target.isoformat())
            row = s.get(Setting, skey)
            doc = row.value if (row and isinstance(row.value, dict) and row.value.get('schema') == LIVE_SCHEMA_VERSION) else None
            fund_details = list(doc.get('fund_details') or []) if doc is not None else []
            if not fund_details:
                # Fallback to current active CN fund holdings (pure DB read, 0 network)
                portfolio = cal.load_portfolio(s)
                hv = build_holding_view(s, portfolio)
                for h in hv.get('holdings') or []:
                    if str(h.get('category') or '') != 'fund':
                        continue
                    market = str(h.get('market') or '').upper()
                    if market not in {'FUND_CN', 'CN', 'SH', 'SZ'}:
                        continue
                    fcode = cal.extract_cn_fund_code(h.get('symbol') or '')
                    if not fcode:
                        continue
                    pcfg = cal.get_cn_fund_proxy_config(s, fcode)
                    fund_details.append({
                        'asset_key': h.get('asset_key'),
                        'fund_code': fcode,
                        'symbol': h.get('symbol') or fcode,
                        'proxy_symbol': pcfg.get('proxy_symbol') if pcfg else None,
                        'proxy_ratio': decimal_text(pcfg['ratio']) if pcfg else None,
                    })
        return fer.build_feeder_error_review(review_store, fund_details, as_of_day=target, window_days=window_days)
    finally:
        request_owner.reset(token)


def _refresh_live_sync(owner: str, target: date, display_currency: str) -> tuple[dict[str, Any], int, str]:
    token = request_owner.set(owner)
    try:
        backfill_ctx: dict[str, Any] = {}
        with Session.begin() as s:
            doc = sample_and_persist_live_day(
                s, owner, target, force_live=True, allow_network=True,
                review_backfill_out=backfill_ctx,
            )
            review_store = fer.load_review_store(s, owner)
            assets_doc = subp.load_per_asset_live_doc(s, owner, target.isoformat())
            cur_assets = _load_current_holding_assets_sync(s)
            avail = subp.build_available_assets(cur_assets, assets_doc, doc, display_currency)
            view = _convert_stored_live_doc(
                doc, display_currency, mode='auto', review_store=review_store,
                owner_fp=owner_fingerprint(owner), available_assets=avail,
            )
            seq = int(doc.get('latest_seq') or 0)
            cver = int(doc.get('curve_version') or 1)
            dstr = str(doc.get('date') or target.isoformat())
        # Non-blocking 12h-throttled daily close backfill strictly AFTER commit (never slows refresh!)
        if backfill_ctx.get('fund_details'):
            fer.trigger_background_daily_backfill(
                owner,
                backfill_ctx['target_day'],
                backfill_ctx['fund_details'],
                backfill_ctx['fund_cache'],
                backfill_ctx['yahoo_cache'],
            )
        return view, seq, dstr
    finally:
        request_owner.reset(token)


@router.post('/api/portfolio/live-pnl/refresh')
async def api_refresh_portfolio_live_pnl(
    date_str: str | None = Query(default=None, alias='date'),
    display_currency: str = Query(default='CNY'),
):
    """Bounded parallel refresh offloaded to worker thread (never blocks asyncio event loop)."""
    owner = require_active_owner()
    today = cal.bj_today()
    target = vc.parse_date(date_str) if date_str else today
    if target > today:
        raise HTTPException(422, '不能刷新未来日期的实时组合数据。')
    view, _, _ = await asyncio.to_thread(_refresh_live_sync, owner, target, display_currency)
    return view


def _repair_live_date_sync(owner: str, target: date, force: bool, display_currency: str) -> dict[str, Any]:
    token = request_owner.set(owner)
    try:
        with Session.begin() as s:
            result = repair_live_day_gaps(s, owner, target, force=force, allow_network=True)
            doc_row = s.get(Setting, live_setting_key(owner, target.isoformat()))
            doc = dict(doc_row.value) if doc_row and isinstance(doc_row.value, dict) else None
            if doc is not None:
                result['seq'] = int(doc.get('latest_seq') or 0)
                result['points_count'] = len(doc.get('points') or [])
                result['backfilled_count'] = int(doc.get('backfilled_count') or 0)
                result['display_currency'] = display_currency.strip().upper() or 'CNY'
        return result
    finally:
        request_owner.reset(token)


@router.post('/api/portfolio/live-pnl/repair')
async def api_repair_portfolio_live_pnl(
    date_str: str = Query(..., alias='date'),
    force: bool = Query(default=False),
    display_currency: str = Query(default='CNY'),
):
    """P3-D: Manually inspect & repair active-session gaps for a single Beijing date using real historical bars."""
    owner = require_active_owner()
    target = vc.parse_date(date_str)
    if target > cal.bj_today():
        raise HTTPException(422, '不能修复未来日期的历史行情数据。')
    return await asyncio.to_thread(_repair_live_date_sync, owner, target, force, display_currency)


class CalendarSupplementsUpdateInput(BaseModel):
    supplements: dict[str, Any]


@router.get('/api/portfolio/calendar-status')
async def api_get_calendar_status():
    """P3-E: Return official exchange calendar coverage status, tiered alerts, and last check result."""
    require_active_owner()
    return await asyncio.to_thread(market_sessions.get_calendar_status_payload)


def _check_calendar_updates_sync(owner: str, probe_official: bool = True) -> dict[str, Any]:
    res = market_sessions.check_calendar_updates(probe_official_urls=probe_official)
    if res.get('extended_calendars'):
        # Recompute affected recent days strictly in background after validated calendar coverage extension
        trigger_background_integrity_check(owner, days=HISTORY_INTEGRITY_DAYS, force=True)
    return res


@router.post('/api/portfolio/calendar-status/check')
async def api_check_calendar_status(probe_official: bool = Query(default=True)):
    """P3-E: Check upstream exchange_calendars & official announcements without fabricating coverage."""
    owner = require_active_owner()
    return await asyncio.to_thread(_check_calendar_updates_sync, owner, probe_official)


def _save_calendar_supplements_sync(owner: str, supplements: dict[str, Any]) -> dict[str, Any]:
    res = market_sessions.save_calendar_supplements_atomic(supplements)
    if not res.get('ok'):
        val = res.get('validation') or {}
        errs = val.get('errors') or ['补充日历校验未通过']
        raise HTTPException(
            status_code=422,
            detail={
                'message': '补充日历校验未通过：' + '；'.join(str(e) for e in errs[:3]),
                'validation': val,
            },
        )
    cals_summary = (res.get('validation') or {}).get('calendars') or {}
    target_cals = ','.join(sorted(cals_summary.keys())) or 'calendar_supplements'
    with Session.begin() as s:
        s.add(Audit(
            owner_id=owner,
            action='calendar_supplement',
            target=target_cals,
            details={'calendars': cals_summary},
        ))
    trigger_background_integrity_check(owner, days=HISTORY_INTEGRITY_DAYS, force=True)
    return res


@router.put('/api/portfolio/calendar-supplements')
async def api_put_calendar_supplements(body: CalendarSupplementsUpdateInput):
    """Validate, atomically persist, and hot-reload official exchange calendar supplements."""
    owner = require_active_owner()
    return await asyncio.to_thread(_save_calendar_supplements_sync, owner, body.supplements)


@router.get('/api/portfolio/live-pnl/stream')
async def api_stream_portfolio_live_pnl(
    request: Request,
    display_currency: str = Query(default='CNY'),
    mode: str = Query(default='auto', pattern='^(auto|live|estimate|settled)$'),
    after_seq: int = Query(default=0, ge=0),
    client_date: str | None = Query(default=None),
    client_curve_version: int | None = Query(default=None, ge=0),
):
    """Non-blocking SSE stream for today's live portfolio PnL & Total Assets.

    - Never blocks the asyncio event loop on synchronous network fetches (reads cache / returns preparing immediately).
    - Replays missed points via `after_seq` on reconnect when `curve_version` matches.
    - Sends full replacement snapshot (`replace_points=True`) whenever coverage rebuilds (`curve_version` changes)
      or across Beijing 00:00 midnight rollover.
    - In `estimate`/`settled` modes, emits updates ONLY when the persisted frozen snapshot itself revises (ignores live ticks).
    """
    owner = require_active_owner()
    disp = display_currency.strip().upper() or 'CNY'
    is_frozen_mode = mode in {'estimate', 'settled'}

    def _main_frozen_sig(p: dict[str, Any]) -> tuple[Any, ...]:
        dq = p.get('data_quality') or {}
        bd = p.get('breakdown') or {}
        return (
            p.get('date'),
            p.get('mode'),
            tuple(p.get('available_modes') or ()),
            p.get('status'),
            p.get('net_pnl'),
            p.get('total_assets'),
            p.get('covered_net_pnl'),
            p.get('covered_total_assets'),
            tuple(sorted(bd.items())),
            dq.get('fx_open_date'),
            dq.get('fx_close_date'),
            len(p.get('points') or ()),
            p.get('curve_version'),
            p.get('coverage_sig'),
        )

    async def event_gen():
        loop = asyncio.get_running_loop()
        q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=16)
        with _SUB_LOCK:
            _SUBSCRIBERS.setdefault(owner, set()).add((loop, q))

        today = cal.bj_today()
        last_sent_date = today.isoformat()
        eff_after_seq = 0 if (client_date and client_date.strip() != last_sent_date) else after_seq
        last_sent_seq = eff_after_seq
        last_sent_curve_version = int(client_curve_version or 0)
        last_frozen_sig: tuple[Any, ...] | None = None
        last_push_mono = 0.0
        try:
            # 1. Immediate non-blocking cache read (triggers background worker if cold)
            payload = await asyncio.to_thread(
                _read_cached_live_payload_sync,
                owner, today, disp,
                mode=mode, after_seq=0, trigger_if_missing=True,
            )
            cur_seq = int(payload.get('seq') or 0)
            cur_curve_version = int(payload.get('curve_version') or 0)
            # Force full replacement snapshot if client holds stale seq OR older/rebuilt curve_version!
            version_mismatch = (cur_curve_version > 0) and (
                (client_curve_version is not None and client_curve_version != cur_curve_version)
                or (client_curve_version is None and eff_after_seq > 0 and cur_curve_version > 1)
            )
            if (eff_after_seq > cur_seq and cur_seq > 0) or version_mismatch:
                eff_after_seq = 0
            if not is_frozen_mode and eff_after_seq > 0 and payload.get('status') != 'preparing':
                missed = [p for p in payload['points'] if int(p['seq']) > eff_after_seq]
                for pt in missed:
                    yield f"id: {pt['seq']}\nevent: point\ndata: {json.dumps(pt, ensure_ascii=False)}\n\n"
                yield f"id: {cur_seq}\nevent: snapshot\ndata: {json.dumps({**payload, 'points': missed, 'replace_points': False}, ensure_ascii=False)}\n\n"
            else:
                yield f"id: {cur_seq}\nevent: snapshot\ndata: {json.dumps({**payload, 'replace_points': True}, ensure_ascii=False)}\n\n"
            last_sent_seq = cur_seq
            last_sent_curve_version = cur_curve_version
            last_sent_date = payload.get('date') or last_sent_date
            if is_frozen_mode:
                last_frozen_sig = _main_frozen_sig(payload)
            last_push_mono = loop.time()

            # 2. Push committed updates & handle Beijing midnight rollover / coverage curve rebuilds
            while True:
                if await request.is_disconnected():
                    break
                got_event = False
                try:
                    await asyncio.wait_for(q.get(), timeout=15.0)
                    got_event = True
                except asyncio.TimeoutError:
                    pass

                cur_today = cal.bj_today()
                cur_today_str = cur_today.isoformat()
                rolled_over = cur_today_str != last_sent_date

                if not got_event and not rolled_over:
                    yield ': keepalive\n\n'
                    continue

                if rolled_over:
                    # Cross-midnight reset: seq starts fresh from 0 for the new Beijing day!
                    last_sent_date = cur_today_str
                    last_sent_seq = 0
                    last_sent_curve_version = 0
                    last_frozen_sig = None

                # Throttle pushes to at most once per MIN_PUSH_INTERVAL_SEC (except immediate midnight reset)
                if not rolled_over:
                    elapsed = loop.time() - last_push_mono
                    if elapsed < MIN_PUSH_INTERVAL_SEC:
                        await asyncio.sleep(MIN_PUSH_INTERVAL_SEC - elapsed)

                full = await asyncio.to_thread(
                    _read_cached_live_payload_sync,
                    owner, cur_today, disp,
                    mode=mode, after_seq=0, trigger_if_missing=rolled_over,
                )
                cur_seq = int(full.get('seq') or 0)
                cur_curve_version = int(full.get('curve_version') or 0)
                if is_frozen_mode:
                    sig_now = _main_frozen_sig(full)
                    if rolled_over or sig_now != last_frozen_sig:
                        yield f"id: {cur_seq}\nevent: snapshot\ndata: {json.dumps({**full, 'replace_points': True}, ensure_ascii=False)}\n\n"
                        last_frozen_sig = sig_now
                        last_sent_seq = cur_seq
                        last_sent_curve_version = cur_curve_version
                        last_push_mono = loop.time()
                    continue
                version_changed = (cur_curve_version != last_sent_curve_version)
                if rolled_over or cur_seq < last_sent_seq or version_changed:
                    # Send complete clean replacement snapshot on midnight rollover, seq reset, or coverage rebuild!
                    yield f"id: {cur_seq}\nevent: snapshot\ndata: {json.dumps({**full, 'replace_points': True}, ensure_ascii=False)}\n\n"
                    last_sent_seq = cur_seq
                    last_sent_curve_version = cur_curve_version
                    last_push_mono = loop.time()
                else:
                    new_pts = [p for p in full['points'] if int(p['seq']) > last_sent_seq]
                    if new_pts or cur_seq != last_sent_seq:
                        for pt in new_pts:
                            yield f"id: {pt['seq']}\nevent: point\ndata: {json.dumps(pt, ensure_ascii=False)}\n\n"
                        yield f"id: {cur_seq}\nevent: snapshot\ndata: {json.dumps({**full, 'points': new_pts, 'replace_points': False}, ensure_ascii=False)}\n\n"
                        last_sent_seq = cur_seq
                        last_push_mono = loop.time()
        finally:
            with _SUB_LOCK:
                subs = _SUBSCRIBERS.get(owner)
                if subs:
                    subs.discard((loop, q))
                    if not subs:
                        _SUBSCRIBERS.pop(owner, None)

    return StreamingResponse(
        event_gen(),
        media_type='text/event-stream',
        headers={
            'Cache-Control': 'no-cache',
            'Connection': 'keep-alive',
            'X-Accel-Buffering': 'no',
        },
    )
