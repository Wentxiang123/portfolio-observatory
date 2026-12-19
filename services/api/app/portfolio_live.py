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
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, localcontext
import json
from hashlib import sha256
from threading import Lock, Thread
from typing import Any
from zoneinfo import ZoneInfo

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from .db import ManualSnapshot, Session, Setting, now, request_owner
from . import feeder_error_review as fer
from . import fx as fx_mod
from . import pnl_calendar as cal
from .manual_holdings import build_holding_view, decimal_text
from .news_desk import require_active_owner

router = APIRouter()

BJ_TZ = ZoneInfo('Asia/Shanghai')
NY_TZ = ZoneInfo('America/New_York')
LIVE_PREFIX = 'portfolio_live'
LIVE_SCHEMA_VERSION = 1
MIN_PUSH_INTERVAL_SEC = 5.0
STALE_QUOTE_THRESHOLD_SEC = 300  # 5 minutes during active CN session -> freeze last trusted value & warn
TRUE_GAP_THRESHOLD_SEC = 900     # 15 minutes of active market trading without bars/samples -> leave breakpoint

# Shared public market quote cache across requests/owners (NEVER stores private owner holdings)
_QUOTE_CACHE_LOCK = Lock()
_QUOTE_CACHE: dict[tuple[str, str], tuple[datetime, Any]] = {}
_LAST_TRUSTED_QUOTES: dict[tuple[str, str], tuple[datetime, Any]] = {}
_QUOTE_CACHE_TTL_SEC = 15.0
_OKX_CANDLE_TTL_SEC = 60.0
_OKX_SPOT_TTL_SEC = 8.0
_FUND_NAV_CACHE_TTL_SEC = 240.0
BATCH_FETCH_TIMEOUT_SEC = 15.0

# Deduplicated background initial-sampling guard per owner
_INFLIGHT_LOCK = Lock()
_INFLIGHT_OWNERS: set[str] = set()

# In-process SSE subscriber hub keyed by owner
_SUB_LOCK = Lock()
_SUBSCRIBERS: dict[str, set[tuple[asyncio.AbstractEventLoop, asyncio.Queue[dict[str, Any]]]]] = {}


def live_setting_key(owner: str, day_str: str) -> str:
    return f'{LIVE_PREFIX}:{owner}:{day_str}'


def _upsert_setting(session, key: str, value: dict[str, Any]) -> None:
    stmt = (
        pg_insert(Setting)
        .values(key=key, value=value)
        .on_conflict_do_update(index_elements=[Setting.key], set_={'value': value})
    )
    session.execute(stmt)


def _d(val: Any) -> Decimal:
    parsed = cal._to_decimal(val)
    return parsed if parsed is not None else Decimal(0)


def _d_opt(val: Any) -> Decimal | None:
    return cal._to_decimal(val)


def _fmt(d: Decimal | None, places: int = 6) -> str | None:
    return cal._fmt_money(d, places)


def _is_cn_trading_day(d: date) -> bool:
    return cal.is_market_trading_day('CN_SH', d)


def _is_cn_market_open(dt_bj: datetime) -> bool:
    if not _is_cn_trading_day(dt_bj.date()):
        return False
    hm = dt_bj.hour * 60 + dt_bj.minute
    return (9 * 60 + 30 <= hm <= 11 * 60 + 30) or (13 * 60 <= hm <= 15 * 60)


def _is_cn_lunch_break(dt_bj: datetime) -> bool:
    if not _is_cn_trading_day(dt_bj.date()):
        return False
    hm = dt_bj.hour * 60 + dt_bj.minute
    return 11 * 60 + 30 < hm < 13 * 60


def _cn_trading_elapsed_sec(quote_dt_bj: datetime, sampled_dt_bj: datetime) -> int:
    """Active CN A-share trading seconds elapsed between `quote_dt_bj` and `sampled_dt_bj` (excludes lunch break)."""
    q_bj = quote_dt_bj.astimezone(BJ_TZ)
    s_bj = sampled_dt_bj.astimezone(BJ_TZ)
    if s_bj <= q_bj or q_bj.date() != s_bj.date() or not _is_cn_trading_day(s_bj.date()):
        return 0
    d = s_bj.date()
    sessions = [
        (datetime(d.year, d.month, d.day, 9, 30, 0, tzinfo=BJ_TZ), datetime(d.year, d.month, d.day, 11, 30, 0, tzinfo=BJ_TZ)),
        (datetime(d.year, d.month, d.day, 13, 0, 0, tzinfo=BJ_TZ), datetime(d.year, d.month, d.day, 15, 0, 0, tzinfo=BJ_TZ)),
    ]
    total = 0
    for start, end in sessions:
        lo = max(q_bj, start)
        hi = min(s_bj, end)
        if hi > lo:
            total += int((hi - lo).total_seconds())
    return total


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
    sampled_iso = now_bj.isoformat()
    quote_iso = quote_dt_bj.isoformat() if quote_dt_bj is not None else None
    if valuation_tier == 'official_nav':
        return {
            'quote_time': None,
            'sampled_at': sampled_iso,
            'quote_state': 'official',
            'quote_state_label': '官方净值已确认',
            'quote_lag_sec': None,
            'delay_frozen': False,
        }
    if not _is_cn_trading_day(target_day):
        return {
            'quote_time': quote_iso,
            'sampled_at': sampled_iso,
            'quote_state': 'closed',
            'quote_state_label': '周末/节假日休市',
            'quote_lag_sec': None,
            'delay_frozen': False,
        }
    if paused:
        return {
            'quote_time': quote_iso,
            'sampled_at': sampled_iso,
            'quote_state': 'paused',
            'quote_state_label': '暂停代理·待核对',
            'quote_lag_sec': None,
            'delay_frozen': False,
        }
    if not proxy_symbol:
        return {
            'quote_time': None,
            'sampled_at': sampled_iso,
            'quote_state': 'awaiting_nav',
            'quote_state_label': '待晚间净值',
            'quote_lag_sec': None,
            'delay_frozen': False,
        }
    # Proxy-enabled feeder fund on a CN trading day
    if (not is_today) or (now_bj.hour >= 15):
        return {
            'quote_time': quote_iso,
            'sampled_at': sampled_iso,
            'quote_state': 'closed',
            'quote_state_label': '已收盘',
            'quote_lag_sec': None,
            'delay_frozen': False,
        }
    hm = now_bj.hour * 60 + now_bj.minute
    if hm < 9 * 60 + 30:
        return {
            'quote_time': quote_iso,
            'sampled_at': sampled_iso,
            'quote_state': 'closed',
            'quote_state_label': '盘前休市',
            'quote_lag_sec': None,
            'delay_frozen': False,
        }
    if _is_cn_lunch_break(now_bj):
        return {
            'quote_time': quote_iso,
            'sampled_at': sampled_iso,
            'quote_state': 'closed',
            'quote_state_label': '午间休市',
            'quote_lag_sec': None,
            'delay_frozen': False,
        }
    # Active CN trading session (09:30-11:30 or 13:00-15:00 BJ)
    if quote_dt_bj is None:
        # Opened <= 5 min ago without first bar yet -> waiting briefly; > 5 min -> delayed_frozen
        open_dt = (
            datetime(target_day.year, target_day.month, target_day.day, 9, 30, 0, tzinfo=BJ_TZ)
            if hm <= 11 * 60 + 30
            else datetime(target_day.year, target_day.month, target_day.day, 13, 0, 0, tzinfo=BJ_TZ)
        )
        lag = max(0, int((now_bj - open_dt).total_seconds()))
        is_frozen = used_fallback or lag > STALE_QUOTE_THRESHOLD_SEC
        return {
            'quote_time': None,
            'sampled_at': sampled_iso,
            'quote_state': 'delayed_frozen' if is_frozen else 'live',
            'quote_state_label': '交易中延迟·已冻结' if is_frozen else '等待开盘首笔报价',
            'quote_lag_sec': lag,
            'delay_frozen': is_frozen,
        }
    lag = _cn_trading_elapsed_sec(quote_dt_bj, now_bj)
    is_frozen = used_fallback or (lag > STALE_QUOTE_THRESHOLD_SEC)
    return {
        'quote_time': quote_iso,
        'sampled_at': sampled_iso,
        'quote_state': 'delayed_frozen' if is_frozen else 'live',
        'quote_state_label': '交易中延迟·已冻结' if is_frozen else '交易中实时',
        'quote_lag_sec': lag,
        'delay_frozen': is_frozen,
    }


