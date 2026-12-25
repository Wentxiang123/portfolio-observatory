"""Unified market identification, exchange session/auction calendar, XSHG coverage boundary & degraded fallback.

Single source of truth shared across:
- `market.py`
- `pnl_calendar.py`
- `portfolio_live.py`
- `live_quote_engine.py`
- `position_events.py`

Key invariants:
1. Unified symbol/market inference:
   - `=F` -> `FUTURES` (Globex/commodity hours, never cropped to US equity 09:30-16:00 ET)
   - `=X` -> `FX` (weekday 24h Sun 17:00 ET - Fri 17:00 ET)
   - `^GDAXI`, `^KS11`, etc. -> real local index markets (`DE`/`XETR`, `KR`/`XKRX`, etc.)
   - `BTC-USD`, `ETH-USD`, etc. -> `CRYPTO` (24/7, never cropped; distinct from US share classes like `BRK-B`)
   - `.SZ` -> `CN_SZ`, `.SS`/`.SH` -> `CN_SH`
2. Exchange closing auctions & anti-post-close pollution:
   - `HK` (`XHKG`): CAS close +8..+10 min (covering both full day 16:00-16:10 HKT and half-day 12:00-12:10 HKT).
   - `GB` (`XLON`): closing auction +5 min (16:30-16:35 / half-day 12:30-12:35 London), plus evidenced PME extension (capped at +15 min).
   - Preserves original timestamps inside closing auctions and prefers auction prints over continuous close, while strictly dropping post-auction prints.
   - `JP` (`XTKS`) and `US` (`XNYS`) keep exact continuous close semantics.
3. XSHG 2026-12-31 boundary, official local supplement, degraded fallback, & 90/30-day alerts:
   - Distinguishes weekends (closed) vs out-of-bounds weekdays (degraded fallback) vs unexpected calendar anomalies (never cached).
   - Supports official local JSON supplement (`MARKET_CALENDAR_SUPPLEMENT_PATH` or `app/data/calendar_supplements.json`).
   - On out-of-bounds CN weekdays without official supplement, allows intraday quotes on CN 09:30-11:30 / 13:00-15:00 BJ, marks degraded, and forbids official settlement.
   - Triggers daily 90-day / 30-day / expired alerts and exposes structured alert payloads for UI reminders.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from functools import lru_cache
import json
import logging
import os
from pathlib import Path
import re
from threading import Lock
from typing import Any, Iterable
from zoneinfo import ZoneInfo

import exchange_calendars as xcals
import pandas as pd

from .db import now as _db_now

log = logging.getLogger('uvicorn.error')

BJ_TZ = ZoneInfo('Asia/Shanghai')
NY_TZ = ZoneInfo('America/New_York')

# Core equity markets (preserving exact legacy contract of market.MARKETS)
MARKETS: dict[str, tuple[str, str, str]] = {
    'US': ('XNYS', 'America/New_York', 'USD'),
    'HK': ('XHKG', 'Asia/Hong_Kong', 'HKD'),
    'CN_SH': ('XSHG', 'Asia/Shanghai', 'CNY'),
    'CN_SZ': ('XSHG', 'Asia/Shanghai', 'CNY'),
    'JP': ('XTKS', 'Asia/Tokyo', 'JPY'),
    'GB': ('XLON', 'Europe/London', 'GBP'),
    'MY': ('XKLS', 'Asia/Kuala_Lumpur', 'MYR'),
}

# Extended index/international exchange markets
EXTENDED_MARKETS: dict[str, tuple[str, str, str]] = {
    'DE': ('XETR', 'Europe/Berlin', 'EUR'),
    'KR': ('XKRX', 'Asia/Seoul', 'KRW'),
    'FR': ('XPAR', 'Europe/Paris', 'EUR'),
    'AU': ('XASX', 'Australia/Sydney', 'AUD'),
    'TW': ('XTAI', 'Asia/Taipei', 'TWD'),
    'SG': ('XSES', 'Asia/Singapore', 'SGD'),
}

ALL_CALENDAR_MARKETS: dict[str, tuple[str, str, str]] = {**MARKETS, **EXTENDED_MARKETS}
CONTINUOUS_MARKETS: frozenset[str] = frozenset({'CRYPTO', 'FUTURES', 'FX'})
YAHOO_MARKETS: frozenset[str] = frozenset(ALL_CALENDAR_MARKETS.keys()) | frozenset({'FUTURES', 'FX', 'INDEX'})
CN_MARKETS: frozenset[str] = frozenset({'CN_SH', 'CN_SZ', 'FUND_CN'})

# Closing auction base windows & maximum evidenced extension (minutes after continuous close)
CLOSING_AUCTION_BASE_MIN: dict[str, int] = {
    'HK': 10,  # HKEX CAS: +8..+10 min (normal 16:00-16:10 HKT, half-day 12:00-12:10 HKT)
    'GB': 5,   # LSE CPX: +5 min (normal 16:30-16:35 London, half-day 12:30-12:35 London)
}
CLOSING_AUCTION_MAX_EXT_MIN: dict[str, int] = {
    'GB': 15,  # Evidenced LSE PME/extension cap (+15 min total past continuous close)
}

_CRYPTO_QUOTE_SUFFIXES: frozenset[str] = frozenset({
    'USD', 'USDT', 'USDC', 'BUSD', 'FDUSD', 'DAI', 'TUSD',
    'EUR', 'GBP', 'JPY', 'HKD', 'CNY', 'CNH', 'KRW', 'AUD', 'CAD', 'CHF', 'SGD',
    'BTC', 'ETH', 'SOL', 'BNB',
})
_CRYPTO_SYMBOL_RE = re.compile(r'^[A-Z0-9]{1,20}-([A-Z]{2,6})$')

_SUFFIX_TO_MARKET: tuple[tuple[str, str], ...] = (
    ('.SZ', 'CN_SZ'),
    ('.SS', 'CN_SH'),
    ('.SH', 'CN_SH'),
    ('.HK', 'HK'),
    ('.T', 'JP'),
    ('.L', 'GB'),
    ('.KL', 'MY'),
    ('.DE', 'DE'),
    ('.F', 'DE'),
    ('.KS', 'KR'),
    ('.KQ', 'KR'),
    ('.PA', 'FR'),
    ('.AX', 'AU'),
    ('.TW', 'TW'),
    ('.TWO', 'TW'),
    ('.SI', 'SG'),
)

_INDEX_SYMBOL_TO_MARKET: dict[str, str] = {
    '^GDAXI': 'DE',
    '^MDAXI': 'DE',
    '^SDAXI': 'DE',
    '^TECDAX': 'DE',
    '^KS11': 'KR',
    '^KQ11': 'KR',
    '^KS200': 'KR',
    '^GSPC': 'US',
    '^DJI': 'US',
    '^IXIC': 'US',
    '^NDX': 'US',
    '^RUT': 'US',
    '^VIX': 'US',
    '^NYA': 'US',
    '^SOX': 'US',
    '^HSI': 'HK',
    '^HSCE': 'HK',
    '^HSTECH': 'HK',
    '^N225': 'JP',
    '^TOPX': 'JP',
    '^FTSE': 'GB',
    '^FTMC': 'GB',
    '^KLSE': 'MY',
    '^SSEC': 'CN_SH',
    '^SSE50': 'CN_SH',
    '^CSI300': 'CN_SH',
    '^SZSC': 'CN_SZ',
    '^FCHI': 'FR',
    '^AXJO': 'AU',
    '^AORD': 'AU',
    '^TWII': 'TW',
    '^STI': 'SG',
}

_TIMEZONE_TO_MARKET: dict[str, str] = {
    'America/New_York': 'US',
    'Asia/Hong_Kong': 'HK',
    'Asia/Shanghai': 'CN_SH',
    'Asia/Tokyo': 'JP',
    'Europe/London': 'GB',
    'Asia/Kuala_Lumpur': 'MY',
    'Europe/Berlin': 'DE',
    'Asia/Seoul': 'KR',
    'Europe/Paris': 'FR',
    'Australia/Sydney': 'AU',
    'Asia/Taipei': 'TW',
    'Asia/Singapore': 'SG',
}

_DEFAULT_SUPPLEMENT_PATH = Path(__file__).resolve().parent / 'data' / 'calendar_supplements.json'
_ISO_DATE_RE = re.compile(r'^\d{4}-\d{2}-\d{2}$')
_HHMM_RE = re.compile(r'^(?:[01]\d|2[0-3]):[0-5]\d$')
_PLACEHOLDER_SOURCES: frozenset[str] = frozenset({
    'tbd', 'todo', 'mock', 'fake', 'test', 'placeholder', 'dummy', 'xxx', 'n/a', 'na', 'none',
    '待定', '测试', '占位', '临时', '模拟',
})
_MAJOR_EQUITY_CALS: frozenset[str] = frozenset({
    'XSHG', 'XSHE', 'XHKG', 'XNYS', 'XTKS', 'XLON', 'XKLS',
})
CORE_TRACKED_CALENDARS: tuple[str, ...] = (
    'XSHG', 'XHKG', 'XNYS', 'XTKS', 'XLON', 'XKLS',
)
CALENDAR_DISPLAY_LABELS: dict[str, str] = {
    'XSHG': '沪深',
    'XSHE': '深市',
    'XHKG': '港股',
    'XNYS': '美股',
    'XTKS': '日股',
    'XLON': '英股',
    'XKLS': '马股',
    'XETR': '德股',
    'XKRX': '韩股',
    'XPAR': '法股',
    'XASX': '澳股',
    'XTAI': '台股',
    'XSES': '新股',
}
CALENDAR_TO_MARKETS: dict[str, list[str]] = {
    'XSHG': ['CN_SH', 'CN_SZ', 'FUND_CN'],
    'XHKG': ['HK'],
    'XNYS': ['US'],
    'XTKS': ['JP'],
    'XLON': ['GB'],
    'XKLS': ['MY'],
    'XETR': ['DE'],
    'XKRX': ['KR'],
    'XPAR': ['FR'],
    'XASX': ['AU'],
    'XTAI': ['TW'],
    'XSES': ['SG'],
}
_MAX_EXTENSION_DAYS = 730

_SUPPLEMENT_LOCK = Lock()
_SUPPLEMENT_OVERRIDE: dict[str, dict[str, Any]] | None = None
_SUPPLEMENT_FILE_CACHE: tuple[str, int | None, dict[str, dict[str, Any]]] | None = None
_LAST_VALID_SUPPLEMENTS: dict[str, CalendarSupplement] = {}
_CAL_CHECK_LOCK = Lock()
_LAST_CAL_CHECK_RESULT: dict[str, Any] | None = None
_LAST_CAL_CHECK_DAY: date | None = None
_OFFICIAL_CAL_URLS: dict[str, tuple[str, ...]] = {
    'XSHG': (
        'https://www.sse.com.cn/disclosure/dealinstruc/closed/',
        'https://www.szse.cn/disclosure/notice/general/',
    ),
    'XHKG': (
        'https://www.hkex.com.hk/Services/Trading-Hours-and-Severe-Weather-Arrangements/Trading-Hours/Securities-Market',
    ),
    'XNYS': (
        'https://www.nyse.com/markets/hours-calendars',
    ),
    'XTKS': (
        'https://www.jpx.co.jp/english/corporate/about-jpx/calendar/',
    ),
    'XLON': (
        'https://www.londonstockexchange.com/equities-trading/business-days',
    ),
    'XKLS': (
        'https://www.bursamalaysia.com/about_bursa/about_us/calendar',
    ),
}

_EXTENSION_LOCK = Lock()
_EVIDENCED_AUCTION_EXTENSIONS: dict[tuple[str, date], datetime] = {}

_ALERT_LOCK = Lock()
_LAST_DAILY_ALERT_DAY: dict[tuple[str, str], date] = {}


def now() -> datetime:
    return _db_now()


@dataclass(frozen=True)
class CalendarSupplement:
    cal_code: str
    coverage_end: date
    holidays: frozenset[date]
    extra_sessions: frozenset[date]
    half_days: dict[date, tuple[str, str]]
    source: str
    official_url: str | None = None
    coverage_start: date | None = None

    @property
    def effective_start(self) -> date:
        if self.coverage_start is not None:
            return self.coverage_start
        anchors = [date(self.coverage_end.year, 1, 1), *self.holidays, *self.extra_sessions, *self.half_days.keys()]
        return min(anchors)

    def covers(self, d: date) -> bool:
        return self.effective_start <= d <= self.coverage_end

    def is_session(self, d: date) -> bool:
        if d in self.holidays:
            return False
        return (d in self.extra_sessions) or (d.weekday() < 5)


@dataclass(frozen=True)
class SessionBounds:
    market: str
    cal_code: str
    local_day: date
    open_utc: datetime
    break_start_utc: datetime | None
    break_end_utc: datetime | None
    close_utc: datetime
    auction_end_utc: datetime
    is_half_day: bool
    calendar_out_of_bounds: bool
    calendar_degraded: bool
    settlement_allowed: bool
    source: str


def clear_session_caches() -> None:
    """Reset runtime extension evidence & daily alert deduplication state (for isolated tests)."""
    with _EXTENSION_LOCK:
        _EVIDENCED_AUCTION_EXTENSIONS.clear()
    with _ALERT_LOCK:
        _LAST_DAILY_ALERT_DAY.clear()


def reset_daily_alert_state() -> None:
    with _ALERT_LOCK:
        _LAST_DAILY_ALERT_DAY.clear()


@lru_cache(maxsize=24)
def get_xcals_calendar(cal_code: str):
    return xcals.get_calendar(cal_code)


def calendar(market: str):
    """Return underlying `exchange_calendars` object for a configured market code."""
    m = (market or '').strip().upper()
    if m not in ALL_CALENDAR_MARKETS:
        raise KeyError(market)
    return get_xcals_calendar(ALL_CALENDAR_MARKETS[m][0])


def _is_yahoo_crypto_symbol(sym: str) -> bool:
    m = _CRYPTO_SYMBOL_RE.fullmatch(sym)
    if not m:
        return False
    return m.group(1) in _CRYPTO_QUOTE_SUFFIXES


def infer_market(
    symbol: str,
    hint_market: str | None = None,
    *,
    exchange_timezone: str | None = None,
    instrument_type: str | None = None,
) -> str | None:
    """Unified market & asset-class inference across fast quotes, slow bars, and session guards."""
    s = (symbol or '').strip().upper()
    hint = (hint_market or '').strip().upper()
    tz = (exchange_timezone or '').strip()
    itype = (instrument_type or '').strip().upper()

    # 1. Unambiguous Yahoo symbol patterns always take precedence over stale/generic hints
    if s.endswith('=F'):
        return 'FUTURES'
    if s.endswith('=X'):
        return 'FX'
    if itype == 'CRYPTOCURRENCY' or _is_yahoo_crypto_symbol(s):
        return 'CRYPTO'

    for suffix, mkt in _SUFFIX_TO_MARKET:
        if s.endswith(suffix):
            return mkt

    if s.startswith('^'):
        if s in _INDEX_SYMBOL_TO_MARKET:
            return _INDEX_SYMBOL_TO_MARKET[s]
        if tz in _TIMEZONE_TO_MARKET:
            return _TIMEZONE_TO_MARKET[tz]
        if hint in ALL_CALENDAR_MARKETS:
            return hint
        return 'INDEX'

    # 2. Explicit valid hint market
    if hint in ALL_CALENDAR_MARKETS or hint in CONTINUOUS_MARKETS:
        return hint

    # 3. Upstream exchange timezone
    if tz in _TIMEZONE_TO_MARKET:
        return _TIMEZONE_TO_MARKET[tz]

    # 4. Plain US ticker fallback (only when no dot, no ^, no =)
    if s and '.' not in s and '=' not in s and not s.startswith('^'):
        return 'US'

    return None


def active_market_key(mkt: str | None) -> str | None:
    """Map granular market code (`CN_SH`/`CN_SZ`, etc.) to portfolio curve active_market key."""
    m = (mkt or '').strip().upper()
    if not m:
        return None
    if m in CN_MARKETS:
        return 'CN'
    return m


def _parse_supplement_payload(raw: Any) -> dict[str, CalendarSupplement]:
    if not isinstance(raw, dict):
        return {}
    out: dict[str, CalendarSupplement] = {}
    for cal_code_raw, entry in raw.items():
        if not isinstance(entry, dict):
            continue
        cal_code = str(cal_code_raw or '').strip().upper()
        if not cal_code:
            continue
        cov_str = str(entry.get('coverage_end') or '').strip()
        if not _ISO_DATE_RE.fullmatch(cov_str):
            continue
        try:
            cov_end = date.fromisoformat(cov_str)
        except ValueError:
            continue
        holidays: set[date] = set()
        for h_raw in entry.get('holidays') or []:
            hs = str(h_raw or '').strip()
            if _ISO_DATE_RE.fullmatch(hs):
                try:
                    holidays.add(date.fromisoformat(hs))
                except ValueError:
                    pass
        extras: set[date] = set()
        for e_raw in entry.get('extra_sessions') or []:
            es = str(e_raw or '').strip()
            if _ISO_DATE_RE.fullmatch(es):
                try:
                    extras.add(date.fromisoformat(es))
                except ValueError:
                    pass
        half_days: dict[date, tuple[str, str]] = {}
        raw_hd = entry.get('half_days') or {}
        if isinstance(raw_hd, dict):
            for hd_str, times in raw_hd.items():
                if not _ISO_DATE_RE.fullmatch(str(hd_str or '').strip()):
                    continue
                if isinstance(times, (list, tuple)) and len(times) >= 2:
                    try:
                        half_days[date.fromisoformat(str(hd_str).strip())] = (str(times[0]), str(times[1]))
                    except ValueError:
                        pass
        src = str(entry.get('source') or '官方本地补充日历').strip()
        url = str(entry.get('official_url')).strip() if entry.get('official_url') else None
        cov_start: date | None = None
        start_str = str(entry.get('coverage_start') or '').strip()
        if _ISO_DATE_RE.fullmatch(start_str):
            try:
                cov_start = date.fromisoformat(start_str)
            except ValueError:
                cov_start = None
        out[cal_code] = CalendarSupplement(
            cal_code=cal_code,
            coverage_end=cov_end,
            holidays=frozenset(holidays),
            extra_sessions=frozenset(extras),
            half_days=half_days,
            source=src,
            official_url=url,
            coverage_start=cov_start,
        )
    return out


def _is_valid_http_url(url: Any) -> bool:
    if not isinstance(url, str):
        return False
    u = url.strip()
    return (u.startswith('https://') or u.startswith('http://')) and len(u) >= 12 and ' ' not in u


def validate_calendar_supplements(
    raw: Any,
    *,
    existing_end_by_cal: dict[str, date] | None = None,
    horizon_anchor_by_cal: dict[str, date] | None = None,
    require_url: bool = True,
) -> dict[str, Any]:
    """Strictly validate local official exchange calendar supplement JSON payload (P3-E).

    Checks:
    - ISO date format for coverage_end, holidays, extra_sessions, half_days.
    - No holiday / extra_session / half_day past coverage_end.
    - No conflict between holidays and extra_sessions.
    - CN weekend make-up days (XSHG/XSHE Sat/Sun) rejected from extra_sessions.
    - Valid traceable http(s) official_url.
    - Refuses silent shortening of existing trusted coverage_end.
    """
    errors: list[str] = []
    warnings: list[str] = []
    if not isinstance(raw, dict):
        return {'ok': False, 'errors': ['补充日历 JSON 根节点必须是对象（dict）'], 'warnings': [], 'calendars': {}}

    cal_summaries: dict[str, dict[str, Any]] = {}
    for cal_code_raw, entry in raw.items():
        if str(cal_code_raw).startswith('_'):
            continue
        cal_code = str(cal_code_raw or '').strip().upper()
        if not cal_code:
            errors.append('存在空的交易所 MIC 代码键名。')
            continue
        if not isinstance(entry, dict):
            errors.append(f'{cal_code}: 条目必须是对象（dict）。')
            continue

        cov_str = str(entry.get('coverage_end') or '').strip()
        if not _ISO_DATE_RE.fullmatch(cov_str):
            errors.append(f'{cal_code}: coverage_end 必须是 YYYY-MM-DD 格式（当前: {cov_str!r}）。')
            continue
        try:
            cov_end = date.fromisoformat(cov_str)
        except ValueError:
            errors.append(f'{cal_code}: coverage_end 不是合法日历日期（当前: {cov_str!r}）。')
            continue

        cov_start: date | None = None
        raw_start = entry.get('coverage_start')
        if raw_start is not None and str(raw_start).strip() != '':
            start_str = str(raw_start).strip()
            if not _ISO_DATE_RE.fullmatch(start_str):
                errors.append(f'{cal_code}: coverage_start 必须是 YYYY-MM-DD 格式（当前: {start_str!r}）。')
                continue
            try:
                cov_start = date.fromisoformat(start_str)
            except ValueError:
                errors.append(f'{cal_code}: coverage_start 不是合法日历日期（当前: {start_str!r}）。')
                continue
            if cov_start > cov_end:
                errors.append(
                    f'{cal_code}: coverage_start ({cov_start.isoformat()}) 不得晚于 coverage_end ({cov_end.isoformat()})。'
                )

        if existing_end_by_cal and cal_code in existing_end_by_cal:
            prev_end = existing_end_by_cal[cal_code]
            if cov_end < prev_end:
                errors.append(
                    f'{cal_code}: coverage_end ({cov_end.isoformat()}) 不得缩短现有可信覆盖截止日 ({prev_end.isoformat()})。'
                )

        url = entry.get('official_url')
        if require_url and not _is_valid_http_url(url):
            errors.append(f'{cal_code}: official_url 缺失或不是有效的 http(s) 官方公告链接（当前: {url!r}）。')
        elif url and not _is_valid_http_url(url):
            errors.append(f'{cal_code}: official_url 格式无效（当前: {url!r}）。')

        source_str = str(entry.get('source') or '').strip()
        if require_url and (not source_str or source_str.lower() in _PLACEHOLDER_SOURCES):
            errors.append(f'{cal_code}: source 必须填写真实官方来源说明，禁止留空或占位符（当前: {source_str!r}）。')

        # Reject fabricated multi-year horizons beyond 2 years past trusted end (or current year+2)
        base_end = (existing_end_by_cal or {}).get(cal_code)
        anchor_override = (horizon_anchor_by_cal or {}).get(cal_code)
        horizon_anchor = anchor_override if anchor_override is not None else (
            base_end if base_end is not None else date(date.today().year, 12, 31)
        )
        if (cov_end - horizon_anchor).days > _MAX_EXTENSION_DAYS:
            errors.append(
                f'{cal_code}: coverage_end ({cov_end.isoformat()}) 距基准日期 {horizon_anchor.isoformat()} 超过 '
                f'{_MAX_EXTENSION_DAYS} 天，拒绝疑似捏造的超远期日历补丁。'
            )

        holidays: set[date] = set()
        raw_holidays = entry.get('holidays')
        if raw_holidays is not None and not isinstance(raw_holidays, list):
            errors.append(f'{cal_code}: holidays 必须是日期数组。')
            raw_holidays = []
        for h_raw in raw_holidays or []:
            hs = str(h_raw or '').strip()
            if not _ISO_DATE_RE.fullmatch(hs):
                errors.append(f'{cal_code}: holidays 包含非 ISO 日期 {h_raw!r}。')
                continue
            try:
                hd = date.fromisoformat(hs)
            except ValueError:
                errors.append(f'{cal_code}: holidays 包含非法日期 {h_raw!r}。')
                continue
            if hd in holidays:
                errors.append(f'{cal_code}: holidays 存在重复日期 {hs}。')
                continue
            if cov_start is not None and hd < cov_start:
                errors.append(f'{cal_code}: 休市日 {hs} 早于 coverage_start ({cov_start.isoformat()})。')
            if hd > cov_end:
                errors.append(f'{cal_code}: 休市日 {hs} 超过了 coverage_end ({cov_end.isoformat()})。')
            holidays.add(hd)

        extras: set[date] = set()
        raw_extras = entry.get('extra_sessions')
        if raw_extras is not None and not isinstance(raw_extras, list):
            errors.append(f'{cal_code}: extra_sessions 必须是日期数组。')
            raw_extras = []
        for e_raw in raw_extras or []:
            es = str(e_raw or '').strip()
            if not _ISO_DATE_RE.fullmatch(es):
                errors.append(f'{cal_code}: extra_sessions 包含非 ISO 日期 {e_raw!r}。')
                continue
            try:
                ed = date.fromisoformat(es)
            except ValueError:
                errors.append(f'{cal_code}: extra_sessions 包含非法日期 {e_raw!r}。')
                continue
            if ed in extras:
                errors.append(f'{cal_code}: extra_sessions 存在重复日期 {es}。')
                continue
            if cov_start is not None and ed < cov_start:
                errors.append(f'{cal_code}: 额外交易日 {es} 早于 coverage_start ({cov_start.isoformat()})。')
            if ed > cov_end:
                errors.append(f'{cal_code}: 额外交易日 {es} 超过了 coverage_end ({cov_end.isoformat()})。')
            if cal_code in {'XSHG', 'XSHE'} and ed.weekday() >= 5:
                errors.append(f'{cal_code}: 中国交易所周末调休工作日 {es} 不能认定为交易日（extra_sessions）。')
            extras.add(ed)

        conflicts = sorted(d.isoformat() for d in (holidays & extras))
        if conflicts:
            errors.append(f'{cal_code}: holidays 与 extra_sessions 存在日期冲突: {", ".join(conflicts)}。')

        half_days_valid: dict[str, list[str]] = {}
        half_day_dates: set[date] = set()
        raw_hd = entry.get('half_days') or {}
        if not isinstance(raw_hd, dict):
            errors.append(f'{cal_code}: half_days 必须是对象（dict）。')
        else:
            for hd_str, times in raw_hd.items():
                hs = str(hd_str or '').strip()
                if not _ISO_DATE_RE.fullmatch(hs):
                    errors.append(f'{cal_code}: half_days 键名不是 ISO 日期: {hd_str!r}。')
                    continue
                try:
                    hdd = date.fromisoformat(hs)
                except ValueError:
                    errors.append(f'{cal_code}: half_days 包含非法日期: {hd_str!r}。')
                    continue
                if cov_start is not None and hdd < cov_start:
                    errors.append(f'{cal_code}: half_days 日期 {hs} 早于 coverage_start ({cov_start.isoformat()})。')
                if hdd > cov_end:
                    errors.append(f'{cal_code}: half_days 日期 {hs} 超过了 coverage_end ({cov_end.isoformat()})。')
                if hdd in holidays:
                    errors.append(f'{cal_code}: half_days 日期 {hs} 与全天休市日 holidays 冲突。')
                    continue
                if not (isinstance(times, (list, tuple)) and len(times) == 2):
                    errors.append(f'{cal_code}: half_days[{hs}] 必须包含 [open, close] 两个 HH:MM 时间字符串。')
                    continue
                t_open = str(times[0]).strip()
                t_close = str(times[1]).strip()
                if not (_HHMM_RE.fullmatch(t_open) and _HHMM_RE.fullmatch(t_close)):
                    errors.append(f'{cal_code}: half_days[{hs}] 时间格式无效（需 24 小时制 HH:MM，当前: [{t_open!r}, {t_close!r}]）。')
                    continue
                if t_open >= t_close:
                    errors.append(f'{cal_code}: half_days[{hs}] 开盘时间 {t_open} 必须早于收盘时间 {t_close}。')
                    continue
                half_day_dates.add(hdd)
                half_days_valid[hs] = [t_open, t_close]

        # Reject extending major exchanges far forward with zero holidays (likely fabricated placeholder!)
        if cal_code in _MAJOR_EQUITY_CALS and not holidays:
            max_empty_days = 14 if cal_code in {'XSHG', 'XSHE'} else 31
            if base_end is None or (cov_end - base_end).days > max_empty_days:
                errors.append(f'{cal_code}: 不允许使用空 holidays 数组直接放行较长覆盖区间（至 {cov_end.isoformat()}）。')
            else:
                warnings.append(f'{cal_code}: holidays 为空，请确认该覆盖区间内确实无官方休市日。')

        eff_start = cov_start or min([date(cov_end.year, 1, 1), *holidays, *extras, *half_day_dates])
        cal_summaries[cal_code] = {
            'coverage_start': eff_start.isoformat(),
            'coverage_end': cov_end.isoformat(),
            'holiday_count': len(holidays),
            'extra_session_count': len(extras),
            'half_day_count': len(half_days_valid),
            'official_url': str(url).strip() if url else None,
            'source': str(entry.get('source') or '').strip() or None,
        }

    return {'ok': len(errors) == 0, 'errors': errors, 'warnings': warnings, 'calendars': cal_summaries}


def _clear_calendar_runtime_caches() -> None:
    try:
        get_xcals_calendar.cache_clear()
    except Exception:
        pass
    with _ALERT_LOCK:
        _LAST_DAILY_ALERT_DAY.clear()


def set_calendar_supplements_override(data: dict[str, Any] | None) -> None:
    """Install or clear an in-memory official calendar supplement override (for isolated tests)."""
    global _SUPPLEMENT_OVERRIDE
    with _SUPPLEMENT_LOCK:
        _SUPPLEMENT_OVERRIDE = data
    _clear_calendar_runtime_caches()


def _load_supplements() -> dict[str, CalendarSupplement]:
    global _SUPPLEMENT_FILE_CACHE, _LAST_VALID_SUPPLEMENTS
    with _SUPPLEMENT_LOCK:
        if _SUPPLEMENT_OVERRIDE is not None:
            return _parse_supplement_payload(_SUPPLEMENT_OVERRIDE)
        env_path = os.environ.get('MARKET_CALENDAR_SUPPLEMENT_PATH', '').strip()
        path = Path(env_path) if env_path else _DEFAULT_SUPPLEMENT_PATH
        path_key = str(path)
        try:
            st = path.stat()
            mtime_ns: int | None = int(st.st_mtime_ns)
        except OSError:
            _SUPPLEMENT_FILE_CACHE = (path_key, None, {})
            _LAST_VALID_SUPPLEMENTS = {}
            return {}
        if _SUPPLEMENT_FILE_CACHE is not None and _SUPPLEMENT_FILE_CACHE[0] == path_key and _SUPPLEMENT_FILE_CACHE[1] == mtime_ns:
            return _SUPPLEMENT_FILE_CACHE[2]  # type: ignore[return-value]
        try:
            raw = json.loads(path.read_text(encoding='utf-8-sig'))
            existing_ends = {k: v.coverage_end for k, v in _LAST_VALID_SUPPLEMENTS.items()}
            v_res = validate_calendar_supplements(raw, existing_end_by_cal=existing_ends)
            if not v_res['ok']:
                log.warning(
                    '[CALENDAR SUPPLEMENT] 校验未通过，继续沿用上一份有效配置：%s',
                    '; '.join(v_res['errors'][:3]),
                )
                return dict(_LAST_VALID_SUPPLEMENTS)
            parsed = _parse_supplement_payload(raw)
        except Exception as exc:
            # Never cache corrupted/anomalous supplement files; fall back to last valid snapshot!
            log.warning('[CALENDAR SUPPLEMENT] 解析失败，继续沿用上一份有效配置：%s', exc)
            return dict(_LAST_VALID_SUPPLEMENTS)
        changed = parsed != _LAST_VALID_SUPPLEMENTS
        _SUPPLEMENT_FILE_CACHE = (path_key, mtime_ns, parsed)
        _LAST_VALID_SUPPLEMENTS = dict(parsed)
    if changed:
        _clear_calendar_runtime_caches()
    return parsed


def get_calendar_coverage_info(cal_code: str) -> dict[str, Any]:
    """Return official `exchange_calendars` bounds + local official supplement extension for `cal_code`.

    Never raises if `xcals.get_calendar` fails on initialization; marks `calendar_error=True`
    without caching the failure so subsequent calls can retry and recover automatically.
    """
    supp = _load_supplements().get(cal_code)
    try:
        ex_cal = get_xcals_calendar(cal_code)
        xcals_first = ex_cal.first_session.date()
        xcals_last = ex_cal.last_session.date()
        effective_end = max(xcals_last, supp.coverage_end) if supp is not None else xcals_last
        return {
            'cal_code': cal_code,
            'xcals_first': xcals_first,
            'xcals_last': xcals_last,
            'supplement': supp,
            'effective_end': effective_end,
            'calendar_error': False,
        }
    except Exception:
        return {
            'cal_code': cal_code,
            'xcals_first': None,
            'xcals_last': None,
            'supplement': supp,
            'effective_end': supp.coverage_end if supp is not None else None,
            'calendar_error': True,
        }


def _make_cn_session_bounds(
    mkt: str,
    local_day: date,
    *,
    cal_code: str = 'XSHG',
    out_of_bounds: bool,
    degraded: bool,
    settlement_allowed: bool,
    source: str,
    half_day_times: tuple[str, str] | None = None,
) -> SessionBounds:
    if half_day_times is not None:
        oh, om = map(int, half_day_times[0].split(':'))
        ch, cm = map(int, half_day_times[1].split(':'))
        s_open = datetime(local_day.year, local_day.month, local_day.day, oh, om, tzinfo=BJ_TZ).astimezone(timezone.utc)
        s_close = datetime(local_day.year, local_day.month, local_day.day, ch, cm, tzinfo=BJ_TZ).astimezone(timezone.utc)
        b_start = None
        b_end = None
        is_half = True
    else:
        s_open = datetime(local_day.year, local_day.month, local_day.day, 9, 30, tzinfo=BJ_TZ).astimezone(timezone.utc)
        b_start = datetime(local_day.year, local_day.month, local_day.day, 11, 30, tzinfo=BJ_TZ).astimezone(timezone.utc)
        b_end = datetime(local_day.year, local_day.month, local_day.day, 13, 0, tzinfo=BJ_TZ).astimezone(timezone.utc)
        s_close = datetime(local_day.year, local_day.month, local_day.day, 15, 0, tzinfo=BJ_TZ).astimezone(timezone.utc)
        is_half = False
    return SessionBounds(
        market=mkt,
        cal_code=cal_code,
        local_day=local_day,
        open_utc=s_open,
        break_start_utc=b_start,
        break_end_utc=b_end,
        close_utc=s_close,
        auction_end_utc=s_close,
        is_half_day=is_half,
        calendar_out_of_bounds=out_of_bounds,
        calendar_degraded=degraded,
        settlement_allowed=settlement_allowed,
        source=source,
    )


_STANDARD_LOCAL_SESSIONS: dict[str, tuple[str, str | None, str | None, str]] = {
    'CN_SH': ('09:30', '11:30', '13:00', '15:00'),
    'CN_SZ': ('09:30', '11:30', '13:00', '15:00'),
    'HK': ('09:30', '12:00', '13:00', '16:00'),
    'US': ('09:30', None, None, '16:00'),
    'JP': ('09:00', '11:30', '12:30', '15:30'),
    'GB': ('08:00', None, None, '16:30'),
    'MY': ('09:00', '12:30', '14:30', '17:00'),
}


def _make_supplement_session_bounds(
    mkt: str,
    local_day: date,
    *,
    cal_code: str,
    tz_name: str,
    half_day_times: tuple[str, str] | None = None,
    ext_until: datetime | None = None,
) -> SessionBounds | None:
    if cal_code == 'XSHG' or mkt in {'CN_SH', 'CN_SZ'}:
        return _make_cn_session_bounds(
            mkt, local_day, cal_code=cal_code,
            out_of_bounds=False, degraded=False, settlement_allowed=True,
            source='official_supplement',
            half_day_times=half_day_times,
        )
    sched = _STANDARD_LOCAL_SESSIONS.get(mkt)
    if sched is None:
        return None
    ex_tz = ZoneInfo(tz_name)
    if half_day_times is not None:
        oh, om = map(int, half_day_times[0].split(':'))
        ch, cm = map(int, half_day_times[1].split(':'))
        s_open = datetime(local_day.year, local_day.month, local_day.day, oh, om, tzinfo=ex_tz).astimezone(timezone.utc)
        s_close = datetime(local_day.year, local_day.month, local_day.day, ch, cm, tzinfo=ex_tz).astimezone(timezone.utc)
        b_start = None
        b_end = None
        is_half = True
    else:
        oh, om = map(int, sched[0].split(':'))
        ch, cm = map(int, sched[3].split(':'))
        s_open = datetime(local_day.year, local_day.month, local_day.day, oh, om, tzinfo=ex_tz).astimezone(timezone.utc)
        s_close = datetime(local_day.year, local_day.month, local_day.day, ch, cm, tzinfo=ex_tz).astimezone(timezone.utc)
        b_start = (
            datetime(local_day.year, local_day.month, local_day.day, *map(int, sched[1].split(':')), tzinfo=ex_tz).astimezone(timezone.utc)
            if sched[1] else None
        )
        b_end = (
            datetime(local_day.year, local_day.month, local_day.day, *map(int, sched[2].split(':')), tzinfo=ex_tz).astimezone(timezone.utc)
            if sched[2] else None
        )
        is_half = False
    base_auc_min = CLOSING_AUCTION_BASE_MIN.get(mkt, 0)
    auction_end = s_close + timedelta(minutes=base_auc_min)
    max_ext_min = CLOSING_AUCTION_MAX_EXT_MIN.get(mkt)
    if max_ext_min is not None and ext_until is not None:
        ext_u = ext_until.astimezone(timezone.utc)
        cap_u = s_close + timedelta(minutes=max_ext_min)
        if ext_u > auction_end:
            auction_end = min(ext_u, cap_u)
    return SessionBounds(
        market=mkt,
        cal_code=cal_code,
        local_day=local_day,
        open_utc=s_open,
        break_start_utc=b_start,
        break_end_utc=b_end,
        close_utc=s_close,
        auction_end_utc=auction_end,
        is_half_day=is_half,
        calendar_out_of_bounds=False,
        calendar_degraded=False,
        settlement_allowed=True,
        source='official_supplement',
    )


def record_auction_extension_evidence(symbol: str, local_day: date, extended_until_utc: datetime) -> None:
    sym = (symbol or '').strip().upper()
    if not sym:
        return
    ext_u = extended_until_utc.astimezone(timezone.utc)
    with _EXTENSION_LOCK:
        prev = _EVIDENCED_AUCTION_EXTENSIONS.get((sym, local_day))
        if prev is None or ext_u > prev:
            _EVIDENCED_AUCTION_EXTENSIONS[(sym, local_day)] = ext_u


def get_recorded_auction_extension(symbol: str | None, local_day: date) -> datetime | None:
    if not symbol:
        return None
    sym = symbol.strip().upper()
    with _EXTENSION_LOCK:
        return _EVIDENCED_AUCTION_EXTENSIONS.get((sym, local_day))


def extract_auction_extension_evidence(
    meta: dict[str, Any] | None,
    mkt: str | None,
    ref_dt_utc: datetime,
) -> datetime | None:
    """Inspect Yahoo `meta` for genuine upstream evidence of LSE (`GB`) closing auction extension.

    Returns extended auction end UTC (capped at `close_utc + 15m`) ONLY when concrete evidence
    is present (`currentTradingPeriod.regular.end`, `tradingPeriods`, or `marketState == 'REGULAR'`
    inside `(close+5m, close+15m]`). Without evidence, returns None so post-close pollution is rejected.
    """
    m = (mkt or '').strip().upper()
    if m != 'GB' or not isinstance(meta, dict):
        return None
    tz_name = ALL_CALENDAR_MARKETS['GB'][1]
    local_day = ref_dt_utc.astimezone(ZoneInfo(tz_name)).date()
    base_bounds = get_session_bounds_utc('GB', local_day)
    if base_bounds is None:
        return None
    base_auction_end = base_bounds.auction_end_utc
    max_ext_end = base_bounds.close_utc + timedelta(minutes=CLOSING_AUCTION_MAX_EXT_MIN['GB'])

    candidates: list[datetime] = []
    ctp = meta.get('currentTradingPeriod')
    if isinstance(ctp, dict):
        reg = ctp.get('regular')
        if isinstance(reg, dict) and isinstance(reg.get('end'), (int, float)):
            end_dt = datetime.fromtimestamp(float(reg['end']), timezone.utc)
            if end_dt.astimezone(ZoneInfo(tz_name)).date() == local_day:
                candidates.append(end_dt)

    tps = meta.get('tradingPeriods')
    if isinstance(tps, dict):
        reg_list = tps.get('regular')
        if isinstance(reg_list, list):
            for grp in reg_list:
                items = grp if isinstance(grp, list) else [grp]
                for item in items:
                    if isinstance(item, dict) and isinstance(item.get('end'), (int, float)):
                        end_dt = datetime.fromtimestamp(float(item['end']), timezone.utc)
                        if end_dt.astimezone(ZoneInfo(tz_name)).date() == local_day:
                            candidates.append(end_dt)

    # Check explicit marketState == 'REGULAR' paired with regularMarketTime / ref_dt_utc on the SAME local_day
    if str(meta.get('marketState') or '').strip().upper() == 'REGULAR':
        rmt = meta.get('regularMarketTime')
        probe_dt = (
            datetime.fromtimestamp(float(rmt), timezone.utc)
            if isinstance(rmt, (int, float)) and rmt > 0
            else ref_dt_utc
        )
        if probe_dt.astimezone(ZoneInfo(tz_name)).date() == local_day and base_auction_end < probe_dt <= max_ext_end:
            candidates.append(probe_dt)

    valid = [c for c in candidates if base_auction_end < c <= max_ext_end]
    if not valid:
        return None
    return min(max(valid), max_ext_end)


def get_session_bounds_utc(
    mkt: str | None,
    local_day: date,
    *,
    auction_extension_until_utc: datetime | None = None,
    symbol: str | None = None,
) -> SessionBounds | None:
    """Return session bounds for `(mkt, local_day)`, or None on closed weekends/holidays/anomalies.

    Never caches unexpected calendar exceptions/anomalies.
    """
    m = (mkt or '').strip().upper()
    if m not in ALL_CALENDAR_MARKETS:
        return None
    cal_code, tz_name, _ = ALL_CALENDAR_MARKETS[m]
    ex_tz = ZoneInfo(tz_name)
    cov = get_calendar_coverage_info(cal_code)
    xcals_first: date | None = cov['xcals_first']
    xcals_last: date | None = cov['xcals_last']
    supp: CalendarSupplement | None = cov['supplement']

    ext_until = auction_extension_until_utc
    if ext_until is None and symbol:
        ext_until = get_recorded_auction_extension(symbol, local_day)
    if ext_until is not None and ext_until.astimezone(ex_tz).date() != local_day:
        # Never bleed one trading day's auction extension onto another local date
        ext_until = None

    if cov.get('calendar_error') or xcals_first is None or xcals_last is None:
        if supp is not None and supp.covers(local_day):
            if not supp.is_session(local_day):
                return None
            return _make_supplement_session_bounds(
                m, local_day, cal_code=cal_code, tz_name=tz_name,
                half_day_times=supp.half_days.get(local_day),
                ext_until=ext_until,
            )
        return None

    if xcals_first <= local_day <= xcals_last:
        # Verified official supplement takes authoritative precedence inside its covered window
        if supp is not None and supp.covers(local_day):
            if not supp.is_session(local_day):
                return None
            if local_day in supp.half_days or local_day in supp.extra_sessions:
                return _make_supplement_session_bounds(
                    m, local_day, cal_code=cal_code, tz_name=tz_name,
                    half_day_times=supp.half_days.get(local_day),
                    ext_until=ext_until,
                )
        try:
            ex_cal = get_xcals_calendar(cal_code)
            d_iso = local_day.isoformat()
            if not ex_cal.is_session(d_iso):
                if supp is not None and supp.covers(local_day) and supp.is_session(local_day):
                    return _make_supplement_session_bounds(
                        m, local_day, cal_code=cal_code, tz_name=tz_name,
                        half_day_times=supp.half_days.get(local_day),
                        ext_until=ext_until,
                    )
                return None
            s_ts = pd.Timestamp(d_iso)
            s_open = ex_cal.session_open(s_ts).to_pydatetime().astimezone(timezone.utc)
            s_close = ex_cal.session_close(s_ts).to_pydatetime().astimezone(timezone.utc)
            b_start_raw = ex_cal.session_break_start(s_ts)
            b_end_raw = ex_cal.session_break_end(s_ts)
            b_start = None if pd.isna(b_start_raw) else b_start_raw.to_pydatetime().astimezone(timezone.utc)
            b_end = None if pd.isna(b_end_raw) else b_end_raw.to_pydatetime().astimezone(timezone.utc)
            base_auc_min = CLOSING_AUCTION_BASE_MIN.get(m, 0)
            auction_end = s_close + timedelta(minutes=base_auc_min)
            max_ext_min = CLOSING_AUCTION_MAX_EXT_MIN.get(m)
            if max_ext_min is not None and ext_until is not None:
                ext_u = ext_until.astimezone(timezone.utc)
                cap_u = s_close + timedelta(minutes=max_ext_min)
                if ext_u > auction_end:
                    auction_end = min(ext_u, cap_u)
            # Detect half-day (no lunch break on HK, or unusually short session on HK/GB/US)
            is_half = False
            if m == 'HK' and b_start is None:
                is_half = True
            elif (s_close - s_open) <= timedelta(hours=5, minutes=30) and m in {'US', 'GB'}:
                is_half = True
            return SessionBounds(
                market=m,
                cal_code=cal_code,
                local_day=local_day,
                open_utc=s_open,
                break_start_utc=b_start,
                break_end_utc=b_end,
                close_utc=s_close,
                auction_end_utc=auction_end,
                is_half_day=is_half,
                calendar_out_of_bounds=False,
                calendar_degraded=False,
                settlement_allowed=True,
                source='exchange_calendars',
            )
        except Exception:
            return None

    # Out of `exchange_calendars` bounds
    if local_day > xcals_last:
        # 1. Check official local supplement first
        if supp is not None and supp.covers(local_day):
            if not supp.is_session(local_day):
                return None
            bounds = _make_supplement_session_bounds(
                m, local_day, cal_code=cal_code, tz_name=tz_name,
                half_day_times=supp.half_days.get(local_day),
                ext_until=ext_until,
            )
            if bounds is not None:
                return bounds

        # 2. Weekend -> unambiguously closed (not a trading anomaly)
        if local_day.weekday() >= 5:
            return None

        # 3. Weekday out of bounds without official supplement:
        #    For CN (`XSHG`: CN_SH / CN_SZ), degrade to standard沪深 hours & forbid official settlement!
        if m in CN_MARKETS or cal_code == 'XSHG':
            return _make_cn_session_bounds(
                m, local_day, cal_code=cal_code,
                out_of_bounds=True, degraded=True, settlement_allowed=False,
                source='weekday_degraded_fallback',
            )

    return None


def is_trading_day_detailed(mkt: str | None, d: date) -> dict[str, Any]:
    """Return `{is_trading_day, calendar_out_of_bounds, calendar_degraded, settlement_allowed, is_anomaly, source}`."""
    m = (mkt or '').strip().upper()
    if m == 'CRYPTO':
        return {
            'is_trading_day': True,
            'calendar_out_of_bounds': False,
            'calendar_degraded': False,
            'settlement_allowed': True,
            'is_anomaly': False,
            'source': '24x7',
        }
    if m in {'FX', 'FUTURES'}:
        is_td = d.weekday() < 5
        return {
            'is_trading_day': is_td,
            'calendar_out_of_bounds': False,
            'calendar_degraded': False,
            'settlement_allowed': True,
            'is_anomaly': False,
            'source': 'weekday_continuous',
        }
    if m == 'FUND_CN':
        m = 'CN_SH'
    if m not in ALL_CALENDAR_MARKETS:
        return {
            'is_trading_day': d.weekday() < 5,
            'calendar_out_of_bounds': False,
            'calendar_degraded': False,
            'settlement_allowed': True,
            'is_anomaly': False,
            'source': 'weekday_generic',
        }
    cal_code = ALL_CALENDAR_MARKETS[m][0]
    cov = get_calendar_coverage_info(cal_code)
    xcals_first: date | None = cov['xcals_first']
    xcals_last: date | None = cov['xcals_last']
    supp: CalendarSupplement | None = cov['supplement']

    if cov.get('calendar_error') or xcals_first is None or xcals_last is None:
        if supp is not None and supp.covers(d):
            return {
                'is_trading_day': supp.is_session(d),
                'calendar_out_of_bounds': False,
                'calendar_degraded': False,
                'settlement_allowed': True,
                'is_anomaly': False,
                'source': 'official_supplement',
            }
        return {
            'is_trading_day': False,
            'calendar_out_of_bounds': True,
            'calendar_degraded': True,
            'settlement_allowed': False,
            'is_anomaly': True,
            'source': 'calendar_init_error',
        }

    if xcals_first <= d <= xcals_last:
        if supp is not None and supp.covers(d):
            try:
                xcals_sess = bool(get_xcals_calendar(cal_code).is_session(d.isoformat()))
            except Exception:
                xcals_sess = supp.is_session(d)
            supp_sess = supp.is_session(d)
            return {
                'is_trading_day': supp_sess,
                'calendar_out_of_bounds': False,
                'calendar_degraded': False,
                'settlement_allowed': True,
                'is_anomaly': False,
                'source': 'official_supplement' if supp_sess != xcals_sess else 'exchange_calendars',
            }
        try:
            is_sess = bool(get_xcals_calendar(cal_code).is_session(d.isoformat()))
            return {
                'is_trading_day': is_sess,
                'calendar_out_of_bounds': False,
                'calendar_degraded': False,
                'settlement_allowed': True,
                'is_anomaly': False,
                'source': 'exchange_calendars',
            }
        except Exception:
            return {
                'is_trading_day': False,
                'calendar_out_of_bounds': True,
                'calendar_degraded': True,
                'settlement_allowed': False,
                'is_anomaly': True,
                'source': 'calendar_error',
            }

    if d > xcals_last:
        if supp is not None and supp.covers(d):
            return {
                'is_trading_day': supp.is_session(d),
                'calendar_out_of_bounds': False,
                'calendar_degraded': False,
                'settlement_allowed': True,
                'is_anomaly': False,
                'source': 'official_supplement',
            }
        if d.weekday() >= 5:
            return {
                'is_trading_day': False,
                'calendar_out_of_bounds': True,
                'calendar_degraded': False,
                'settlement_allowed': True,
                'is_anomaly': False,
                'source': 'out_of_bounds_weekend_closed',
            }
        if m in CN_MARKETS or cal_code == 'XSHG':
            return {
                'is_trading_day': True,
                'calendar_out_of_bounds': True,
                'calendar_degraded': True,
                'settlement_allowed': False,
                'is_anomaly': False,
                'source': 'weekday_degraded_fallback',
            }
        return {
            'is_trading_day': False,
            'calendar_out_of_bounds': True,
            'calendar_degraded': True,
            'settlement_allowed': False,
            'is_anomaly': True,
            'source': 'out_of_bounds_anomaly',
        }

    return {
        'is_trading_day': d.weekday() < 5,
        'calendar_out_of_bounds': True,
        'calendar_degraded': True,
        'settlement_allowed': False,
        'is_anomaly': True,
        'source': 'before_calendar_start',
    }


def is_trading_day(mkt: str | None, d: date) -> bool:
    return bool(is_trading_day_detailed(mkt, d)['is_trading_day'])


def _continuous_fx_or_futures_open(mkt: str, dt_utc: datetime) -> bool:
    """Sun 17:00 America/New_York .. Fri 17:05 (FX) / 17:15 (FUTURES) America/New_York."""
    ny = dt_utc.astimezone(NY_TZ)
    wd = ny.weekday()  # Mon=0 .. Sun=6
    hm = ny.hour * 60 + ny.minute
    close_grace_min = 17 * 60 + (5 if mkt == 'FX' else 15)
    if wd == 5:  # Saturday NY
        return False
    if wd == 6:  # Sunday NY
        return hm >= 17 * 60
    if wd == 4:  # Friday NY
        return hm <= close_grace_min
    return True


def _find_prev_session_bounds(mkt: str, ref_local_day: date, *, max_lookback: int = 20, symbol: str | None = None) -> SessionBounds | None:
    for offset in range(1, max_lookback + 1):
        d = ref_local_day - timedelta(days=offset)
        b = get_session_bounds_utc(mkt, d, symbol=symbol)
        if b is not None:
            return b
    return None


def _find_next_session_bounds(mkt: str, ref_local_day: date, *, max_lookahead: int = 20, symbol: str | None = None) -> SessionBounds | None:
    for offset in range(1, max_lookahead + 1):
        d = ref_local_day + timedelta(days=offset)
        b = get_session_bounds_utc(mkt, d, symbol=symbol)
        if b is not None:
            return b
    return None


def get_session_info(
    mkt: str | None,
    now_utc: datetime,
    *,
    symbol: str | None = None,
    auction_extension_until_utc: datetime | None = None,
) -> dict[str, Any]:
    """Return authoritative exchange open/auction/closed/degraded state at `now_utc`."""
    u = now_utc.astimezone(timezone.utc)
    m = (mkt or '').strip().upper()
    if not m or m == 'INDEX':
        return {
            'market': m or None,
            'is_open': True,
            'is_polling_open': True,
            'in_closing_auction': False,
            'has_closing_auction': False,
            'session_phase': 'unclassified',
            'last_trading_min_utc': None,
            'session_close_utc': None,
            'session_end_utc': None,
            'auction_end_utc': None,
            'next_open_utc': u + timedelta(seconds=60),
            'calendar_out_of_bounds': False,
            'calendar_degraded': False,
            'settlement_allowed': True,
            'is_anomaly': False,
        }
    if m == 'CRYPTO':
        return {
            'market': 'CRYPTO',
            'is_open': True,
            'is_polling_open': True,
            'in_closing_auction': False,
            'has_closing_auction': False,
            'session_phase': '24h',
            'last_trading_min_utc': None,
            'session_close_utc': None,
            'session_end_utc': None,
            'auction_end_utc': None,
            'next_open_utc': u + timedelta(seconds=30),
            'calendar_out_of_bounds': False,
            'calendar_degraded': False,
            'settlement_allowed': True,
            'is_anomaly': False,
        }
    if m in {'FX', 'FUTURES'}:
        is_op = _continuous_fx_or_futures_open(m, u)
        return {
            'market': m,
            'is_open': is_op,
            'is_polling_open': is_op,
            'in_closing_auction': False,
            'has_closing_auction': False,
            'session_phase': 'open' if is_op else 'closed_weekend',
            'last_trading_min_utc': None,
            'session_close_utc': None,
            'session_end_utc': None,
            'auction_end_utc': None,
            'next_open_utc': u + timedelta(seconds=60) if is_op else u + timedelta(minutes=15),
            'calendar_out_of_bounds': False,
            'calendar_degraded': False,
            'settlement_allowed': True,
            'is_anomaly': False,
        }

    if m == 'FUND_CN':
        m = 'CN_SH'
    if m not in ALL_CALENDAR_MARKETS:
        return {
            'market': m,
            'is_open': True,
            'is_polling_open': True,
            'in_closing_auction': False,
            'has_closing_auction': False,
            'session_phase': 'unknown',
            'last_trading_min_utc': None,
            'session_close_utc': None,
            'session_end_utc': None,
            'auction_end_utc': None,
            'next_open_utc': u + timedelta(seconds=60),
            'calendar_out_of_bounds': False,
            'calendar_degraded': False,
            'settlement_allowed': True,
            'is_anomaly': False,
        }

    tz_name = ALL_CALENDAR_MARKETS[m][1]
    ex_tz = ZoneInfo(tz_name)
    local_dt = u.astimezone(ex_tz)
    local_day = local_dt.date()
    day_info = is_trading_day_detailed(m, local_day)
    has_auc_market = m in CLOSING_AUCTION_BASE_MIN

    if day_info['is_anomaly']:
        return {
            'market': m,
            'is_open': False,
            'is_polling_open': False,
            'in_closing_auction': False,
            'has_closing_auction': has_auc_market,
            'session_phase': 'out_of_bounds_anomaly',
            'last_trading_min_utc': None,
            'session_close_utc': None,
            'session_end_utc': None,
            'auction_end_utc': None,
            'next_open_utc': None,
            'calendar_out_of_bounds': True,
            'calendar_degraded': True,
            'settlement_allowed': False,
            'is_anomaly': True,
        }

    bounds = get_session_bounds_utc(
        m,
        local_day,
        auction_extension_until_utc=auction_extension_until_utc,
        symbol=symbol,
    )
    min_u = u.replace(second=0, microsecond=0)

    if bounds is not None:
        # 1. Morning / continuous open: [open_utc, break_start_utc) or [open_utc, close_utc)
        first_end = bounds.break_start_utc or bounds.close_utc
        if bounds.open_utc <= min_u < first_end:
            return {
                'market': m,
                'is_open': True,
                'is_polling_open': True,
                'in_closing_auction': False,
                'has_closing_auction': has_auc_market,
                'session_phase': 'open',
                'last_trading_min_utc': min_u,
                'session_close_utc': bounds.close_utc,
                'session_end_utc': bounds.auction_end_utc,
                'auction_end_utc': bounds.auction_end_utc,
                'next_open_utc': min_u + timedelta(minutes=1),
                'calendar_out_of_bounds': bounds.calendar_out_of_bounds,
                'calendar_degraded': bounds.calendar_degraded,
                'settlement_allowed': bounds.settlement_allowed,
                'is_anomaly': False,
            }

        # 2. Lunch break: [break_start_utc, break_end_utc)
        if bounds.break_start_utc is not None and bounds.break_end_utc is not None:
            if bounds.break_start_utc <= min_u < bounds.break_end_utc:
                return {
                    'market': m,
                    'is_open': False,
                    'is_polling_open': False,
                    'in_closing_auction': False,
                    'has_closing_auction': has_auc_market,
                    'session_phase': 'lunch',
                    'last_trading_min_utc': bounds.break_start_utc - timedelta(minutes=1),
                    'session_close_utc': bounds.break_start_utc,
                    'session_end_utc': bounds.break_start_utc,
                    'auction_end_utc': bounds.break_start_utc,
                    'next_open_utc': bounds.break_end_utc,
                    'calendar_out_of_bounds': bounds.calendar_out_of_bounds,
                    'calendar_degraded': bounds.calendar_degraded,
                    'settlement_allowed': bounds.settlement_allowed,
                    'is_anomaly': False,
                }
            # 3. Afternoon continuous open: [break_end_utc, close_utc)
            if bounds.break_end_utc <= min_u < bounds.close_utc:
                return {
                    'market': m,
                    'is_open': True,
                    'is_polling_open': True,
                    'in_closing_auction': False,
                    'has_closing_auction': has_auc_market,
                    'session_phase': 'open',
                    'last_trading_min_utc': min_u,
                    'session_close_utc': bounds.close_utc,
                    'session_end_utc': bounds.auction_end_utc,
                    'auction_end_utc': bounds.auction_end_utc,
                    'next_open_utc': min_u + timedelta(minutes=1),
                    'calendar_out_of_bounds': bounds.calendar_out_of_bounds,
                    'calendar_degraded': bounds.calendar_degraded,
                    'settlement_allowed': bounds.settlement_allowed,
                    'is_anomaly': False,
                }

        # 4. Closing auction window: [close_utc, auction_end_utc) when auction_end_utc > close_utc
        if bounds.auction_end_utc > bounds.close_utc and bounds.close_utc <= u < bounds.auction_end_utc:
            return {
                'market': m,
                'is_open': True,
                'is_polling_open': True,
                'in_closing_auction': True,
                'has_closing_auction': True,
                'session_phase': 'closing_auction',
                'last_trading_min_utc': min_u,
                'session_close_utc': bounds.close_utc,
                'session_end_utc': bounds.auction_end_utc,
                'auction_end_utc': bounds.auction_end_utc,
                'next_open_utc': min_u + timedelta(minutes=1),
                'calendar_out_of_bounds': bounds.calendar_out_of_bounds,
                'calendar_degraded': bounds.calendar_degraded,
                'settlement_allowed': bounds.settlement_allowed,
                'is_anomaly': False,
            }

        # 5. Pre-open on a trading day: u < open_utc
        if min_u < bounds.open_utc:
            prev_b = _find_prev_session_bounds(m, local_day, symbol=symbol)
            return {
                'market': m,
                'is_open': False,
                'is_polling_open': False,
                'in_closing_auction': False,
                'has_closing_auction': has_auc_market,
                'session_phase': 'pre_open',
                'last_trading_min_utc': (prev_b.close_utc - timedelta(minutes=1)) if prev_b else None,
                'session_close_utc': prev_b.close_utc if prev_b else None,
                'session_end_utc': prev_b.auction_end_utc if prev_b else None,
                'auction_end_utc': prev_b.auction_end_utc if prev_b else None,
                'next_open_utc': bounds.open_utc,
                'calendar_out_of_bounds': bounds.calendar_out_of_bounds,
                'calendar_degraded': bounds.calendar_degraded,
                'settlement_allowed': bounds.settlement_allowed,
                'is_anomaly': False,
            }

        # 6. Post-close on a trading day: u >= auction_end_utc
        next_b = _find_next_session_bounds(m, local_day, symbol=symbol)
        return {
            'market': m,
            'is_open': False,
            'is_polling_open': False,
            'in_closing_auction': False,
            'has_closing_auction': has_auc_market,
            'session_phase': 'closed',
            'last_trading_min_utc': bounds.close_utc - timedelta(minutes=1),
            'session_close_utc': bounds.close_utc,
            'session_end_utc': bounds.auction_end_utc,
            'auction_end_utc': bounds.auction_end_utc,
            'next_open_utc': next_b.open_utc if next_b else None,
            'calendar_out_of_bounds': bounds.calendar_out_of_bounds,
            'calendar_degraded': bounds.calendar_degraded,
            'settlement_allowed': bounds.settlement_allowed,
            'is_anomaly': False,
        }

    # Weekend or holiday (bounds is None)
    prev_b = _find_prev_session_bounds(m, local_day, symbol=symbol)
    next_b = _find_next_session_bounds(m, local_day, symbol=symbol)
    return {
        'market': m,
        'is_open': False,
        'is_polling_open': False,
        'in_closing_auction': False,
        'has_closing_auction': has_auc_market,
        'session_phase': 'closed_weekend' if local_day.weekday() >= 5 else 'closed_holiday',
        'last_trading_min_utc': (prev_b.close_utc - timedelta(minutes=1)) if prev_b else None,
        'session_close_utc': prev_b.close_utc if prev_b else None,
        'session_end_utc': prev_b.auction_end_utc if prev_b else None,
        'auction_end_utc': prev_b.auction_end_utc if prev_b else None,
        'next_open_utc': next_b.open_utc if next_b else None,
        'calendar_out_of_bounds': bool(day_info['calendar_out_of_bounds']),
        'calendar_degraded': bool(day_info['calendar_degraded']),
        'settlement_allowed': bool(day_info['settlement_allowed']),
        'is_anomaly': False,
    }


def is_market_open(mkt: str | None, stamp: datetime | None = None, *, symbol: str | None = None) -> bool:
    return bool(get_session_info(mkt, stamp or now(), symbol=symbol)['is_open'])


def previous_close_utc(mkt: str | None, stamp: datetime | None = None, *, symbol: str | None = None) -> datetime | None:
    info = get_session_info(mkt, stamp or now(), symbol=symbol)
    return info.get('session_end_utc') or info.get('session_close_utc')


def describe_market_state(
    *,
    asset_type: str | None,
    market: str | None,
    symbol: str | None = None,
    stamp: datetime | None = None,
) -> str:
    """Human-readable Chinese market state label compatible with existing API contracts."""
    u = (stamp or now()).astimezone(timezone.utc)
    kind = (asset_type or '').strip().lower()
    if kind == 'crypto' or (market or '').strip().upper() == 'CRYPTO':
        return '全天交易'
    if kind == 'fund' and (market or '').strip().upper() in {'', 'FUND_CN'}:
        return '日终净值 · 等待基金公司公布'
    m = (market or '').strip().upper()
    if not m or (m not in ALL_CALENDAR_MARKETS and m not in CONTINUOUS_MARKETS):
        return '待配置市场'
    info = get_session_info(m, u, symbol=symbol)
    if info['is_anomaly']:
        return '交易日历超出覆盖范围'
    if info['calendar_degraded']:
        if info['is_open']:
            return '交易中（日历越界降级）'
        return '休市 / 午间休市（日历越界降级）'
    if info['is_open']:
        return '交易中'
    if info['calendar_out_of_bounds'] and info['session_phase'] == 'closed_weekend':
        return '休市 / 周末休市（日历越界）'
    return '休市 / 午间休市'


def next_poll_time(
    *,
    asset_type: str | None,
    market: str | None,
    symbol: str | None = None,
    stamp: datetime | None = None,
) -> datetime:
    """Compute next poll wake timestamp across crypto, CN fund, continuous, closing auction, & degraded sessions."""
    u = (stamp or now()).astimezone(timezone.utc)
    kind = (asset_type or '').strip().lower()
    m = (market or '').strip().upper()
    if kind == 'crypto' or m == 'CRYPTO':
        return u + timedelta(seconds=30)
    if kind == 'fund' or m == 'FUND_CN':
        local = u.astimezone(BJ_TZ)
        return u + timedelta(minutes=60 if local.hour >= 16 or local.hour < 2 else 360)

    info = get_session_info(m, u, symbol=symbol)
    if info['is_open']:
        return u + timedelta(seconds=60)
    if info.get('session_phase') == 'lunch' and info.get('next_open_utc') is not None:
        return info['next_open_utc']
    close = info.get('session_end_utc') or info.get('session_close_utc')
    if close is not None and (u - close) < timedelta(minutes=45):
        return u + timedelta(minutes=5)
    nxt = info.get('next_open_utc')
    if nxt is not None:
        return nxt
    return u + timedelta(minutes=15)


def clamp_bar_end_utc(
    dt_utc: datetime,
    *,
    mkt: str | None,
    interval_sec: int = 300,
    is_tick: bool = False,
    auction_extension_until_utc: datetime | None = None,
    symbol: str | None = None,
    now_utc: datetime | None = None,
) -> datetime | None:
    """Filter & clamp a Yahoo bar or live spot tick strictly by market session/auction rules.

    - Preserves original timestamps inside closing auctions `(close_utc, auction_end_utc]` so
      auction closes are never clamped back to continuous close and beat pre-auction bars.
    - Strictly rejects pre-market, lunch-break, closed-day, future, and post-auction prints.
    - Never crops `CRYPTO` (`BTC-USD`), `FX` (`=X`), or `FUTURES` (`=F`) to US equity 09:30-16:00 ET.
    - Allows CN weekday degraded hours (`CN_SH`/`CN_SZ`) when `XSHG` is out of bounds.
    """
    u = dt_utc.astimezone(timezone.utc)
    if now_utc is not None and u > now_utc.astimezone(timezone.utc) + timedelta(seconds=60):
        return None

    m = (mkt or '').strip().upper()
    nominal_end = u if (is_tick or interval_sec <= 0) else (u + timedelta(seconds=interval_sec) - timedelta(microseconds=1))

    if m == 'CRYPTO':
        return nominal_end
    if m in {'FX', 'FUTURES'}:
        return nominal_end if _continuous_fx_or_futures_open(m, u) else None
    if not m or m == 'INDEX' or m not in ALL_CALENDAR_MARKETS:
        return nominal_end

    tz_name = ALL_CALENDAR_MARKETS[m][1]
    local_day = u.astimezone(ZoneInfo(tz_name)).date()
    bounds = get_session_bounds_utc(
        m,
        local_day,
        auction_extension_until_utc=auction_extension_until_utc,
        symbol=symbol,
    )
    if bounds is None:
        return None

    s_open = bounds.open_utc
    b_start = bounds.break_start_utc
    b_end = bounds.break_end_utc
    s_close = bounds.close_utc
    auction_end = bounds.auction_end_utc

    if b_start is not None and b_end is not None:
        if s_open <= u < b_start:
            return min(nominal_end, b_start)
        if b_start <= u <= b_start + timedelta(seconds=60):
            return b_start
        if b_start < u < b_end:
            return None
        if b_end <= u < s_close:
            return min(nominal_end, s_close)
    else:
        if s_open <= u < s_close:
            return min(nominal_end, s_close)

    # Closing & Closing Auction: strictly admit ONLY continuous close (+60s) and genuine auction execution windows,
    # NEVER the whole post-close interval (rejects 16:03 HK and 16:32 London post-close ticks!).
    if u >= s_close:
        if m == 'HK':
            if s_close <= u <= s_close + timedelta(seconds=60):
                return s_close
            if s_close + timedelta(minutes=8) <= u <= s_close + timedelta(minutes=10):
                return u
            return None
        if m == 'GB':
            if s_close <= u <= s_close + timedelta(seconds=60):
                return s_close
            base_auc = s_close + timedelta(minutes=5)
            if auction_end > base_auc:
                if base_auc <= u <= auction_end:
                    return u
                return None
            if base_auc <= u < base_auc + timedelta(minutes=1):
                return u
            return None
        if s_close <= u <= s_close + timedelta(seconds=60):
            return s_close
        return None

    return None


def filter_fast_tick(
    symbol: str,
    dt_utc: datetime,
    price: Any,
    *,
    mkt: str | None = None,
    interval_sec: int = 0,
    is_tick: bool = True,
    auction_extension_until_utc: datetime | None = None,
    now_utc: datetime | None = None,
) -> datetime | None:
    """Validate fast-quote price & timestamp; returns filtered UTC timestamp or None if rejected."""
    try:
        px = float(price)
        if not (px > 0):
            return None
    except Exception:
        return None
    ref_now = (now_utc or now()).astimezone(timezone.utc)
    eff_mkt = mkt or infer_market(symbol)
    filtered = clamp_bar_end_utc(
        dt_utc,
        mkt=eff_mkt,
        interval_sec=interval_sec,
        is_tick=is_tick,
        auction_extension_until_utc=auction_extension_until_utc,
        symbol=symbol,
        now_utc=ref_now,
    )
    if filtered is None:
        return None
    return min(filtered, ref_now)


def had_trading_minutes_on_day_so_far(mkt: str | None, target_day: date, ref_now_utc: datetime) -> bool:
    """Return True if `mkt` had ANY active trading minute inside Beijing `target_day` up to `ref_now_utc`."""
    m = (mkt or '').strip().upper()
    if not m or m == 'CRYPTO':
        return True
    day_start_utc = datetime(target_day.year, target_day.month, target_day.day, 0, 0, 0, tzinfo=BJ_TZ).astimezone(timezone.utc)
    day_end_utc = day_start_utc + timedelta(days=1)
    end_utc = min(ref_now_utc.astimezone(timezone.utc), day_end_utc)
    if end_utc <= day_start_utc:
        return False

    if m in {'FX', 'FUTURES'}:
        cur = day_start_utc
        while cur < end_utc:
            if _continuous_fx_or_futures_open(m, cur):
                return True
            cur += timedelta(minutes=15)
        return False

    if m == 'FUND_CN':
        m = 'CN_SH'
    if m not in ALL_CALENDAR_MARKETS:
        return True

    tz_name = ALL_CALENDAR_MARKETS[m][1]
    ex_tz = ZoneInfo(tz_name)
    lo_local = day_start_utc.astimezone(ex_tz).date()
    hi_local = (end_utc - timedelta(seconds=1)).astimezone(ex_tz).date()
    check_days = {lo_local - timedelta(days=1), lo_local, hi_local}
    for d_loc in sorted(check_days):
        b = get_session_bounds_utc(m, d_loc)
        if b is None:
            continue
        segs = (
            [(b.open_utc, b.break_start_utc), (b.break_end_utc, b.auction_end_utc)]
            if (b.break_start_utc is not None and b.break_end_utc is not None)
            else [(b.open_utc, b.auction_end_utc)]
        )
        for seg_s, seg_e in segs:
            if min(end_utc, seg_e) > max(day_start_utc, seg_s):
                return True
    return False


def active_windows_for_day(target_day: date, active_markets: Iterable[str]) -> list[tuple[int, int]]:
    """Return merged active trading windows [start_ts, end_ts] within Beijing `target_day`."""
    day_start = datetime(target_day.year, target_day.month, target_day.day, 0, 0, 0, tzinfo=BJ_TZ)
    day_end = day_start + timedelta(days=1)
    d_lo = int(day_start.timestamp())
    d_hi = int(day_end.timestamp())
    day_start_utc = day_start.astimezone(timezone.utc)
    day_end_utc = day_end.astimezone(timezone.utc)

    raw: list[tuple[int, int]] = []
    for raw_m in active_markets:
        m = (raw_m or '').strip().upper()
        if not m:
            continue
        if m == 'CRYPTO':
            raw.append((d_lo, d_hi))
            continue
        if m in {'FX', 'FUTURES'}:
            cur = day_start_utc
            while cur < day_end_utc:
                nxt = min(cur + timedelta(minutes=15), day_end_utc)
                if _continuous_fx_or_futures_open(m, cur):
                    raw.append((int(cur.timestamp()), int(nxt.timestamp())))
                cur = nxt
            continue
        eff_m = 'CN_SH' if m == 'CN' else m
        if eff_m not in ALL_CALENDAR_MARKETS:
            continue
        tz_name = ALL_CALENDAR_MARKETS[eff_m][1]
        ex_tz = ZoneInfo(tz_name)
        d_a = day_start_utc.astimezone(ex_tz).date()
        d_b = (day_end_utc - timedelta(seconds=1)).astimezone(ex_tz).date()
        for loc_d in {d_a - timedelta(days=1), d_a, d_b}:
            b = get_session_bounds_utc(eff_m, loc_d)
            if b is None:
                continue
            segs = (
                [(b.open_utc, b.break_start_utc), (b.break_end_utc, b.auction_end_utc)]
                if (b.break_start_utc is not None and b.break_end_utc is not None)
                else [(b.open_utc, b.auction_end_utc)]
            )
            for s_u, e_u in segs:
                lo = max(d_lo, int(s_u.timestamp()))
                hi = min(d_hi, int(e_u.timestamp()))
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


def get_calendar_coverage_alerts(
    as_of_date: date | None = None,
    *,
    calendars: Iterable[str] = CORE_TRACKED_CALENDARS,
) -> list[dict[str, Any]]:
    """Return 90-day / 30-day / expired coverage alerts across all tracked exchange calendars."""
    ref_day = as_of_date or now().astimezone(BJ_TZ).date()
    alerts: list[dict[str, Any]] = []
    seen_cals: set[str] = set()
    for cal_raw in calendars:
        cal_code = str(cal_raw or '').strip().upper()
        if not cal_code or cal_code in seen_cals:
            continue
        seen_cals.add(cal_code)
        cov = get_calendar_coverage_info(cal_code)
        cal_markets = list(CALENDAR_TO_MARKETS.get(cal_code, []))
        cal_label = CALENDAR_DISPLAY_LABELS.get(cal_code, cal_code)
        if cov.get('calendar_error') or cov.get('effective_end') is None:
            alerts.append({
                'calendar': cal_code,
                'markets': cal_markets,
                'coverage_end': None,
                'xcals_coverage_end': None,
                'has_official_supplement': cov.get('supplement') is not None,
                'days_remaining': None,
                'tier': 'calendar_error',
                'severity': 'critical',
                'degraded': True,
                'settlement_allowed': False,
                'is_anomaly': True,
                'message': f'交易日历 {cal_code} 初始化异常，已标记异常并禁止正式结算（可自动重试恢复）。',
            })
            continue
        effective_end: date = cov['effective_end']
        days_remaining = (effective_end - ref_day).days
        if days_remaining > 90:
            continue
        cov_cn = f'{effective_end.year}年{effective_end.month}月{effective_end.day}日'
        if days_remaining < 0:
            tier = 'expired'
            severity = 'critical'
            title = f'{cal_label}交易日历暂未确认'
            msg = (
                f'{cal_label}交易日历暂未确认：当前使用参考交易时段进行估值，'
                f'相关日期的正式收益结算暂缓。日历更新后将自动重新核算。'
            )
        elif days_remaining <= 7:
            tier = 'urgent'
            severity = 'urgent'
            title = f'{cal_label}交易日历即将到期'
            msg = (
                f'当前日历覆盖至{cov_cn}（剩余 {days_remaining} 天）。'
                f'系统将继续检查更新，现有行情及收益计算正常。'
            )
        elif days_remaining <= 30:
            tier = 'reminder'
            severity = 'warning'
            title = f'{cal_label}交易日历即将到期'
            msg = (
                f'当前日历覆盖至{cov_cn}。'
                f'系统将继续检查更新，现有行情及收益计算正常。'
            )
        else:
            tier = 'maintenance'
            severity = 'info'
            title = f'{cal_label}交易日历维护信息'
            msg = (
                f'当前日历覆盖至{cov_cn}（剩余 {days_remaining} 天），'
                f'系统将持续关注官方公告更新。'
            )
        alerts.append({
            'calendar': cal_code,
            'markets': cal_markets,
            'coverage_end': effective_end.isoformat(),
            'xcals_coverage_end': cov['xcals_last'].isoformat(),
            'has_official_supplement': cov['supplement'] is not None,
            'official_url': cov['supplement'].official_url if cov.get('supplement') is not None else None,
            'days_remaining': days_remaining,
            'tier': tier,
            'severity': severity,
            'title': title,
            'collapsible': tier in {'maintenance', 'reminder'},
            'degraded': days_remaining < 0,
            'settlement_allowed': days_remaining >= 0,
            'message': msg,
        })
    return alerts


STALE_QUOTE_THRESHOLD_SEC = 300  # 5 minutes during active CN session -> freeze last trusted value & warn


def is_cn_lunch_break(dt_bj: datetime) -> bool:
    """Return True when `dt_bj` falls inside the CN A-share midday break (11:30-13:00 BJ) on a trading day."""
    if not is_trading_day('CN_SH', dt_bj.date()):
        return False
    hm = dt_bj.hour * 60 + dt_bj.minute
    return 11 * 60 + 30 < hm < 13 * 60


def cn_trading_elapsed_sec(quote_dt_bj: datetime, sampled_dt_bj: datetime) -> int:
    """Active CN A-share trading seconds elapsed between `quote_dt_bj` and `sampled_dt_bj` (excludes lunch break)."""
    q_bj = quote_dt_bj.astimezone(BJ_TZ)
    s_bj = sampled_dt_bj.astimezone(BJ_TZ)
    if s_bj <= q_bj or q_bj.date() != s_bj.date() or not is_trading_day('CN_SH', s_bj.date()):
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


def classify_cn_fund_quote_state(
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
    if not is_trading_day('CN_SH', target_day):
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
    if is_cn_lunch_break(now_bj):
        return {
            'quote_time': quote_iso,
            'sampled_at': sampled_iso,
            'quote_state': 'closed',
            'quote_state_label': '午间休市',
            'quote_lag_sec': None,
            'delay_frozen': False,
        }
    if quote_dt_bj is None:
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
    lag = cn_trading_elapsed_sec(quote_dt_bj, now_bj)
    is_frozen = used_fallback or (lag > STALE_QUOTE_THRESHOLD_SEC)
    return {
        'quote_time': quote_iso,
        'sampled_at': sampled_iso,
        'quote_state': 'delayed_frozen' if is_frozen else 'live',
        'quote_state_label': '交易中延迟·已冻结' if is_frozen else '交易中实时',
        'quote_lag_sec': lag,
        'delay_frozen': is_frozen,
    }


def emit_daily_calendar_alerts_if_needed(as_of_date: date | None = None) -> list[dict[str, Any]]:
    """Log each active calendar coverage alert at most once per Beijing day."""
    ref_day = as_of_date or now().astimezone(BJ_TZ).date()
    alerts = get_calendar_coverage_alerts(ref_day)
    emitted: list[dict[str, Any]] = []
    with _ALERT_LOCK:
        for alert in alerts:
            key = (alert['calendar'], alert['tier'])
            if _LAST_DAILY_ALERT_DAY.get(key) == ref_day:
                continue
            _LAST_DAILY_ALERT_DAY[key] = ref_day
            emitted.append(alert)
            if alert['severity'] == 'critical':
                log.error('[CALENDAR ALERT] %s', alert['message'])
            else:
                log.warning('[CALENDAR ALERT] %s', alert['message'])
    return emitted


def cross_check_supplement_against_xcals(cal_code: str) -> list[dict[str, Any]]:
    """Compare verified local supplement against `exchange_calendars` across any overlapping date window."""
    cc = str(cal_code or '').strip().upper()
    if not cc:
        return []
    cov = get_calendar_coverage_info(cc)
    supp: CalendarSupplement | None = cov.get('supplement')
    xcals_first: date | None = cov.get('xcals_first')
    xcals_last: date | None = cov.get('xcals_last')
    if supp is None or cov.get('calendar_error') or xcals_first is None or xcals_last is None:
        return []
    lo = max(xcals_first, supp.effective_start)
    hi = min(xcals_last, supp.coverage_end)
    if lo > hi:
        return []
    try:
        ex_cal = get_xcals_calendar(cc)
    except Exception:
        return []
    conflicts: list[dict[str, Any]] = []
    cur = lo
    while cur <= hi:
        xcals_sess = bool(ex_cal.is_session(cur.isoformat()))
        supp_sess = supp.is_session(cur)
        if xcals_sess != supp_sess:
            conflicts.append({
                'calendar': cc,
                'date': cur.isoformat(),
                'xcals_is_session': xcals_sess,
                'supplement_is_session': supp_sess,
                'effective_source': 'official_supplement',
                'supplement_source': supp.source,
            })
        cur += timedelta(days=1)
    return conflicts


def cross_check_all_supplements_against_xcals(
    calendars: Iterable[str] = CORE_TRACKED_CALENDARS,
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for cal_raw in calendars:
        cc = str(cal_raw or '').strip().upper()
        if not cc or cc in seen:
            continue
        seen.add(cc)
        out.extend(cross_check_supplement_against_xcals(cc))
    return out


def get_supplement_file_path() -> Path:
    env_path = os.environ.get('MARKET_CALENDAR_SUPPLEMENT_PATH', '').strip()
    return Path(env_path) if env_path else _DEFAULT_SUPPLEMENT_PATH


def read_raw_calendar_supplements() -> dict[str, Any]:
    path = get_supplement_file_path()
    if not path.exists():
        return {}
    try:
        raw = json.loads(path.read_text(encoding='utf-8-sig'))
        return raw if isinstance(raw, dict) else {}
    except Exception:
        return {}


def save_calendar_supplements_atomic(
    raw: dict[str, Any],
    *,
    as_of_date: date | None = None,
) -> dict[str, Any]:
    """Validate, back up, and atomically replace `calendar_supplements.json`, reloading runtime caches."""
    global _SUPPLEMENT_FILE_CACHE
    if not isinstance(raw, dict):
        return {
            'ok': False,
            'validation': {'ok': False, 'errors': ['补充日历 JSON 根节点必须是对象（dict）'], 'warnings': [], 'calendars': {}},
        }
    path = get_supplement_file_path()
    existing_raw = read_raw_calendar_supplements()
    merged_raw: dict[str, Any] = {}
    if '_schema' in existing_raw and '_schema' not in raw:
        merged_raw['_schema'] = existing_raw['_schema']
    for k, v in raw.items():
        merged_raw[k] = v

    xcals_ends: dict[str, date] = {}
    for cc in set(CORE_TRACKED_CALENDARS) | {str(k).strip().upper() for k in merged_raw if not str(k).startswith('_')}:
        if not cc:
            continue
        try:
            xcals_ends[cc] = get_xcals_calendar(cc).last_session.date()
        except Exception:
            pass
    with _SUPPLEMENT_LOCK:
        existing_ends = dict(xcals_ends)
        for k, supp in _LAST_VALID_SUPPLEMENTS.items():
            prev = existing_ends.get(k)
            existing_ends[k] = max(prev, supp.coverage_end) if prev is not None else supp.coverage_end

    validation = validate_calendar_supplements(
        merged_raw,
        existing_end_by_cal=existing_ends,
        horizon_anchor_by_cal=xcals_ends,
    )
    if not validation['ok']:
        return {'ok': False, 'validation': validation}

    path.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(merged_raw, ensure_ascii=False, indent=2) + '\n'
    bak_path = path.with_suffix(path.suffix + '.bak')
    tmp_path = path.with_suffix(path.suffix + '.tmp')
    if path.exists():
        bak_path.write_bytes(path.read_bytes())
    tmp_path.write_text(serialized, encoding='utf-8')
    os.replace(tmp_path, path)

    with _SUPPLEMENT_LOCK:
        _SUPPLEMENT_FILE_CACHE = None
    _load_supplements()
    check_res = check_calendar_updates(as_of_date=as_of_date, probe_official_urls=False)
    return {
        'ok': True,
        'validation': validation,
        'check': check_res,
        'status': get_calendar_status_payload(as_of_date=as_of_date),
    }


def get_calendar_status_payload(
    as_of_date: date | None = None,
    *,
    calendars: Iterable[str] = CORE_TRACKED_CALENDARS,
) -> dict[str, Any]:
    """P3-E: Structured exchange calendar status, coverage bounds, tiered alerts, and last check metadata."""
    ref_day = as_of_date or now().astimezone(BJ_TZ).date()
    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    for cal_raw in calendars:
        cal_code = str(cal_raw or '').strip().upper()
        if not cal_code or cal_code in seen:
            continue
        seen.add(cal_code)
        cov = get_calendar_coverage_info(cal_code)
        eff_end = cov.get('effective_end')
        days_rem = (eff_end - ref_day).days if eff_end is not None else None
        supp = cov.get('supplement')
        items.append({
            'calendar': cal_code,
            'label': CALENDAR_DISPLAY_LABELS.get(cal_code, cal_code),
            'markets': list(CALENDAR_TO_MARKETS.get(cal_code, [])),
            'xcals_coverage_end': cov['xcals_last'].isoformat() if cov.get('xcals_last') else None,
            'coverage_start': supp.effective_start.isoformat() if supp is not None else None,
            'coverage_end': eff_end.isoformat() if eff_end else None,
            'days_remaining': days_rem,
            'has_official_supplement': supp is not None,
            'supplement_source': supp.source if supp is not None else None,
            'official_url': supp.official_url if supp is not None else None,
            'official_notice_urls': list(_OFFICIAL_CAL_URLS.get(cal_code, ())),
            'calendar_error': bool(cov.get('calendar_error')),
            'degraded': bool(cov.get('calendar_error') or (days_rem is not None and days_rem < 0)),
        })
    alerts = get_calendar_coverage_alerts(ref_day, calendars=seen or CORE_TRACKED_CALENDARS)
    upstream_conflicts = cross_check_all_supplements_against_xcals(calendars=seen or CORE_TRACKED_CALENDARS)
    raw_Editable = {k: v for k, v in read_raw_calendar_supplements().items() if not str(k).startswith('_')}
    with _CAL_CHECK_LOCK:
        last_check = dict(_LAST_CAL_CHECK_RESULT) if _LAST_CAL_CHECK_RESULT else None
    return {
        'as_of_date': ref_day.isoformat(),
        'calendars': items,
        'alerts': alerts,
        'upstream_conflicts': upstream_conflicts,
        'supplements': raw_Editable,
        'last_check': last_check,
        'supplement_path': str(get_supplement_file_path()),
    }


def check_calendar_updates(
    *,
    calendars: Iterable[str] = CORE_TRACKED_CALENDARS,
    as_of_date: date | None = None,
    probe_official_urls: bool = False,
) -> dict[str, Any]:
    """P3-E: Check installed exchange_calendars & validated local supplement file for updates.

    NEVER fabricates coverage dates, NEVER relies solely on State Council holiday notices, and
    NEVER auto-applies unverified/ambiguous text parsed from web pages.
    """
    global _LAST_CAL_CHECK_RESULT, _LAST_CAL_CHECK_DAY
    ref_day = as_of_date or now().astimezone(BJ_TZ).date()
    before_ends: dict[str, str | None] = {}
    for cal_raw in calendars:
        cc = str(cal_raw or '').strip().upper()
        if cc:
            cov = get_calendar_coverage_info(cc)
            before_ends[cc] = cov['effective_end'].isoformat() if cov.get('effective_end') else None

    # Validate current supplement file on disk (reloads cleanly if updated, falls back if corrupt)
    path = get_supplement_file_path()
    validation: dict[str, Any] = {'ok': True, 'errors': [], 'warnings': [], 'calendars': {}}
    if path.exists():
        try:
            raw = json.loads(path.read_text(encoding='utf-8-sig'))
            xcals_ends: dict[str, date] = {}
            for cc in before_ends:
                try:
                    xcals_ends[cc] = get_xcals_calendar(cc).last_session.date()
                except Exception:
                    pass
            with _SUPPLEMENT_LOCK:
                existing_ends = {k: v.coverage_end for k, v in _LAST_VALID_SUPPLEMENTS.items()}
            validation = validate_calendar_supplements(
                raw,
                existing_end_by_cal=existing_ends,
                horizon_anchor_by_cal=xcals_ends,
            )
            if validation['ok']:
                with _SUPPLEMENT_LOCK:
                    global _SUPPLEMENT_FILE_CACHE
                    _SUPPLEMENT_FILE_CACHE = None
                _load_supplements()
        except Exception as exc:
            validation = {'ok': False, 'errors': [f'补充日历文件解析失败：{exc}'], 'warnings': [], 'calendars': {}}

    after_ends: dict[str, str | None] = {}
    extended: list[str] = []
    pending_cals: list[str] = []
    for cc, old_end in before_ends.items():
        cov = get_calendar_coverage_info(cc)
        new_end = cov['effective_end'].isoformat() if cov.get('effective_end') else None
        after_ends[cc] = new_end
        if new_end and (old_end is None or new_end > old_end):
            extended.append(cc)
        eff_d = cov.get('effective_end')
        if eff_d is not None and (eff_d - ref_day).days <= 90:
            if (eff_d - ref_day).days <= 30:
                pending_cals.append(cc)

    official_hints: list[dict[str, Any]] = []
    probe_targets = pending_cals or [
        cc for cc in before_ends
        if (cov_d := get_calendar_coverage_info(cc).get('effective_end')) is not None and (cov_d - ref_day).days <= 90
    ]
    if probe_official_urls and probe_targets:
        try:
            import httpx
            for cc in probe_targets:
                for url in _OFFICIAL_CAL_URLS.get(cc, ()):
                    try:
                        r = httpx.get(url, timeout=4.0, follow_redirects=True)
                        next_year = str(ref_day.year + 1)
                        lower_txt = r.text.lower()
                        mentioned = (next_year in r.text) and (
                            ('休市' in r.text) or ('holiday' in lower_txt) or ('calendar' in lower_txt) or ('closed' in lower_txt)
                        )
                        official_hints.append({
                            'calendar': cc,
                            'url': url,
                            'http_status': r.status_code,
                            'next_year_notice_hint': mentioned,
                        })
                    except Exception as exc:
                        official_hints.append({'calendar': cc, 'url': url, 'error': str(exc)})
        except Exception:
            pass

    upstream_conflicts = cross_check_all_supplements_against_xcals(calendars=before_ends.keys())

    if extended:
        status = 'updated'
        msg = f'已验证并加载新的官方交易日历覆盖：{", ".join(extended)}，将自动重新核算受影响日期。'
    elif not validation['ok']:
        status = 'validation_failed'
        msg = '本地补充日历校验未通过，已继续沿用上一份有效配置：' + '；'.join(validation['errors'][:2])
    elif pending_cals:
        hint_urls = [h['url'] for h in official_hints if h.get('next_year_notice_hint') and h.get('url')]
        status = 'official_pending'
        msg = (
            f'检测到交易所官网可能已发布新年度休市通知（{hint_urls[0]}），请在系统诊断核对并写入官方补充日历。'
            if hint_urls else
            '暂未检测到已验证的新年度交易所休市公告（如 2027 年休市安排），已保持当前官方覆盖截止日与安全降级策略。'
        )
    else:
        status = 'up_to_date'
        msg = '全部核心市场交易日历覆盖充足，无需更新。'

    result = {
        'checked_at': now().astimezone(BJ_TZ).isoformat(),
        'status': status,
        'message': msg,
        'extended_calendars': extended,
        'pending_calendars': pending_cals,
        'validation': validation,
        'coverage_after': after_ends,
        'official_hints': official_hints,
        'upstream_conflicts': upstream_conflicts,
        'xcals_version': getattr(xcals, '__version__', None),
    }
    with _CAL_CHECK_LOCK:
        _LAST_CAL_CHECK_RESULT = result
        _LAST_CAL_CHECK_DAY = ref_day
    return result


def run_daily_calendar_check_if_needed(as_of_date: date | None = None) -> dict[str, Any] | None:
    """Run P3-E calendar update check at most once per Beijing day from background scheduler."""
    ref_day = as_of_date or now().astimezone(BJ_TZ).date()
    with _CAL_CHECK_LOCK:
        if _LAST_CAL_CHECK_DAY == ref_day:
            return None
    return check_calendar_updates(as_of_date=ref_day, probe_official_urls=False)


if __name__ == '__main__':
    import sys
    if len(sys.argv) >= 2 and sys.argv[1] == '--validate':
        target_path = Path(sys.argv[2]) if len(sys.argv) >= 3 else _DEFAULT_SUPPLEMENT_PATH
        try:
            payload = json.loads(target_path.read_text(encoding='utf-8-sig'))
        except Exception as exc:
            print(json.dumps({'ok': False, 'errors': [f'JSON 解析失败: {exc}']}, ensure_ascii=False, indent=2))
            raise SystemExit(1)
        xcals_ends: dict[str, date] = {}
        for cc in CORE_TRACKED_CALENDARS:
            try:
                xcals_ends[cc] = get_xcals_calendar(cc).last_session.date()
            except Exception:
                pass
        report = validate_calendar_supplements(
            payload,
            existing_end_by_cal=xcals_ends,
            horizon_anchor_by_cal=xcals_ends,
        )
        print(json.dumps(report, ensure_ascii=False, indent=2))
        raise SystemExit(0 if report['ok'] else 1)