def _active_market_windows_for_day(target_day: date, active_markets: set[str]) -> list[tuple[int, int]]:
    """Return merged active trading windows [start_ts, end_ts] within Beijing `target_day` for held intraday markets."""
    day_start = datetime(target_day.year, target_day.month, target_day.day, 0, 0, 0, tzinfo=BJ_TZ)
    day_end = day_start + timedelta(days=1)
    d_lo = int(day_start.timestamp())
    d_hi = int(day_end.timestamp())
    raw: list[tuple[int, int]] = []

    if 'CRYPTO' in active_markets:
        raw.append((d_lo, d_hi))
    if 'CN' in active_markets and _is_cn_trading_day(target_day):
        raw.append((
            int(datetime(target_day.year, target_day.month, target_day.day, 9, 30, 0, tzinfo=BJ_TZ).timestamp()),
            int(datetime(target_day.year, target_day.month, target_day.day, 11, 30, 0, tzinfo=BJ_TZ).timestamp()),
        ))
        raw.append((
            int(datetime(target_day.year, target_day.month, target_day.day, 13, 0, 0, tzinfo=BJ_TZ).timestamp()),
            int(datetime(target_day.year, target_day.month, target_day.day, 15, 0, 0, tzinfo=BJ_TZ).timestamp()),
        ))
    if 'HK' in active_markets and cal.is_market_trading_day('HK', target_day):
        raw.append((
            int(datetime(target_day.year, target_day.month, target_day.day, 9, 30, 0, tzinfo=BJ_TZ).timestamp()),
            int(datetime(target_day.year, target_day.month, target_day.day, 12, 0, 0, tzinfo=BJ_TZ).timestamp()),
        ))
        raw.append((
            int(datetime(target_day.year, target_day.month, target_day.day, 13, 0, 0, tzinfo=BJ_TZ).timestamp()),
            int(datetime(target_day.year, target_day.month, target_day.day, 16, 0, 0, tzinfo=BJ_TZ).timestamp()),
        ))
    if 'US' in active_markets:
        for ny_day in (target_day - timedelta(days=1), target_day):
            if not cal.is_market_trading_day('US', ny_day):
                continue
            us_open = datetime(ny_day.year, ny_day.month, ny_day.day, 9, 30, 0, tzinfo=NY_TZ).astimezone(BJ_TZ)
            us_close = datetime(ny_day.year, ny_day.month, ny_day.day, 16, 0, 0, tzinfo=NY_TZ).astimezone(BJ_TZ)
            lo = max(d_lo, int(us_open.timestamp()))
            hi = min(d_hi, int(us_close.timestamp()))
            if hi > lo:
                raw.append((lo, hi))

    if not raw:
        return []
    raw.sort()
    merged: list[tuple[int, int]] = [raw[0]]
    for s_ts, e_ts in raw[1:]:
        prev_s, prev_e = merged[-1]
        if s_ts <= prev_e:
            merged[-1] = (prev_s, max(prev_e, e_ts))
        else:
            merged.append((s_ts, e_ts))
    return merged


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


def _get_last_trusted(kind: str, sym_key: str, target_day: date) -> tuple[datetime, Any] | None:
    with _QUOTE_CACHE_LOCK:
        hit = _LAST_TRUSTED_QUOTES.get((kind, sym_key))
    if not hit:
        return None
    dt_bj = hit[0].astimezone(BJ_TZ)
    if dt_bj.date() != target_day:
        return None
    return dt_bj, hit[1]


def _get_cached_yahoo(sym: str, range_str: str = '10d', *, force_live: bool = False) -> tuple[list[tuple[datetime, Decimal]], Decimal | None]:
    key = ('yahoo', f'{sym}:{range_str}')
    cur_now = cal.now()
    if not force_live:
        with _QUOTE_CACHE_LOCK:
            hit = _QUOTE_CACHE.get(key)
            if hit and (cur_now - hit[0]).total_seconds() < _QUOTE_CACHE_TTL_SEC:
                return hit[1]
    val = cal.fetch_yahoo_intraday(sym, range_str=range_str)
    with _QUOTE_CACHE_LOCK:
        _QUOTE_CACHE[key] = (cur_now, val)
        _LAST_TRUSTED_QUOTES[('yahoo', sym)] = (cur_now, val)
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
    with _QUOTE_CACHE_LOCK:
        _QUOTE_CACHE[key] = (cur_now, val)
        _LAST_TRUSTED_QUOTES[('fund_cn', code)] = (cur_now, val)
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
        with _QUOTE_CACHE_LOCK:
            _QUOTE_CACHE[candle_key] = (cur_now, list(bars))

    # Merge fast OKX public spot ticker on today so crypto updates continuously without waiting 5m!
    if target_day == today:
        spot_hit_val: tuple[datetime, Decimal] | None = None
        if not force_live:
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

    with _QUOTE_CACHE_LOCK:
        _LAST_TRUSTED_QUOTES[('okx', f'{inst_id}:{target_day.isoformat()}')] = (cur_now, list(bars))
    return bars


def _prefetch_quotes_parallel(
    *,
    yahoo_syms: set[str],
    fund_codes: set[str],
    okx_insts: set[str],
    target_day: date,
    force_live: bool = False,
    timeout_sec: float | None = None,
) -> tuple[
    dict[str, tuple[list[tuple[datetime, Decimal]], Decimal | None] | Exception],
    dict[str, list[tuple[date, Decimal]] | Exception],
    dict[str, list[tuple[datetime, Decimal]] | Exception],
    list[str],
]:
    """Fetch all distinct quotes in parallel under a strict overall wall-clock timeout.

    On timeout/error for any symbol, falls back to today's last trusted quote (with explicit stale warning);
    never hangs waiting on slow sockets and never silently fabricates zero for cold-start missing symbols.
    """
    yahoo_out: dict[str, tuple[list[tuple[datetime, Decimal]], Decimal | None] | Exception] = {}
    fund_out: dict[str, list[tuple[date, Decimal]] | Exception] = {}
    okx_out: dict[str, list[tuple[datetime, Decimal]] | Exception] = {}
    stale_notes: list[str] = []
    fallback_syms: set[str] = set()

    tasks: list[tuple[str, str]] = []
    for sym in sorted(yahoo_syms):
        tasks.append(('yahoo', sym))
    for code in sorted(fund_codes):
        tasks.append(('fund_cn', code))
    for inst in sorted(okx_insts):
        tasks.append(('okx', inst))

    if not tasks:
        return yahoo_out, fund_out, okx_out, stale_notes, fallback_syms

    budget = BATCH_FETCH_TIMEOUT_SEC if timeout_sec is None else max(0.2, float(timeout_sec))
    # Separate concurrency lanes so Yahoo never starves Eastmoney/OKX, while capping Yahoo cold TLS burst to 4.
    # Prioritize symbols that do NOT yet have a trusted quote today so cold-start unvalued items converge first!
    yahoo_list = sorted(yahoo_syms, key=lambda s: (_get_last_trusted('yahoo', s, target_day) is not None, s))
    other_tasks = [('fund_cn', c) for c in sorted(fund_codes)] + [('okx', i) for i in sorted(okx_insts)]

    yahoo_pool = ThreadPoolExecutor(max_workers=min(4, max(1, len(yahoo_list))), thread_name_prefix='live-yf') if yahoo_list else None
    other_pool = ThreadPoolExecutor(max_workers=min(5, max(1, len(other_tasks))), thread_name_prefix='live-ot') if other_tasks else None
    future_map = {}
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
                if kind == 'yahoo':
                    yahoo_out[ident] = val
                elif kind == 'fund_cn':
                    fund_out[ident] = val
                else:
                    okx_out[ident] = val
            except Exception as exc:
                tkey = f'{ident}:{target_day.isoformat()}' if kind == 'okx' else ident
                trusted = _get_last_trusted(kind, tkey, target_day)
                if trusted is not None:
                    last_dt_bj, last_val = trusted
                    stale_notes.append(f'{ident} 最新行情获取失败，已沿用 {last_dt_bj.strftime("%H:%M")} 可信报价')
                    fallback_syms.add(ident)
                    if kind == 'yahoo':
                        yahoo_out[ident] = last_val
                    elif kind == 'fund_cn':
                        fund_out[ident] = last_val
                    else:
                        okx_out[ident] = last_val
                else:
                    if kind == 'yahoo':
                        yahoo_out[ident] = exc
                    elif kind == 'fund_cn':
                        fund_out[ident] = exc
                    else:
                        okx_out[ident] = exc

        for fut in not_done:
            fut.cancel()
            kind, ident = future_map[fut]
            tkey = f'{ident}:{target_day.isoformat()}' if kind == 'okx' else ident
            trusted = _get_last_trusted(kind, tkey, target_day)
            if trusted is not None:
                last_dt_bj, last_val = trusted
                stale_notes.append(f'{ident} 报价请求超时，已沿用 {last_dt_bj.strftime("%H:%M")} 可信报价')
                fallback_syms.add(ident)
                if kind == 'yahoo':
                    yahoo_out[ident] = last_val
                elif kind == 'fund_cn':
                    fund_out[ident] = last_val
                else:
                    okx_out[ident] = last_val
            else:
                err = TimeoutError(f'{ident} 行情请求超过 {budget:.0f}s 超时')
                if kind == 'yahoo':
                    yahoo_out[ident] = err
                elif kind == 'fund_cn':
                    fund_out[ident] = err
                else:
                    okx_out[ident] = err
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
        dt_bj = cal._parse_iso_bj(raw)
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
            l_start, l_deltas = cal._ledger_quantity_timeline(session, r['account_id'], r['symbol'], day_start, day_end)
            if l_start > 0 or l_deltas:
                start_qty += l_start
                intraday_deltas.extend(l_deltas)
                basis_tags.add('ledger_historical')
        else:
            record: ManualSnapshot | None = cal._snapshot_for_day(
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
                        nav_hit = cal._nav_at_or_before(fund_navs, snap_dt.date())
                        snap_price = nav_hit[1] if nav_hit else None
                    elif yahoo_sym and yahoo_bars:
                        snap_price = cal._price_at_or_before(yahoo_bars, snap_dt)
                    elif okx_inst and okx_bars:
                        snap_price = cal._price_at_or_before(okx_bars, snap_dt)
                    if snap_price is not None and snap_price > 0:
                        q = cal._divide_fixed_shares(snap_val, snap_price)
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
                f_adj = cal._manual_fund_cn_day_adjustments(
                    session, owner, r['account_id'], r['symbol'], target_day, record, hist_list
                )
                row_start = max(Decimal(0), q - f_adj['start_qty_undo'])
                if record.archived and row_start <= 0 and not f_adj['has_day_activity']:
                    continue
                start_qty += row_start
                fund_adj_combined['day_buy_qty'] += f_adj['day_buy_qty']
                fund_adj_combined['day_buy_amount'] += f_adj['day_buy_amount']
                fund_adj_combined['day_buy_fee'] += f_adj['day_buy_fee']
                fund_adj_combined['day_sells'].extend(f_adj['day_sells'])
                if f_adj['has_day_activity']:
                    fund_adj_combined['has_day_activity'] = True
                    basis_tags.add('position_action_split')
            else:
                m_deltas = cal._manual_action_intraday_deltas(session, owner, r['account_id'], r['symbol'], day_start, day_end)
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

    holding_view = cal._augment_holding_view_with_day_liquidated_assets(
        session, owner, target_day, holding_view, manual_history
    )

    # Collect currencies from holdings, cash groups, and in-transit/receivable records, and pre-plan deduplicated fetches
    assets_by_cur: dict[str, list[dict[str, Any]]] = {}
    need_yahoo: set[str] = set()
    need_funds: set[str] = set(cal._collect_in_transit_needed_funds(session, owner, target_day))
    need_okx: set[str] = set()
    for asset in holding_view.get('assets') or []:
        cur = str(asset.get('currency') or '').upper()
        if cur:
            assets_by_cur.setdefault(cur, []).append(asset)
        ys = cal._resolve_yahoo_symbol(asset)
        fc = cal._resolve_fund_cn_code(asset) if not ys else None
        oi = cal._resolve_okx_inst_id(asset) if (not ys and not fc) else None
        if ys:
            need_yahoo.add(ys)
        elif fc:
            need_funds.add(fc)
            pcfg = cal.get_effective_fund_proxy(session, owner, fc)
            if pcfg and pcfg.get('proxy_symbol'):
                need_yahoo.add(str(pcfg['proxy_symbol']).strip().upper())
        elif oi:
            need_okx.add(oi)
    for grp in holding_view.get('groups') or []:
        cur = str(grp.get('currency') or '').upper()
        if cur:
            assets_by_cur.setdefault(cur, [])
    for cur in cal._collect_in_transit_currencies(session, owner, target_day):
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
    cal_fallback_map = _load_same_day_calendar_fallback_map(session, owner, target_day, set(assets_by_cur.keys()))

    if allow_network and (need_yahoo or need_funds or need_okx):
        yahoo_local, fund_local, okx_local, batch_stale, fallback_syms = _prefetch_quotes_parallel(
            yahoo_syms=need_yahoo,
            fund_codes=need_funds,
            okx_insts=need_okx,
            target_day=target_day,
            force_live=force_live,
        )
        stale_warnings.extend(batch_stale)

    for cur, cur_assets in sorted(assets_by_cur.items()):
        group_meta = next((g for g in (holding_view.get('groups') or []) if str(g.get('currency') or '').upper() == cur), None)
        cur_cash_now = _d(group_meta.get('cash')) if group_meta else Decimal(0)
        day_flows = cal._collect_day_external_flows(session, owner, cur, day_start, day_end)
        day_cash_delta = cal._collect_day_cash_delta(session, owner, cur, day_start, day_end)
        cash_after = cal._collect_cash_delta_after(session, owner, cur, day_end) if target_day < today else Decimal(0)
        cash_close = max(Decimal(0), cur_cash_now - cash_after)
        cash_open = max(Decimal(0), cash_close - day_cash_delta)

        opening_mkt = Decimal(0)
        closing_mkt = Decimal(0)
        closing_mkt_no_fund_est = Decimal(0)
        cn_fund_pnl = Decimal(0)
        equity_pnl = Decimal(0)
        crypto_pnl = Decimal(0)
        effective_day_sell_proceeds: dict[str, Decimal] = {}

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
            yahoo_sym = cal._resolve_yahoo_symbol(asset)
            fund_cn_code = cal._resolve_fund_cn_code(asset) if not yahoo_sym else None
            okx_inst = cal._resolve_okx_inst_id(asset) if (not yahoo_sym and not fund_cn_code) else None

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
                unvalued_items.append({
                    'asset_key': asset['key'],
                    'symbol': asset['symbol'],
                    'currency': cur,
                    'known_value': _fmt(known_val, 4) if known_val is not None else None,
                    'reason': fetch_error or qty_err or '缺少持仓份额或净值日期',
                })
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
                                cal_reused = True
                    elif (yahoo_sym or okx_inst) and c_status in {'ok', 'provisional', 'closed'} and c_tier != 'unvalued':
                        if c_ref is not None and c_ref > 0:
                            eff_end = c_end if (c_end is not None and c_end > 0) else (c_ref if c_status == 'closed' else None)
                            if eff_end is not None and eff_end > 0:
                                category = 'crypto' if okx_inst else 'equity'
                                c_bars = _parse_cal_hhmm_bars(target_day, c_entry.get('points'))
                                if c_bars:
                                    a_pnl, end_price, raw_pts = cal._compute_asset_intraday_pnl(c_ref, c_bars, start_qty, intraday_deltas)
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
                                cal_reused = True

                if cal_reused:
                    continue
                unvalued_items.append({
                    'asset_key': asset['key'],
                    'symbol': asset['symbol'],
                    'currency': cur,
                    'known_value': _fmt(known_val, 4) if known_val is not None else None,
                    'reason': fetch_error,
                })
                continue

            # --- Branch A: CN Mutual Funds (FUND_CN) ---
            if fund_cn_code:
                nav_map = dict(fund_navs)
                nav_today = nav_map.get(target_day)
                prev_hit = cal._nav_at_or_before(fund_navs, target_day - timedelta(days=1))
                proxy_cfg = cal.get_effective_fund_proxy(session, owner, fund_cn_code)

                if nav_today is not None and prev_hit is not None:
                    # Official NAV disclosed for target_day
                    prev_nav = prev_hit[1]
                    open_v, close_v, a_pnl, fund_end_qty, sell_proc_map = cal._evaluate_fund_cn_day_position(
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
                elif not _is_cn_trading_day(target_day):
                    # Weekend or CN public holiday: carry last official NAV cleanly with 0 price change
                    if prev_hit is None:
                        unvalued_items.append({
                            'asset_key': asset['key'], 'symbol': asset['symbol'], 'currency': cur,
                            'known_value': _fmt(known_val, 4) if known_val is not None else None,
                            'reason': '缺少最近正式净值',
                        })
                        continue
                    ref_nav = prev_hit[1]
                    open_v, close_v, a_pnl, _, sell_proc_map = cal._evaluate_fund_cn_day_position(
                        start_qty=start_qty, ref_nav=ref_nav, cur_nav=ref_nav, adj=fund_adj
                    )
                    effective_day_sell_proceeds.update(sell_proc_map)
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
                else:
                    # Weekday before official NAV disclosure: ETF feeder proxy estimate OR pure-bond carry_nav
                    if prev_hit is None:
                        unvalued_items.append({
                            'asset_key': asset['key'], 'symbol': asset['symbol'], 'currency': cur,
                            'known_value': _fmt(known_val, 4) if known_val is not None else None,
                            'reason': '缺少前序正式净值，无法估值',
                        })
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
                                open_v, close_v, a_pnl, _, sell_proc_map = cal._evaluate_fund_cn_day_position(
                                    start_qty=start_qty, ref_nav=base_nav, cur_nav=est_nav_exact, adj=fund_adj
                                )
                                effective_day_sell_proceeds.update(sell_proc_map)
                                # Baseline "基金维持昨值" holds base_nav for un-redeemed shares + confirmed day buys
                                _, close_v_no_est, _, _, _ = cal._evaluate_fund_cn_day_position(
                                    start_qty=start_qty, ref_nav=base_nav, cur_nav=base_nav, adj=fund_adj
                                )
                                opening_mkt += open_v
                                closing_mkt += close_v
                                closing_mkt_no_fund_est += close_v_no_est
                                cn_fund_pnl += a_pnl
                                has_bars = bool(pv.get('has_intraday_bars'))
                                tier_key = 'feeder_estimate' if has_bars else 'carry_nav'
                                tier_values[tier_key] += close_v

                                p_last_iso = pv.get('proxy_last_time')
                                p_last_dt = cal._parse_iso_bj(p_last_iso)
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
                                all_asset_timelines.append({
                                    'currency': cur,
                                    'category': 'cn_fund',
                                    'is_feeder_est': True,
                                    'open_val': open_v,
                                    'close_val': close_v,
                                    'points': pv.get('intraday_points') or [],
                                    'constant_pnl': Decimal(0),
                                })
                                valued_asset_keys.append(asset['key'])
                                proxy_done = True

                    if not proxy_done:
                        # Pure bond fund (e.g. 007169) or unmapped/paused fund: carry last official NAV in total assets!
                        ref_nav = prev_hit[1]
                        open_v, close_v, a_pnl, _, sell_proc_map = cal._evaluate_fund_cn_day_position(
                            start_qty=start_qty, ref_nav=ref_nav, cur_nav=ref_nav, adj=fund_adj
                        )
                        effective_day_sell_proceeds.update(sell_proc_map)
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
                continue

            # --- Branch B: Stocks / ETFs (Yahoo) & Crypto (OKX) ---
            category = 'crypto' if okx_inst else 'equity'
            asset_mkt = str(asset.get('market') or '').upper()
            if okx_inst:
                active_markets.add('CRYPTO')
            elif asset_mkt in {'CN_SH', 'CN_SZ'}:
                active_markets.add('CN')
            elif asset_mkt == 'HK':
                active_markets.add('HK')
            elif asset_mkt == 'US':
                active_markets.add('US')
            if yahoo_sym:
                ref_price, day_bars = cal._slice_day_bars(yahoo_bars, target_day, fallback_prev_close=yahoo_prev_close)
            else:
                ref_price, day_bars = cal._slice_day_bars(okx_bars, target_day)

            if ref_price is None or ref_price <= 0:
                unvalued_items.append({
                    'asset_key': asset['key'], 'symbol': asset['symbol'], 'currency': cur,
                    'known_value': _fmt(known_val, 4) if known_val is not None else None,
                    'reason': '缺少日初参考价',
                })
                continue

            if not day_bars and not intraday_deltas:
                # Market closed / before open: keep ref_price value cleanly in total assets
                carry_v = ref_price * start_qty
                opening_mkt += carry_v
                closing_mkt += carry_v
                closing_mkt_no_fund_est += carry_v
                tier_values['market_quote'] += carry_v
                valued_asset_keys.append(asset['key'])
                continue

            a_pnl, end_price, raw_pts = cal._compute_asset_intraday_pnl(ref_price, day_bars, start_qty, intraday_deltas)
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
            })
            valued_asset_keys.append(asset['key'])

        fund_navs_by_code = {code: val for code, val in fund_local.items() if isinstance(val, list)}
        it_state = cal._compute_day_in_transit_state(
            session,
            owner,
            cur,
            target_day,
            fund_navs_by_code=fund_navs_by_code,
            effective_day_sell_proceeds=effective_day_sell_proceeds,
        )
        in_transit_open = it_state['in_transit_open']
        in_transit_close = it_state['in_transit_close']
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
            'closing_total_no_fund_est': closing_mkt_no_fund_est + cash_close + in_transit_close,
            'net_flow': net_flow_orig,
            'flows': day_flows,
            'cn_fund_pnl': cn_fund_pnl,
            'equity_pnl': equity_pnl,
            'crypto_pnl': crypto_pnl,
            'tier_values': tier_values,
            'fund_settlements': cur_fund_settlements,
        }

    cov_descriptor = {
        'valued': sorted(set(valued_asset_keys)),
        'unvalued': sorted(str(u.get('asset_key') or '') for u in unvalued_items),
        'pending_ver': sorted(str(p.get('id') or p.get('reason') or '') for p in pending_verification),
        'currencies': sorted(per_currency.keys()),
    }
    coverage_sig = sha256(json.dumps(cov_descriptor, sort_keys=True, separators=(',', ':')).encode()).hexdigest()[:16]

    return {
        'date': target_day.isoformat(),
        'is_today': is_today,
        'evaluated_at': now_bj.isoformat(),
        'latest_quote_at': max(quote_timestamps).isoformat() if quote_timestamps else None,
        'per_currency': per_currency,
        'fund_details': fund_details,
        'close_estimate_metas': close_estimate_metas,
        'active_markets': sorted(active_markets),
        'unvalued_items': unvalued_items,
        'pending_verification': pending_verification,
        'valued_asset_keys': cov_descriptor['valued'],
        'coverage_sig': coverage_sig,
        'stale_warnings': stale_warnings,
        'all_asset_timelines': all_asset_timelines,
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
            dt_f = cal._parse_iso_bj(fl.get('occurred_at'))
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
                dt_f = cal._parse_iso_bj(fl.get('occurred_at'))
                if dt_f is not None:
                    ts_set.add(int(dt_f.timestamp()))

    sorted_ts = sorted(ts_set)

    # Pre-index each asset's points by ts for O(N) forward-fill sweep
    asset_cursors: list[tuple[dict[str, Any], list[tuple[int, Decimal]], int, Decimal]] = []
    for item in eval_res['all_asset_timelines']:
        pts_sorted = sorted(((int(p['ts']), _d(p['pnl'])) for p in item['points']), key=lambda x: x[0])
        asset_cursors.append((item, pts_sorted, 0, Decimal(0)))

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
            item, pts_sorted, ptr, last_p = asset_cursors[i]
            while ptr < len(pts_sorted) and pts_sorted[ptr][0] <= ts:
                last_p = pts_sorted[ptr][1]
                ptr += 1
            asset_cursors[i] = (item, pts_sorted, ptr, last_p)

            c = item['currency']
            cat = item['category']
            # Strictly future-free: only intraday bar prices apply here; evening official NAV (pts_sorted==[])
            # stays 0 across intraday bars and is reconciled at the final settlement/correction point!
            eff_p = last_p if pts_sorted else Decimal(0)
            if cat == 'cn_fund':
                cur_cn_pnl[c] += eff_p
                if not item['is_feeder_est']:
                    cur_cn_no_est_pnl[c] += eff_p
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
                    dt_f = cal._parse_iso_bj(fl.get('occurred_at'))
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
        points.append({
            'seq': seq,
            'ts': ts,
            't': dt_bj.strftime('%H:%M'),
            'backfilled': bool(mark_backfilled and not is_start),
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
        # No-fund-est total removes feeder proxy PnL while keeping official NAV + equity + crypto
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
    return {
        'seq': seq,
        'ts': ts,
        't': dt_bj.strftime('%H:%M'),
        'backfilled': False,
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
) -> dict[str, Any]:
    """Compute, merge/persist intraday live portfolio curve, handle evening NAV settlement idempotently, and notify SSE."""
    now_bj = cal.bj_now()
    today = now_bj.date()
    day = target_day or today
    if day > today:
        raise HTTPException(422, '不能采样未来日期的实时组合数据。')

    day_str = day.isoformat()
    skey = live_setting_key(owner, day_str)
    existing_row = session.get(Setting, skey)
    existing: dict[str, Any] | None = (
        dict(existing_row.value)
        if existing_row and isinstance(existing_row.value, dict) and existing_row.value.get('schema') == LIVE_SCHEMA_VERSION
        else None
    )

    fx_open_doc = fx_mod.get_historical_fx_rates(session, day - timedelta(days=1), allow_fetch=allow_network)
    fx_cur_doc = fx_mod.get_historical_fx_rates(session, day, allow_fetch=allow_network)

    portfolio = cal._load_portfolio(session)
    holding_view = build_holding_view(session, portfolio)
    manual_history = cal._manual_history(session)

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

    if need_full_rebuild:
        points = _reconstruct_intraday_points(
            eval_res, fx_open_doc, fx_cur_doc, day,
            mark_backfilled=(day < today or now_bj.hour > 0 or now_bj.minute >= 5),
        )
        # ALWAYS append the final current/reconciliation point when values or FX differ from last historical bar
        # (even if < 60s after last bar or on historical days!) so points[-1] strictly equals headline net_pnl & total_assets.
        cur_ts = (
            int(now_bj.timestamp())
            if day == today
            else int(datetime(day.year, day.month, day.day, 20, 0, 0, tzinfo=BJ_TZ).timestamp())
        )
        last_pt = points[-1] if points else None
        final_ts = max(cur_ts, int(last_pt['ts']) + 1) if last_pt is not None else cur_ts
        final_cand = _build_current_point_snapshot(eval_res, fx_cur_doc, day, final_ts, len(points) + 1)
        by_cur_diff = (last_pt is None) or (last_pt.get('by_currency') != final_cand.get('by_currency'))
        fx_diff = (last_pt is None) or ((last_pt.get('fx') or {}).get('rates') != (final_cand.get('fx') or {}).get('rates'))
        time_gap = (last_pt is not None) and (day == today) and (cur_ts - int(last_pt['ts']) >= 60)
        if by_cur_diff or fx_diff or time_gap:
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
                    final_cand['marker'] = reconcile_marker
                    markers.append(reconcile_marker)
                elif fx_diff:
                    final_cand['marker'] = {
                        'kind': 'fx_reconcile',
                        'label': '汇率校正',
                        'detail': f'按最新可得汇率（{(fx_cur_doc or {}).get("fx_as_of_date") or day_str}）校准末值',
                        'ts': final_ts,
                        't': datetime.fromtimestamp(final_ts, timezone.utc).astimezone(BJ_TZ).strftime('%H:%M'),
                    }
            points.append(final_cand)
    else:
        points = existing_points
        last_seq = max(int(p.get('seq') or 0) for p in points)
        last_ts = int(points[-1]['ts'])
        cur_ts = int(now_bj.timestamp()) if day == today else int(datetime(day.year, day.month, day.day, 23, 59, tzinfo=BJ_TZ).timestamp())

        # Backfill any missing historical bars if backend was offline for > 5 minutes
        if cur_ts - last_ts > 330:
            rebuilt = _reconstruct_intraday_points(eval_res, fx_open_doc, fx_cur_doc, day, mark_backfilled=True)
            for rp in rebuilt:
                if int(rp['ts']) > last_ts and int(rp['ts']) < cur_ts - 30:
                    last_seq += 1
                    rp['seq'] = last_seq
                    rp['backfilled'] = True
                    points.append(rp)
                    last_ts = int(rp['ts'])

        # Append live point when minute advanced OR when official NAV just settled OR values changed
        marker_obj: dict[str, Any] | None = None
        if newly_settled:
            parts = []
            for ns in newly_settled:
                d_val = _d(ns['delta_pnl'])
                sign = '+' if d_val > 0 else ''
                parts.append(f'{ns["symbol"]} 净值 {ns["nav"]}（校正 {sign}{ns["delta_pnl"]}）')
            marker_obj = {
                'kind': 'nav_settlement',
                'label': '净值校正',
                'detail': '；'.join(parts),
                'ts': cur_ts,
                't': now_bj.strftime('%H:%M'),
                'funds': [ns['fund_code'] for ns in newly_settled],
            }
            markers.append(marker_obj)

        cand = _build_current_point_snapshot(eval_res, fx_cur_doc, day, max(cur_ts, last_ts), last_seq + 1, marker=marker_obj)
        prev_by_cur = points[-1].get('by_currency')
        changed = (cand['by_currency'] != prev_by_cur) or (marker_obj is not None)
        if marker_obj is not None or (cur_ts - last_ts >= 55) or changed:
            if not marker_obj and cur_ts <= last_ts and points:
                # Same-second or historical re-sample with changed values: update final point in-place with new seq
                points[-1] = cand
            elif not marker_obj and changed and (cur_ts - last_ts < 5) and points:
                # Sub-5s rapid refresh with changed values: update latest point cleanly
                points[-1] = cand
            else:
                points.append(cand)

    # Cap stored points to 2000 per day (1440 minutes/day + event points)
    if len(points) > 2000:
        points = [points[0]] + points[-1999:]

    active_markets = set(eval_res.get('active_markets') or [])
    gap_segments = _annotate_curve_gaps(points, day, active_markets)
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
        'latest_seq': int(points[-1]['seq']) if points else 0,
        'curve_version': curve_version,
        'coverage_sig': new_coverage_sig,
        'valued_count': len(eval_res.get('valued_asset_keys') or []),
        'active_markets': sorted(active_markets),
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
        'updated_at': now().isoformat(),
    }
    _upsert_setting(session, skey, stored_doc)

    # Non-blocking accumulation of feeder estimation review samples (0 network calls; uses already-fetched caches)
    try:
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

    # Sync shared PnL calendar when official NAV newly settles — REUSE already-fetched quote caches (zero duplicate network!)
    if newly_settled and sync_calendar_on_settle:
        try:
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
                    sample_and_persist_live_day(
                        session,
                        owner=owner,
                        target_day=next_day,
                        force_live=False,
                        allow_network=allow_network,
                        sync_calendar_on_settle=True,
                        reset_opening_baseline=True,
                    )
                except Exception:
                    pass

    return stored_doc


def run_live_sampler_tick(owner: str, *, allow_network: bool = True, force_live: bool = False) -> dict[str, Any]:
    """Single background tick: sets request_owner, samples today + yesterday late NAV, commits DB, THEN notifies SSE."""
    token = request_owner.set(owner)
    try:
        today = cal.bj_today()
        yesterday = today - timedelta(days=1)
        caught_up_yesterday = False
        backfill_ctx: dict[str, Any] = {}
        with Session.begin() as s:
            if cal.has_pending_fund_cn_nav(s, owner, target_day=yesterday):
                try:
                    sample_and_persist_live_day(
                        s, owner, target_day=yesterday, force_live=True, allow_network=allow_network,
                    )
                    caught_up_yesterday = True
                except Exception:
                    pass
            doc = sample_and_persist_live_day(
                s, owner, target_day=today, force_live=force_live, allow_network=allow_network,
                review_backfill_out=backfill_ctx if allow_network else None,
            )
        # Notify SSE clients STRICTLY AFTER DB transaction has committed!
        _notify_subscribers(owner, {
            'type': 'update',
            'date': doc['date'],
            'seq': doc['latest_seq'],
            'curve_version': int(doc.get('curve_version') or 1),
        })
        # Kick off non-blocking, 12h-throttled daily close backfill strictly AFTER commit (never blocks sampler)
        if allow_network and backfill_ctx.get('fund_details'):
            fer.trigger_background_daily_backfill(
                owner,
                backfill_ctx['target_day'],
                backfill_ctx['fund_details'],
                backfill_ctx['fund_cache'],
                backfill_ctx['yahoo_cache'],
            )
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
) -> dict[str, Any]:
    """Project a canonical stored live day doc into any `display_currency` without changing asset membership."""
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
                f_rates = fl.get('fx_rates') if isinstance(fl.get('fx_rates'), dict) else rates_open
                r_flow = Decimal(1) if cur == disp else fx_mod.cross_rate(cur, disp, f_rates)
                if r_flow is None:
                    r_flow = r0
                f_disp = f_amt * r_flow
                cur_flow_disp += f_disp
                f_ts = fl.get('ts')
                if f_ts is None:
                    dt_f = cal._parse_iso_bj(fl.get('occurred_at'))
                    f_ts = int(dt_f.timestamp()) if dt_f is not None else 0
                all_fixed_flows.append((int(f_ts), f_disp))
                if fl.get('fx_estimated'):
                    any_flow_fx_estimated = True
        else:
            cur_flow_disp = _d(cdata.get('net_flow')) * r0
        with localcontext() as ctx:
            ctx.prec = 48
            opening_total += _d(cdata.get('opening_total')) * r0
            total_assets += _d(cdata.get('closing_total')) * r1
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
        p_fx_pnl = p_net - (p_cn + p_eq + p_cr)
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
    if has_missing:
        status = 'partial'
        if has_unvalued:
            bad_syms = '、'.join(sorted({u.get('symbol', '') for u in coverage['unvalued_items'] if u.get('symbol')}))
            status_label = f'部分行情缺失（{bad_syms}），总额暂不可用' if bad_syms else '部分行情缺失，总额暂不可用'
        elif has_pending_ver:
            status_label = f'存在 {len(pending_verification)} 项在途/资金记录待核对，完整净收益暂不可用'
        else:
            status_label = '缺少汇率，总额暂不可用'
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
            'sample_interval_sec': 60,
            'max_push_interval_sec': int(MIN_PUSH_INTERVAL_SEC),
        },
        'updated_at': doc.get('updated_at'),
    }


def _empty_or_preparing_payload(target_day: date, display_currency: str, *, preparing: bool) -> dict[str, Any]:
    return {
        'date': target_day.isoformat(),
        'is_today': target_day == cal.bj_today(),
        'display_currency': display_currency.upper(),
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
            'sample_interval_sec': 60,
            'max_push_interval_sec': int(MIN_PUSH_INTERVAL_SEC),
        },
        'updated_at': None,
    }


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
    skey = live_setting_key(owner, target_day.isoformat())
    row = session.get(Setting, skey)
    doc = row.value if (row and isinstance(row.value, dict) and row.value.get('schema') == LIVE_SCHEMA_VERSION) else None
    if doc is None and allow_initial_sample:
        doc = sample_and_persist_live_day(session, owner, target_day, force_live=False, allow_network=True)
    if doc is None:
        return _empty_or_preparing_payload(target_day, display_currency, preparing=False)
    review_store = fer.load_review_store(session, owner)
    return _convert_stored_live_doc(doc, display_currency, mode=mode, after_seq=after_seq, review_store=review_store)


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
        with Session() as s:
            skey = live_setting_key(owner, target_day.isoformat())
            row = s.get(Setting, skey)
            doc = row.value if (row and isinstance(row.value, dict) and row.value.get('schema') == LIVE_SCHEMA_VERSION) else None
            review_store = fer.load_review_store(s, owner) if doc is not None else None
        if doc is None:
            is_today = target_day == cal.bj_today()
            if trigger_if_missing and is_today:
                trigger_background_sample(owner)
                return _empty_or_preparing_payload(target_day, display_currency, preparing=True)
            return _empty_or_preparing_payload(target_day, display_currency, preparing=False)
        return _convert_stored_live_doc(doc, display_currency, mode=mode, after_seq=after_seq, review_store=review_store)
    finally:
        request_owner.reset(token)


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
    target = cal._parse_date(date_str) if date_str else today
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
    target = cal._parse_date(date_str) if date_str else today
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
                portfolio = cal._load_portfolio(s)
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
            view = _convert_stored_live_doc(doc, display_currency, mode='auto', review_store=review_store)
            seq = int(doc.get('latest_seq') or 0)
            cver = int(doc.get('curve_version') or 1)
            dstr = str(doc.get('date') or target.isoformat())
        # Notify SSE clients strictly AFTER DB commit!
        if target == cal.bj_today():
            _notify_subscribers(owner, {'type': 'update', 'date': dstr, 'seq': seq, 'curve_version': cver})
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
    target = cal._parse_date(date_str) if date_str else today
    if target > today:
        raise HTTPException(422, '不能刷新未来日期的实时组合数据。')
    view, _, _ = await asyncio.to_thread(_refresh_live_sync, owner, target, display_currency)
    return view


@router.get('/api/portfolio/live-pnl/stream')
async def api_stream_portfolio_live_pnl(
    request: Request,
    display_currency: str = Query(default='CNY'),
    after_seq: int = Query(default=0, ge=0),
    client_date: str | None = Query(default=None),
    client_curve_version: int | None = Query(default=None, ge=0),
):
    """Non-blocking SSE stream for today's live portfolio PnL & Total Assets.

    - Never blocks the asyncio event loop on synchronous network fetches (reads cache / returns preparing immediately).
    - Replays missed points via `after_seq` on reconnect when `curve_version` matches.
    - Sends full replacement snapshot (`replace_points=True`) whenever coverage rebuilds (`curve_version` changes)
      or across Beijing 00:00 midnight rollover.
    """
    owner = require_active_owner()
    disp = display_currency.strip().upper() or 'CNY'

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
        last_push_mono = 0.0
        try:
            # 1. Immediate non-blocking cache read (triggers background worker if cold)
            payload = await asyncio.to_thread(
                _read_cached_live_payload_sync,
                owner, today, disp,
                mode='auto', after_seq=0, trigger_if_missing=True,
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
            if eff_after_seq > 0 and payload.get('status') != 'preparing':
                missed = [p for p in payload['points'] if int(p['seq']) > eff_after_seq]
                for pt in missed:
                    yield f"id: {pt['seq']}\nevent: point\ndata: {json.dumps(pt, ensure_ascii=False)}\n\n"
                yield f"id: {cur_seq}\nevent: snapshot\ndata: {json.dumps({**payload, 'points': missed, 'replace_points': False}, ensure_ascii=False)}\n\n"
            else:
                yield f"id: {cur_seq}\nevent: snapshot\ndata: {json.dumps({**payload, 'replace_points': True}, ensure_ascii=False)}\n\n"
            last_sent_seq = cur_seq
            last_sent_curve_version = cur_curve_version
            last_sent_date = payload.get('date') or last_sent_date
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

                # Throttle pushes to at most once per MIN_PUSH_INTERVAL_SEC (except immediate midnight reset)
                if not rolled_over:
                    elapsed = loop.time() - last_push_mono
                    if elapsed < MIN_PUSH_INTERVAL_SEC:
                        await asyncio.sleep(MIN_PUSH_INTERVAL_SEC - elapsed)

                full = await asyncio.to_thread(
                    _read_cached_live_payload_sync,
                    owner, cur_today, disp,
                    mode='auto', after_seq=0, trigger_if_missing=rolled_over,
                )
                cur_seq = int(full.get('seq') or 0)
                cur_curve_version = int(full.get('curve_version') or 0)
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
