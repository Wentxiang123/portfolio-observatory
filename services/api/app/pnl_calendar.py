"""PnL Calendar engine, intraday market fetchers, persistence, and API endpoints.

Design invariants:
- Strictly Beijing Time (Asia/Shanghai, UTC+8) 00:00 to next-day 00:00.
  Cross-midnight markets (e.g. US equities) are attributed by each candle's exact Beijing timestamp.
- Never fabricates missing prices/PnL; future dates are left blank.
- Only snapshots available by the end of the selected day are used.
- Persists per (owner, currency, YYYY-MM-DD) in the existing `settings` table (no DB migration).
- Idempotent: never overwrites already-finalized complete data unless `force=True`,
  and never downgrades better stored data when a network fetch fails.
"""
from __future__ import annotations

import calendar
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, localcontext
from functools import lru_cache
import json
from hashlib import sha256
import re
from typing import Any
from threading import Lock as _ThreadLock
from urllib.parse import quote as urlquote
from zoneinfo import ZoneInfo

import httpx
import pandas as pd
from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert

from .db import Event, ManualSnapshot, Setting, Session, now, request_owner
from . import market as market_mod
from . import market_sessions
from . import fx as fx_mod
from .manual_holdings import EQUITY_MARKETS, build_holding_view, decimal_text, parse_unassigned_currency, source_free_discriminator
from .news_desk import require_active_owner
from .position_events import compute_fund_cn_nav_date, is_market_trading_day, load_dca_execs, load_position_actions

router = APIRouter()

BJ_TZ = ZoneInfo('Asia/Shanghai')
CAL_PREFIX = 'pnlcal'
CAL_META_PREFIX = 'pnlcal_meta'
FUND_PROXY_PREFIX = 'fund_proxy:'
DEFAULT_BACKFILL_DAYS = 7
MAX_BACKFILL_DAYS = 14
HTTP_TIMEOUT_SEC = 5
_PINGZHONG_CACHE: dict[str, tuple[datetime, dict[date, Decimal]]] = {}
_PINGZHONG_TTL_SEC = 12 * 3600

# Verified default proxy ETFs for common CN ETF feeder funds (user can override or disable anytime)
DEFAULT_FUND_PROXIES: dict[str, dict[str, Any]] = {
    '007028': {'proxy_symbol': '510580.SS', 'ratio': '0.95', 'label': '易方达中证500ETF', 'enabled': True},
    '007029': {'proxy_symbol': '510580.SS', 'ratio': '0.95', 'label': '易方达中证500ETF', 'enabled': True},
    '007466': {'proxy_symbol': '512890.SS', 'ratio': '0.95', 'label': '华泰柏瑞红利低波ETF', 'enabled': True},
    '007467': {'proxy_symbol': '512890.SS', 'ratio': '0.95', 'label': '华泰柏瑞红利低波ETF', 'enabled': True},
    '021550': {'proxy_symbol': '159307.SZ', 'ratio': '0.95', 'label': '博时中证红利低波100ETF', 'enabled': True},
    '021551': {'proxy_symbol': '159307.SZ', 'ratio': '0.95', 'label': '博时中证红利低波100ETF', 'enabled': True},
    '110020': {'proxy_symbol': '510310.SS', 'ratio': '0.95', 'label': '易方达沪深300ETF', 'enabled': True},
    '000051': {'proxy_symbol': '510300.SS', 'ratio': '0.95', 'label': '华泰柏瑞沪深300ETF', 'enabled': True},
    '160119': {'proxy_symbol': '510500.SS', 'ratio': '0.95', 'label': '南方中证500ETF', 'enabled': True},
    '000216': {'proxy_symbol': '518880.SS', 'ratio': '0.95', 'label': '华安黄金ETF', 'enabled': True},
    '000217': {'proxy_symbol': '518880.SS', 'ratio': '0.95', 'label': '华安黄金ETF', 'enabled': True},
}

# Verified local ETF corporate action fallback table (with announcement evidence links).
# Cross-checked against live Yahoo div/split events; target ETF dividends ONLY adjust proxy return,
# never adding cash to the user's portfolio.
VERIFIED_ETF_CORPORATE_ACTIONS: dict[str, dict[str, dict[str, Any]]] = {
    '159307.SZ': {
        '2026-12-17': {
            'dividend': '0.0117',
            'source': '公告核验',
            'evidence_url': 'https://finance.sina.com.cn/stock/zqgd/2026-12-13/doc-inkcyuce4507993.shtml',
        },
    },
}

_YAHOO_EVENTS_CACHE: dict[str, tuple[datetime, dict[str, dict[date, dict[str, Any]]]]] = {}
_YAHOO_EVENTS_TTL_SEC = 1800
_YAHOO_DAILY_CLOSE_CACHE: dict[str, tuple[datetime, dict[date, Decimal]]] = {}
_YAHOO_DAILY_CLOSE_TTL_SEC = 12 * 3600
_ANOMALOUS_ETF_RETURN_THRESHOLD = Decimal('0.12')  # CN ETF daily limit ±10%; >12% without ex-div/split pauses proxy


def load_user_fund_proxies(session, owner: str) -> dict[str, dict[str, Any]]:
    row = session.get(Setting, f'{FUND_PROXY_PREFIX}{owner}')
    if not row or not isinstance(row.value, dict):
        return {}
    items = row.value.get('items')
    return dict(items) if isinstance(items, dict) else {}


def get_effective_fund_proxy(session, owner: str, fund_code: str) -> dict[str, Any] | None:
    user_map = load_user_fund_proxies(session, owner)
    if fund_code in user_map:
        cfg = user_map[fund_code]
        if not cfg.get('enabled', True) or not cfg.get('proxy_symbol'):
            return None
        return {**cfg, 'source': 'user'}
    default_cfg = DEFAULT_FUND_PROXIES.get(fund_code)
    if default_cfg and default_cfg.get('enabled', True):
        return {**default_cfg, 'source': 'default'}
    return None


def bj_now() -> datetime:
    return now().astimezone(BJ_TZ)


def bj_today() -> date:
    return bj_now().date()


def day_setting_key(owner: str, currency: str, day_str: str) -> str:
    return f'{CAL_PREFIX}:{owner}:{currency.upper()}:{day_str}'


def meta_setting_key(owner: str) -> str:
    return f'{CAL_META_PREFIX}:{owner}'


def _parse_date(day_str: str) -> date:
    try:
        return date.fromisoformat(day_str)
    except ValueError as exc:
        raise HTTPException(422, f'日期格式无效，应为 YYYY-MM-DD：{day_str}') from exc


def _parse_month(month_str: str) -> tuple[int, int]:
    try:
        parts = month_str.split('-')
        if len(parts) != 2:
            raise ValueError('bad month')
        y, m = int(parts[0]), int(parts[1])
        if y < 2000 or y > 2100 or m < 1 or m > 12:
            raise ValueError('out of range')
        return y, m
    except ValueError as exc:
        raise HTTPException(422, f'月份格式无效，应为 YYYY-MM：{month_str}') from exc


_HTTP_CLIENT_LOCK = _ThreadLock()
_HTTP_CLIENT: httpx.Client | None = None


def _get_http_client() -> httpx.Client:
    from .market_data import gateway as _gw
    return _gw.get_http_client()


def get_http_client() -> httpx.Client:
    """Public pooled HTTP client accessor (delegates to shared market_data.gateway)."""
    return _get_http_client()


def _http_get_json(url: str, timeout: int = HTTP_TIMEOUT_SEC, *, extra_headers: dict[str, str] | None = None) -> dict[str, Any]:
    from .market_data import gateway as _gw
    referer = (extra_headers or {}).get('Referer')
    return _gw.fetch_json(url, referer=referer, timeout=float(timeout))


def _to_decimal(val: Any) -> Decimal | None:
    from . import valuation_core as _vc
    return _vc.to_decimal(val)


def _fmt_money(d: Decimal | None, places: int = 8) -> str | None:
    from . import valuation_core as _vc
    return _vc.fmt_money(d, places)


def _resolve_yahoo_symbol(asset: dict[str, Any]) -> str | None:
    market = str(asset.get('market') or '').upper()
    if market not in EQUITY_MARKETS and market not in market_sessions.YAHOO_MARKETS:
        return None
    raw = str(asset.get('market_symbol') or asset.get('symbol') or '').strip().upper()
    if not raw:
        return None
    if market == 'US':
        return re.sub(r'[\s.]+', '-', raw) if not raw.startswith('^') and '=' not in raw else raw
    if market == 'HK':
        if raw.startswith('^'):
            return raw
        base = raw[:-3] if raw.endswith('.HK') else raw
        if base.isdigit() and int(base) > 0:
            return f'{str(int(base)).zfill(4)}.HK'
        return raw if raw.endswith('.HK') else None
    if market == 'CN_SH':
        if raw.startswith('^'):
            return raw
        base = raw[:-3] if raw.endswith(('.SS', '.SH')) else raw
        return f'{base}.SS' if len(base) == 6 and base.isdigit() else None
    if market == 'CN_SZ':
        if raw.startswith('^'):
            return raw
        base = raw[:-3] if raw.endswith('.SZ') else raw
        return f'{base}.SZ' if len(base) == 6 and base.isdigit() else None
    if market == 'JP':
        if raw.startswith('^'):
            return raw
        base = raw[:-2] if raw.endswith('.T') else raw
        return f'{base}.T' if len(base) == 4 and base.isdigit() else None
    if market == 'GB':
        if raw.startswith('^'):
            return raw
        base = raw[:-2] if raw.endswith('.L') else raw
        return f'{base}.L' if base else None
    if market == 'MY':
        if raw.startswith('^'):
            return raw
        base = raw[:-3] if raw.endswith('.KL') else raw
        return f'{base}.KL' if base else None
    return raw


def _resolve_okx_inst_id(asset: dict[str, Any]) -> str | None:
    market = str(asset.get('market') or '').upper()
    asset_type = str(asset.get('asset_type') or '').lower()
    if market != 'CRYPTO' and asset_type != 'crypto':
        return None
    raw = str(asset.get('market_symbol') or asset.get('symbol') or '').strip().upper()
    currency = str(asset.get('currency') or '').strip().upper()
    if not raw or not currency:
        return None
    if '-' in raw:
        return raw
    if '/' in raw:
        return raw.replace('/', '-')
    if raw == currency:
        return None
    return f'{raw}-{currency}'


def _resolve_fund_cn_code(asset: dict[str, Any]) -> str | None:
    market = str(asset.get('market') or '').upper()
    asset_type = str(asset.get('asset_type') or '').lower()
    currency = str(asset.get('currency') or '').upper()
    if market != 'FUND_CN' and not (asset_type == 'fund' and currency == 'CNY'):
        return None
    raw = str(asset.get('market_symbol') or asset.get('symbol') or '').strip()
    if re.fullmatch(r'\d{6}', raw):
        return raw
    return None


def _fetch_eastmoney_lsjz_recent(code: str, page_size: int = 20) -> dict[date, Decimal]:
    """Fetch recent official daily unit NAV directly from Eastmoney dynamic F10 API (faster than pingzhongdata CDN)."""
    url = f'https://api.fund.eastmoney.com/f10/lsjz?fundCode={code}&pageIndex=1&pageSize={page_size}'
    data = _http_get_json(
        url,
        timeout=HTTP_TIMEOUT_SEC,
        extra_headers={'Referer': 'https://fundf10.eastmoney.com/'},
    )
    rows = (data.get('Data') or {}).get('LSJZList') or []
    out: dict[date, Decimal] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        fsrq = str(row.get('FSRQ') or '').strip()
        dwjz = _to_decimal(row.get('DWJZ'))
        if len(fsrq) == 10 and dwjz is not None and dwjz > 0:
            try:
                out[date.fromisoformat(fsrq)] = dwjz
            except ValueError:
                continue
    return out


def fetch_eastmoney_fund_nav_history(code: str, *, include_full_history: bool = False) -> list[tuple[date, Decimal]]:
    """Fetch disclosed daily unit NAV history: prioritizes fast F10 lsjz API (~20 trading days).

    Only hits slow pingzhongdata/{code}.js when lsjz fails/empty or full historical baseline is explicitly needed.
    """
    navs_by_day: dict[date, Decimal] = {}
    lsjz_err: Exception | None = None
    pz_err: Exception | None = None

    # 1. Fast dynamic official NAV from F10 lsjz (newest 20 trading days, ~0.5-1.5s via pooled httpx)
    try:
        recent = _fetch_eastmoney_lsjz_recent(code, page_size=20)
        navs_by_day.update(recent)
    except Exception as exc:
        lsjz_err = exc

    # 2. Historical baseline from pingzhongdata: use 12h cache if warm; only hit network when needed
    cur_t = now()
    pz_hit = _PINGZHONG_CACHE.get(code)
    if pz_hit and (cur_t - pz_hit[0]).total_seconds() < _PINGZHONG_TTL_SEC:
        merged = dict(pz_hit[1])
        merged.update(navs_by_day)
        navs_by_day = merged
    elif include_full_history or not navs_by_day:
        try:
            from .market_data import gateway as _gw
            text = _gw.fetch_eastmoney_pingzhong(code, timeout=float(HTTP_TIMEOUT_SEC), cache_ttl=60.0)
            if len(text.encode('utf-8')) <= 4 * 1024 * 1024:
                m = re.search(r'Data_netWorthTrend\s*=\s*(\[.*?\])\s*;', text, re.S)
                if m:
                    pz_map: dict[date, Decimal] = {}
                    items = json.loads(m.group(1))
                    for item in items:
                        if not isinstance(item, dict):
                            continue
                        ts_ms = item.get('x')
                        nav_val = _to_decimal(item.get('y'))
                        if ts_ms is None or nav_val is None or nav_val <= 0:
                            continue
                        d_bj = datetime.fromtimestamp(int(ts_ms) / 1000.0, timezone.utc).astimezone(BJ_TZ).date()
                        pz_map[d_bj] = nav_val
                    if pz_map:
                        _PINGZHONG_CACHE[code] = (cur_t, pz_map)
                        merged = dict(pz_map)
                        merged.update(navs_by_day)
                        navs_by_day = merged
        except Exception as exc:
            pz_err = exc

    if not navs_by_day:
        raise ValueError(f'东方财富未返回基金 {code} 的历史净值序列（lsjz={lsjz_err}, pz={pz_err}）')
    return sorted(navs_by_day.items(), key=lambda pair: pair[0])


def _nav_at_or_before(navs: list[tuple[date, Decimal]], target_day: date) -> tuple[date, Decimal] | None:
    best: tuple[date, Decimal] | None = None
    for d, nav in navs:
        if d <= target_day:
            best = (d, nav)
        else:
            break
    return best


def _price_at_or_before(bars: list[tuple[datetime, Decimal]], cutoff_bj: datetime) -> Decimal | None:
    best: Decimal | None = None
    for dt_bj, price in bars:
        if dt_bj <= cutoff_bj:
            best = price
        else:
            break
    return best


def _parse_iso_bj(val: Any) -> datetime | None:
    from . import valuation_core as _vc
    return _vc.parse_iso_bj(val)


def _divide_fixed_shares(snapshot_value: Decimal, snapshot_price: Decimal) -> Decimal:
    with localcontext() as ctx:
        ctx.prec = 36
        return (snapshot_value / snapshot_price).quantize(Decimal('0.00000001'))


def _parse_yahoo_events(events_obj: Any) -> dict[str, dict[date, dict[str, Any]]]:
    """Parse Yahoo v8/finance/chart `events` payload into Beijing-date indexed dividends & splits."""
    dividends: dict[date, dict[str, Any]] = {}
    splits: dict[date, dict[str, Any]] = {}
    if not isinstance(events_obj, dict):
        return {'dividends': dividends, 'splits': splits}

    raw_divs = events_obj.get('dividends')
    if isinstance(raw_divs, dict):
        for item in raw_divs.values():
            if not isinstance(item, dict):
                continue
            ts = item.get('date')
            amt = _to_decimal(item.get('amount'))
            if ts is None or amt is None or amt <= 0:
                continue
            d_bj = datetime.fromtimestamp(int(ts), timezone.utc).astimezone(BJ_TZ).date()
            prev = dividends.get(d_bj)
            total_amt = (prev['amount'] + amt) if prev else amt
            dividends[d_bj] = {'amount': total_amt, 'source': 'yahoo', 'date': d_bj.isoformat()}

    raw_splits = events_obj.get('splits')
    if isinstance(raw_splits, dict):
        for item in raw_splits.values():
            if not isinstance(item, dict):
                continue
            ts = item.get('date')
            num = _to_decimal(item.get('numerator'))
            den = _to_decimal(item.get('denominator'))
            if ts is None or num is None or den is None or den <= 0:
                continue
            d_bj = datetime.fromtimestamp(int(ts), timezone.utc).astimezone(BJ_TZ).date()
            splits[d_bj] = {
                'numerator': num,
                'denominator': den,
                'ratio': item.get('splitRatio') or f'{num}:{den}',
                'source': 'yahoo',
                'date': d_bj.isoformat(),
            }
    return {'dividends': dividends, 'splits': splits}


def fetch_yahoo_corporate_events(symbol: str, range_str: str = '1mo') -> dict[str, dict[date, dict[str, Any]]]:
    """Fetch dividend & split events for an ETF/stock from Yahoo Finance (cached 30 min)."""
    sym = symbol.strip().upper()
    cached = _YAHOO_EVENTS_CACHE.get(sym)
    if cached and (now() - cached[0]).total_seconds() < _YAHOO_EVENTS_TTL_SEC:
        return cached[1]
    url = (
        f'https://query1.finance.yahoo.com/v8/finance/chart/{urlquote(sym, safe="")}'
        f'?interval=1d&range={range_str}&events=div%2Csplit'
    )
    payload = _http_get_json(url)
    results = (payload.get('chart') or {}).get('result') or []
    parsed = _parse_yahoo_events((results[0] or {}).get('events') if results else None)
    _YAHOO_EVENTS_CACHE[sym] = (now(), parsed)
    return parsed


def fetch_yahoo_daily_closes(symbol: str, range_str: str = '2mo') -> dict[date, Decimal]:
    """Fetch unadjusted daily closing prices (+ refresh div/split events) from Yahoo Finance (cached 12h)."""
    sym = symbol.strip().upper()
    cached = _YAHOO_DAILY_CLOSE_CACHE.get(sym)
    if cached and (now() - cached[0]).total_seconds() < _YAHOO_DAILY_CLOSE_TTL_SEC:
        return dict(cached[1])
    url = (
        f'https://query1.finance.yahoo.com/v8/finance/chart/{urlquote(sym, safe="")}'
        f'?interval=1d&range={range_str}&events=div%2Csplit'
    )
    payload = _http_get_json(url)
    results = (payload.get('chart') or {}).get('result') or []
    if not results:
        return {}
    res = results[0] or {}
    _YAHOO_EVENTS_CACHE[sym] = (now(), _parse_yahoo_events(res.get('events')))
    timestamps = res.get('timestamp') or []
    quote_list = ((res.get('indicators') or {}).get('quote') or [{}])
    closes = (quote_list[0] or {}).get('close') or []
    out: dict[date, Decimal] = {}
    for ts, close_val in zip(timestamps, closes):
        price = _to_decimal(close_val)
        if price is None or price <= 0:
            continue
        d_bj = datetime.fromtimestamp(int(ts), timezone.utc).astimezone(BJ_TZ).date()
        out[d_bj] = price
    if out:
        _YAHOO_DAILY_CLOSE_CACHE[sym] = (now(), dict(out))
    return out


def get_etf_corporate_action(
    symbol: str,
    target_day: date,
    *,
    allow_fetch: bool = True,
) -> dict[str, Any]:
    """Resolve verified ex-dividend amount D and split/conflict guard for `symbol` on `target_day`.

    Returns:
      {'dividend': Decimal, 'source': str | None, 'evidence_url': str | None,
       'conflict': bool, 'reason': str | None}
    """
    sym = symbol.strip().upper()
    day_str = target_day.isoformat()
    yahoo_ev: dict[str, dict[date, dict[str, Any]]] | None = None
    cached = _YAHOO_EVENTS_CACHE.get(sym)
    if cached and (now() - cached[0]).total_seconds() < _YAHOO_EVENTS_TTL_SEC:
        yahoo_ev = cached[1]
    elif allow_fetch:
        try:
            yahoo_ev = fetch_yahoo_corporate_events(sym, range_str='1mo')
        except Exception:
            yahoo_ev = None

    local_entry = (VERIFIED_ETF_CORPORATE_ACTIONS.get(sym) or {}).get(day_str)
    local_div = _to_decimal(local_entry.get('dividend')) if isinstance(local_entry, dict) else None
    local_split = bool(local_entry.get('split')) if isinstance(local_entry, dict) else False

    y_split = (yahoo_ev or {}).get('splits', {}).get(target_day)
    if y_split or local_split:
        return {
            'dividend': Decimal(0),
            'source': 'split_guard',
            'evidence_url': (local_entry or {}).get('evidence_url') if isinstance(local_entry, dict) else None,
            'conflict': True,
            'reason': f'目标 ETF ({sym}) 当日发生拆分/折算，已暂停代理估值待核对',
        }

    y_div_obj = (yahoo_ev or {}).get('dividends', {}).get(target_day)
    y_div = y_div_obj.get('amount') if isinstance(y_div_obj, dict) else None

    if y_div is not None and local_div is not None:
        if abs(y_div - local_div) > Decimal('0.0005'):
            return {
                'dividend': Decimal(0),
                'source': 'conflict',
                'evidence_url': (local_entry or {}).get('evidence_url'),
                'conflict': True,
                'reason': f'目标 ETF ({sym}) 除息数据存在冲突（Yahoo {y_div} vs 公告 {local_div}），已暂停代理估值待核对',
            }
        return {
            'dividend': local_div,
            'source': 'yahoo+公告核验',
            'evidence_url': (local_entry or {}).get('evidence_url'),
            'conflict': False,
            'reason': None,
        }

    if y_div is not None:
        return {
            'dividend': y_div,
            'source': 'Yahoo 除息事件',
            'evidence_url': None,
            'conflict': False,
            'reason': None,
        }

    if local_div is not None:
        return {
            'dividend': local_div,
            'source': (local_entry or {}).get('source') or '公告核验',
            'evidence_url': (local_entry or {}).get('evidence_url'),
            'conflict': False,
            'reason': None,
        }

    return {'dividend': Decimal(0), 'source': None, 'evidence_url': None, 'conflict': False, 'reason': None}


def _infer_yahoo_market(
    symbol: str,
    exchange_tz_name: str | None = None,
    *,
    instrument_type: str | None = None,
    hint_market: str | None = None,
) -> str | None:
    return market_sessions.infer_market(
        symbol,
        hint_market=hint_market,
        exchange_timezone=exchange_tz_name,
        instrument_type=instrument_type,
    )


def _exchange_session_bounds_utc(
    mkt: str,
    local_day: date,
) -> tuple[datetime, datetime | None, datetime | None, datetime] | None:
    """Return `(open_utc, break_start_utc, break_end_utc, close_utc)` for `(mkt, local_day)`, or None if holiday/weekend."""
    b = market_sessions.get_session_bounds_utc(mkt, local_day)
    if b is None:
        return None
    return b.open_utc, b.break_start_utc, b.break_end_utc, b.close_utc


def _clamp_yahoo_bar_end_utc(
    dt_utc: datetime,
    *,
    is_5m_aligned: bool,
    mkt: str | None,
    interval_sec: int | None = None,
    auction_extension_until_utc: datetime | None = None,
    symbol: str | None = None,
    now_utc: datetime | None = None,
) -> datetime | None:
    """Clamp/filter a Yahoo regular-session bar/tick timestamp via unified `market_sessions`."""
    eff_iv = interval_sec if interval_sec is not None else (300 if is_5m_aligned else 0)
    return market_sessions.clamp_bar_end_utc(
        dt_utc,
        mkt=mkt,
        interval_sec=eff_iv,
        is_tick=(interval_sec is None and not is_5m_aligned),
        auction_extension_until_utc=auction_extension_until_utc,
        symbol=symbol,
        now_utc=now_utc,
    )


def fetch_yahoo_intraday(
    symbol: str,
    range_str: str = '10d',
    *,
    interval: str = '5m',
) -> tuple[list[tuple[datetime, Decimal]], Decimal | None]:
    """Fetch unadjusted intraday close bars (5m or 1m) from Yahoo Finance and cache div/split events.

    Fails over quickly from query1 to query2 on fast connect/HTTP errors without doubling read timeouts.
    Clamps/filters bar end timestamps strictly via `market_sessions` (honoring HK CAS +8..10m incl. half-days,
    LSE closing auction +5m & evidenced extension, CN weekday degraded hours, and non-equity =F/=X/crypto).
    Returns (sorted [(bj_datetime, close_price), ...], chart_previous_close).
    """
    eff_interval = interval if interval in {'1m', '5m'} else '5m'
    iv_sec = 60 if eff_interval == '1m' else 300
    qs = f'{urlquote(symbol.strip(), safe="")}?interval={eff_interval}&range={range_str}&includePrePost=false&events=div%2Csplit'
    url1 = f'https://query1.finance.yahoo.com/v8/finance/chart/{qs}'
    try:
        payload = _http_get_json(url1, timeout=HTTP_TIMEOUT_SEC)
    except httpx.TimeoutException:
        raise
    except Exception:
        url2 = f'https://query2.finance.yahoo.com/v8/finance/chart/{qs}'
        payload = _http_get_json(url2, timeout=min(HTTP_TIMEOUT_SEC, 4))
    chart = payload.get('chart') or {}
    if chart.get('error'):
        raise ValueError(f'Yahoo 行情错误：{chart["error"]}')
    results = chart.get('result') or []
    if not results:
        raise ValueError(f'Yahoo 未返回 {symbol} 行情')
    res = results[0] or {}
    meta = res.get('meta') or {}
    prev_close = _to_decimal(meta.get('chartPreviousClose') or meta.get('previousClose'))
    ex_mkt = _infer_yahoo_market(
        symbol,
        meta.get('exchangeTimezoneName'),
        instrument_type=meta.get('instrumentType'),
    )
    # Always cache parsed events (including empty events) so downstream callers don't make a 2nd serial HTTP call
    _YAHOO_EVENTS_CACHE[symbol.strip().upper()] = (now(), _parse_yahoo_events(res.get('events')))
    timestamps = res.get('timestamp') or []
    quote_list = ((res.get('indicators') or {}).get('quote') or [{}])
    closes = (quote_list[0] or {}).get('close') or []
    cur_bj_now = bj_now()
    cur_utc_now = cur_bj_now.astimezone(timezone.utc)
    ex_tz = (
        ZoneInfo(market_sessions.ALL_CALENDAR_MARKETS[ex_mkt][1])
        if ex_mkt in market_sessions.ALL_CALENDAR_MARKETS
        else None
    )
    ext_until = market_sessions.extract_auction_extension_evidence(meta, ex_mkt, cur_utc_now)
    ext_local_day: date | None = None
    if ext_until is not None and ex_tz is not None:
        ext_local_day = ext_until.astimezone(ex_tz).date()
        market_sessions.record_auction_extension_evidence(symbol, ext_local_day, ext_until)
    bars: list[tuple[datetime, Decimal]] = []
    for ts, close_val in zip(timestamps, closes):
        price = _to_decimal(close_val)
        if price is None or price <= 0:
            continue
        ts_i = int(ts)
        dt_utc = datetime.fromtimestamp(ts_i, timezone.utc)
        dt_bj = dt_utc.astimezone(BJ_TZ)
        if dt_bj > cur_bj_now:
            continue
        bar_ext = (
            ext_until
            if (ext_until is not None and ex_tz is not None and dt_utc.astimezone(ex_tz).date() == ext_local_day)
            else market_sessions.extract_auction_extension_evidence(meta, ex_mkt, dt_utc)
        )
        end_utc = _clamp_yahoo_bar_end_utc(
            dt_utc,
            is_5m_aligned=(eff_interval == '5m' and ts_i % 300 == 0),
            mkt=ex_mkt,
            interval_sec=iv_sec,
            auction_extension_until_utc=bar_ext,
            symbol=symbol,
            now_utc=cur_utc_now,
        )
        if end_utc is None:
            continue
        end_bj = min(end_utc.astimezone(BJ_TZ), cur_bj_now)
        if bars and bars[-1][0] == end_bj:
            bars[-1] = (end_bj, price)
        else:
            bars.append((end_bj, price))
    # Append latest live regularMarketPrice spot tick ONLY when inside regular session / closing auction / official close
    rmp = _to_decimal(meta.get('regularMarketPrice'))
    rmt = meta.get('regularMarketTime')
    if rmp is not None and rmp > 0 and rmt is not None:
        try:
            rmt_utc = datetime.fromtimestamp(int(rmt), timezone.utc)
            rmt_ext = (
                ext_until
                if (ext_until is not None and ex_tz is not None and rmt_utc.astimezone(ex_tz).date() == ext_local_day)
                else market_sessions.extract_auction_extension_evidence(meta, ex_mkt, rmt_utc)
            )
            rmt_clamped_utc = _clamp_yahoo_bar_end_utc(
                rmt_utc,
                is_5m_aligned=False,
                mkt=ex_mkt,
                interval_sec=0,
                auction_extension_until_utc=rmt_ext,
                symbol=symbol,
                now_utc=cur_utc_now,
            )
            if rmt_clamped_utc is not None:
                rmt_bj = rmt_clamped_utc.astimezone(BJ_TZ)
                if rmt_bj <= cur_bj_now + timedelta(seconds=60):
                    eff_rmt_bj = min(rmt_bj, cur_bj_now)
                    if not bars or eff_rmt_bj > bars[-1][0]:
                        bars.append((eff_rmt_bj, rmp))
                    elif eff_rmt_bj == bars[-1][0]:
                        bars[-1] = (eff_rmt_bj, rmp)
        except Exception:
            pass
    bars.sort(key=lambda item: item[0])
    return bars, prev_close


def fetch_okx_spot_ticker(inst_id: str) -> tuple[datetime, Decimal] | None:
    """Fetch fast real-time spot last price from OKX public ticker endpoint (sub-second live price)."""
    url = f'https://www.okx.com/api/v5/market/ticker?instId={urlquote(inst_id, safe="")}'
    payload = _http_get_json(url, timeout=min(HTTP_TIMEOUT_SEC, 4))
    if str(payload.get('code')) != '0':
        return None
    data = payload.get('data') or []
    if not data or not isinstance(data[0], dict):
        return None
    last_px = _to_decimal(data[0].get('last'))
    ts_ms = data[0].get('ts')
    if last_px is None or last_px <= 0 or not ts_ms:
        return None
    dt_bj = datetime.fromtimestamp(int(ts_ms) / 1000.0, timezone.utc).astimezone(BJ_TZ)
    return min(dt_bj, bj_now()), last_px


def fetch_okx_intraday_for_day(inst_id: str, target_day: date) -> list[tuple[datetime, Decimal]]:
    """Fetch 5m candles from OKX covering Beijing [target_day 00:00 - 1h, target_day+1 00:00]."""
    day_start = datetime(target_day.year, target_day.month, target_day.day, 0, 0, 0, tzinfo=BJ_TZ)
    day_end = day_start + timedelta(days=1)
    after_ms = int(day_end.timestamp() * 1000)
    today = bj_today()
    endpoint = 'candles' if target_day >= today - timedelta(days=1) else 'history-candles'
    url = (
        f'https://www.okx.com/api/v5/market/{endpoint}'
        f'?instId={urlquote(inst_id, safe="")}&bar=5m&after={after_ms}&limit=300'
    )
    payload = _http_get_json(url)
    if str(payload.get('code')) != '0':
        raise ValueError(f'OKX 行情错误：{payload.get("msg") or payload.get("code")}')
    raw_rows = payload.get('data') or []
    bars: list[tuple[datetime, Decimal]] = []
    for item in raw_rows:
        if not isinstance(item, list) or len(item) < 5:
            continue
        ts_ms = int(item[0])
        close_price = _to_decimal(item[4])
        if close_price is None or close_price <= 0:
            continue
        dt_bj = datetime.fromtimestamp(ts_ms / 1000.0, timezone.utc).astimezone(BJ_TZ)
        if dt_bj <= bj_now():
            bars.append((min(dt_bj + timedelta(minutes=5, microseconds=-1), bj_now()), close_price))
    bars.sort(key=lambda item: item[0])
    return bars


def _slice_day_bars(
    bars: list[tuple[datetime, Decimal]],
    target_day: date,
    fallback_prev_close: Decimal | None = None,
) -> tuple[Decimal | None, list[tuple[datetime, Decimal]]]:
    """Extract (ref_price_at_00_00_bj, bars_within_day) strictly in Beijing Time."""
    day_start = datetime(target_day.year, target_day.month, target_day.day, 0, 0, 0, tzinfo=BJ_TZ)
    day_end = day_start + timedelta(days=1)

    ref_price: Decimal | None = None
    day_bars: list[tuple[datetime, Decimal]] = []
    for dt_bj, price in bars:
        if dt_bj < day_start:
            ref_price = price
        elif day_start <= dt_bj < day_end:
            day_bars.append((dt_bj, price))
        else:
            break

    if ref_price is None and fallback_prev_close is not None and day_bars:
        ref_price = fallback_prev_close
    return ref_price, day_bars


def _ledger_quantity_timeline(
    session,
    account_id: str,
    symbol: str,
    day_start: datetime,
    day_end: datetime,
) -> tuple[Decimal, list[tuple[datetime, Decimal, Decimal | None]]]:
    """Delegate to independent domain core `holding_timeline.ledger_quantity_timeline`."""
    from .holding_timeline import ledger_quantity_timeline as _impl
    return _impl(session, account_id, symbol, day_start, day_end)


def _compute_asset_intraday_pnl(
    ref_price: Decimal,
    day_bars: list[tuple[datetime, Decimal]],
    start_qty: Decimal,
    intraday_deltas: list[tuple[Any, ...]] | None = None,
) -> tuple[Decimal, Decimal, list[dict[str, str]]]:
    """Delegate to independent domain core `holding_timeline.compute_asset_intraday_pnl`."""
    from .holding_timeline import compute_asset_intraday_pnl as _impl
    return _impl(ref_price, day_bars, start_qty, intraday_deltas)


def _load_portfolio(session) -> dict[str, Any]:
    from .main import snapshot
    return snapshot(session, 'all')


def _manual_history(session):
    rows = session.scalars(select(ManualSnapshot).order_by(
        ManualSnapshot.created_at.desc(), ManualSnapshot.id.desc()))
    history = {}
    for row in rows:
        history.setdefault((row.account_id, row.symbol), []).append(row)
    return history


def _snapshot_for_day(
    history,
    row,
    cutoff,
    *,
    day_start: datetime | None = None,
    allow_archived_for_day: bool = False,
):
    for record in history.get((row['account_id'], row['symbol']), []):
        if record.as_of < cutoff:
            if not record.archived:
                return record
            if allow_archived_for_day and (day_start is None or record.as_of >= day_start):
                return record
            return None
    return None


def _parse_iso_date(val: Any) -> date | None:
    if not val:
        return None
    try:
        return date.fromisoformat(str(val).strip()[:10])
    except ValueError:
        return None


def _action_effective_nav_date(act: dict[str, Any]) -> date | None:
    """Resolve effective valuation/NAV date for an action without guessing missing dates."""
    explicit = _parse_iso_date(act.get('effective_nav_date') or act.get('nav_date'))
    if explicit is not None:
        return explicit
    occ = _parse_iso_bj(act.get('occurred_at'))
    if occ is None:
        return None
    if str(act.get('market') or '').upper() == 'FUND_CN':
        return compute_fund_cn_nav_date(occ)
    return occ.date()


def _action_flow_timestamp(act: dict[str, Any]) -> datetime | None:
    """Resolve the single timestamp where cash/external flow actually moved (never duplicated on confirm/arrival)."""
    at = act.get('action_type')
    st = act.get('settlement_status') or 'settled'
    if at in {'buy_external', 'buy_cash'}:
        return _parse_iso_bj(act.get('deducted_at') or act.get('occurred_at'))
    if at in {'sell_cash', 'sell_withdraw'}:
        if st == 'in_transit':
            return None
        return _parse_iso_bj(act.get('settled_at') or act.get('occurred_at'))
    return _parse_iso_bj(act.get('occurred_at'))


def _validate_in_transit_dca(ex: dict[str, Any]) -> str | None:
    """Validate an explicitly deducted in-transit DCA execution; returns Chinese pending-verification reason if incomplete."""
    fs = ex.get('funding_source')
    if fs not in {'external', 'cash'}:
        return '定投扣款在途记录缺少资金来源（外部转入/组合内现金），待核对，未计入在途本金与资金流'
    ded_dt = _parse_iso_bj(ex.get('deducted_at'))
    if ded_dt is None:
        return '定投扣款在途记录缺少扣款时间，待核对，未计入在途本金与资金流'
    amt = _to_decimal(ex.get('deducted_amount') or ex.get('amount'))
    if amt is None or amt <= 0:
        return '定投扣款在途记录缺少有效扣款金额，待核对'
    if str(ex.get('market') or '').upper() == 'FUND_CN':
        eff_d = _parse_iso_date(ex.get('effective_nav_date') or ex.get('effective_date'))
        if eff_d is None:
            return '场外基金定投在途记录缺少生效净值日，待核对'
    return None


def _snapshot_includes_action(
    record: ManualSnapshot,
    act: dict[str, Any],
    history_list: list[ManualSnapshot],
) -> bool:
    snap_id = act.get('snapshot_id')
    if snap_id is None:
        return False
    if record.id == snap_id:
        return True
    rec_idx = next((i for i, r in enumerate(history_list) if r.id == record.id), None)
    act_idx = next((i for i, r in enumerate(history_list) if r.id == snap_id), None)
    if rec_idx is not None and act_idx is not None:
        return rec_idx <= act_idx
    act_occ = _parse_iso_bj(act.get('occurred_at'))
    return bool(act_occ is not None and record.as_of.astimezone(BJ_TZ) >= act_occ)


def _collect_in_transit_currencies(session, owner: str, target_day: date) -> set[str]:
    """Ensure currencies that hold only in-transit subscriptions or redemption receivables stay included."""
    curs: set[str] = set()
    day_start = datetime(target_day.year, target_day.month, target_day.day, 0, 0, 0, tzinfo=BJ_TZ)
    for ex in load_dca_execs(session, owner):
        if ex.get('status') == 'in_transit' or (bool(ex.get('deducted')) and ex.get('status') not in {'confirmed', 'skipped'} and not ex.get('action_id')):
            cur = str(ex.get('currency') or '').upper()
            if cur:
                curs.add(cur)
    for act in load_position_actions(session, owner):
        if act.get('reverted') or act.get('record_only'):
            continue
        cur = str(act.get('currency') or '').upper()
        if not cur:
            continue
        st = act.get('settlement_status') or 'settled'
        if st == 'in_transit':
            curs.add(cur)
            continue
        at = act.get('action_type')
        eff_d = _action_effective_nav_date(act)
        if at in {'sell_cash', 'sell_withdraw'}:
            set_dt = _parse_iso_bj(act.get('settled_at') or act.get('occurred_at'))
            if (eff_d is not None and eff_d >= target_day) or (set_dt is not None and set_dt >= day_start):
                curs.add(cur)
        elif at in {'buy_external', 'buy_cash'} and str(act.get('market') or '').upper() == 'FUND_CN':
            ded_dt = _parse_iso_bj(act.get('deducted_at') or act.get('occurred_at'))
            if eff_d is not None and ded_dt is not None and ded_dt.date() <= target_day <= eff_d:
                curs.add(cur)
    return curs


def _collect_in_transit_needed_funds(session, owner: str, target_day: date) -> set[str]:
    """Collect CN fund codes referenced by in-transit redemptions whose confirmed proceeds await official NAV."""
    codes: set[str] = set()
    for act in load_position_actions(session, owner):
        if act.get('reverted') or act.get('record_only'):
            continue
        if act.get('action_type') not in {'sell_cash', 'sell_withdraw'}:
            continue
        if (act.get('settlement_status') or 'settled') != 'in_transit':
            continue
        if _to_decimal(act.get('amount')) is not None:
            continue
        eff_d = _action_effective_nav_date(act)
        if eff_d is not None and target_day >= eff_d:
            code = _resolve_fund_cn_code(act)
            if code:
                codes.add(code)
    return codes


def _augment_holding_view_with_day_liquidated_assets(
    session,
    owner: str,
    target_day: date,
    holding_view: dict[str, Any],
    manual_history: dict,
) -> dict[str, Any]:
    """Include manual holdings that were fully liquidated (archived=True) on target_day or effective on target_day.

    Prevents full liquidation (清仓/全部赎回) from disappearing from holding_view and creating fake principal PnL.
    """
    day_start = datetime(target_day.year, target_day.month, target_day.day, 0, 0, 0, tzinfo=BJ_TZ)
    day_end = day_start + timedelta(days=1)

    existing_rows: set[tuple[str, str]] = set()
    for a in holding_view.get('assets') or []:
        for r in a.get('rows') or []:
            if r.get('source') != 'ledger':
                existing_rows.add((str(r.get('account_id') or ''), str(r.get('symbol') or '').upper()))

    actions = [a for a in load_position_actions(session, owner) if not a.get('reverted') and not a.get('record_only')]
    sell_actions_by_pair: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for act in actions:
        if act.get('action_type') in {'sell_cash', 'sell_withdraw'}:
            pair = (str(act.get('account_id') or ''), str(act.get('symbol') or '').upper())
            sell_actions_by_pair.setdefault(pair, []).append(act)

    extra_assets: list[dict[str, Any]] = []
    for (aid, sym), hist in manual_history.items():
        if not hist:
            continue
        key_pair = (aid, sym.upper())
        if key_pair in existing_rows:
            continue
        latest = hist[0]
        if not latest.archived:
            continue
        # Only re-include if there is an actual sell/redemption action active on or after target_day
        pair_sells = sell_actions_by_pair.get(key_pair) or []
        relevant = False
        chosen_act: dict[str, Any] | None = None
        for act in pair_sells:
            eff_d = _action_effective_nav_date(act)
            occ_dt = _parse_iso_bj(act.get('occurred_at'))
            if eff_d is not None and eff_d >= target_day:
                relevant = True
                chosen_act = act
                break
            if occ_dt is not None and occ_dt >= day_start:
                relevant = True
                chosen_act = act
                break
        if not relevant:
            continue

        cur = (
            str((chosen_act or {}).get('currency') or '').upper()
            or parse_unassigned_currency(aid)
            or ''
        )
        if not cur:
            continue
        mkt = str(latest.market or (chosen_act or {}).get('market') or '').upper()
        msym = str(latest.market_symbol or (chosen_act or {}).get('market_symbol') or '').upper()
        atype = str(latest.asset_type or (chosen_act or {}).get('asset_type') or 'other')
        akey = str((chosen_act or {}).get('asset_key') or '').strip() or (
            source_free_discriminator(atype, mkt, msym, sym, cur) or f'{atype}:{mkt}:{cur}:{sym}'
        )
        extra_assets.append({
            'key': akey,
            'symbol': sym.upper(),
            'currency': cur,
            'asset_type': atype,
            'market': mkt,
            'market_symbol': msym,
            'value': '0',
            'liquidated_on_or_after_day': True,
            'rows': [{
                'source': 'manual',
                'account_id': aid,
                'symbol': sym.upper(),
                'currency': cur,
                'asset_type': atype,
                'market': mkt,
                'market_symbol': msym,
            }],
        })

    if not extra_assets:
        return holding_view
    return {
        **holding_view,
        'assets': [*(holding_view.get('assets') or []), *extra_assets],
    }


def _manual_fund_cn_day_adjustments(
    session,
    owner: str,
    account_id: str,
    symbol: str,
    target_day: date,
    record: ManualSnapshot,
    history_list: list[ManualSnapshot],
) -> dict[str, Any]:
    """Compute effective-date share adjustments and day buys/sells for a FUND_CN manual holding."""
    day_end = datetime(target_day.year, target_day.month, target_day.day, 0, 0, 0, tzinfo=BJ_TZ) + timedelta(days=1)
    start_qty_undo = Decimal(0)
    day_buy_qty = Decimal(0)
    day_buy_amount = Decimal(0)
    day_buy_fee = Decimal(0)
    day_buys: list[dict[str, Any]] = []
    day_sells: list[dict[str, Any]] = []
    has_day_activity = False

    for act in load_position_actions(session, owner):
        if act.get('reverted') or act.get('record_only'):
            continue
        if act.get('account_id') != account_id or str(act.get('symbol') or '').upper() != symbol.upper():
            continue
        at = act.get('action_type')
        if at not in {'buy_external', 'buy_cash', 'sell_cash', 'sell_withdraw'}:
            continue
        if act.get('snapshot_id') is None:
            continue
        eff_d = _action_effective_nav_date(act)
        if eff_d is None:
            continue
        q = _to_decimal(act.get('quantity')) or Decimal(0)
        if q <= 0:
            continue
        signed_q = q if at in {'buy_external', 'buy_cash'} else -q
        included = _snapshot_includes_action(record, act, history_list)

        if eff_d > target_day:
            if included:
                start_qty_undo += signed_q
        elif eff_d == target_day:
            has_day_activity = True
            if included:
                start_qty_undo += signed_q
            fee = _to_decimal(act.get('fee')) or Decimal(0)
            amt = _to_decimal(act.get('amount'))
            px = _to_decimal(act.get('price'))
            occ_raw = act.get('occurred_at')
            occ_dt = _parse_iso_bj(occ_raw)
            has_intraday_time = bool(
                occ_dt is not None
                and occ_dt.date() == target_day
                and isinstance(occ_raw, str)
                and ('T' in occ_raw or ' ' in occ_raw)
            )
            occ_iso = occ_dt.isoformat() if occ_dt is not None else (str(occ_raw) if occ_raw else None)
            if at in {'buy_external', 'buy_cash'}:
                eff_amt = amt if amt is not None else ((q * px) if px is not None else Decimal(0))
                day_buy_qty += q
                day_buy_amount += eff_amt
                day_buy_fee += fee
                day_buys.append({
                    'id': act.get('id'),
                    'action_type': at,
                    'qty': q,
                    'price': px,
                    'amount': eff_amt,
                    'fee': fee,
                    'occurred_at': occ_iso,
                    'has_intraday_time': has_intraday_time,
                })
            else:
                st = act.get('settlement_status') or 'settled'
                set_dt = None if st == 'in_transit' else _parse_iso_bj(act.get('settled_at') or act.get('occurred_at'))
                settled_today = (st == 'settled') and (set_dt is not None) and (set_dt < day_end)
                day_sells.append({
                    'id': act.get('id'),
                    'action_type': at,
                    'qty': q,
                    'price': px,
                    'amount': amt,
                    'fee': fee,
                    'settled_today': settled_today,
                    'occurred_at': occ_iso,
                    'has_intraday_time': has_intraday_time,
                })

    return {
        'start_qty_undo': start_qty_undo,
        'day_buy_qty': day_buy_qty,
        'day_buy_amount': day_buy_amount,
        'day_buy_fee': day_buy_fee,
        'day_buys': day_buys,
        'day_sells': day_sells,
        'has_day_activity': has_day_activity,
    }


def _evaluate_fund_cn_day_position(
    *,
    start_qty: Decimal,
    ref_nav: Decimal,
    cur_nav: Decimal,
    adj: dict[str, Any],
) -> tuple[Decimal, Decimal, Decimal, Decimal, dict[str, Decimal]]:
    """Delegate to independent domain core `holding_timeline.evaluate_fund_cn_day_position`."""
    from .holding_timeline import evaluate_fund_cn_day_position as _impl
    return _impl(start_qty=start_qty, ref_nav=ref_nav, cur_nav=cur_nav, adj=adj)


def _normalize_fund_cn_adj_events(
    adj: dict[str, Any],
    target_day: date,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Normalize buys and sells from `adj`, extracting valid intraday timestamps when present."""
    raw_buys = adj.get('day_buys')
    buys: list[dict[str, Any]] = []
    if raw_buys is not None:
        for b in raw_buys:
            occ_dt = _parse_iso_bj(b.get('occurred_at')) if b.get('has_intraday_time') else None
            ev_ts = int(occ_dt.timestamp()) if (occ_dt is not None and occ_dt.date() == target_day) else None
            buys.append({**b, '_ev_ts': ev_ts})
    else:
        b_qty = adj.get('day_buy_qty') or Decimal(0)
        b_amt = adj.get('day_buy_amount') or Decimal(0)
        b_fee = adj.get('day_buy_fee') or Decimal(0)
        if b_qty != 0 or b_amt != 0 or b_fee != 0:
            buys.append({
                'qty': b_qty, 'amount': b_amt, 'fee': b_fee,
                'has_intraday_time': False, '_ev_ts': None,
            })

    sells: list[dict[str, Any]] = []
    for s in adj.get('day_sells') or []:
        occ_dt = _parse_iso_bj(s.get('occurred_at')) if s.get('has_intraday_time') else None
        ev_ts = int(occ_dt.timestamp()) if (occ_dt is not None and occ_dt.date() == target_day) else None
        sells.append({**s, '_ev_ts': ev_ts})
    return buys, sells


def _slice_fund_cn_adj_at(
    adj: dict[str, Any],
    buys: list[dict[str, Any]],
    sells: list[dict[str, Any]],
    ts: int,
    *,
    include_daily: bool = True,
) -> dict[str, Any]:
    """Slice cumulative active effective-day buys/sells at `ts` without future lookahead."""
    active_buys = [
        b for b in buys
        if (b['_ev_ts'] is None and include_daily) or (b['_ev_ts'] is not None and b['_ev_ts'] <= ts)
    ]
    active_sells = [
        s for s in sells
        if (s['_ev_ts'] is None and include_daily) or (s['_ev_ts'] is not None and s['_ev_ts'] <= ts)
    ]
    b_qty = Decimal(0)
    b_amt = Decimal(0)
    b_fee = Decimal(0)
    for b in active_buys:
        q = b.get('qty') or Decimal(0)
        amt = b.get('amount')
        px = b.get('price')
        b_qty += q
        b_amt += amt if amt is not None else ((q * px) if px is not None else Decimal(0))
        b_fee += b.get('fee') or Decimal(0)
    return {
        'start_qty_undo': adj.get('start_qty_undo') or Decimal(0),
        'day_buy_qty': b_qty,
        'day_buy_amount': b_amt,
        'day_buy_fee': b_fee,
        'day_sells': active_sells,
        'has_day_activity': bool(active_buys or active_sells),
    }


def evaluate_fund_cn_intraday_timeline(
    *,
    target_day: date,
    start_qty: Decimal,
    base_nav: Decimal,
    ratio: Decimal,
    ex_div: Decimal,
    proxy_ref_price: Decimal | None,
    intraday_points: list[dict[str, Any]],
    adj: dict[str, Any],
    is_today: bool,
    now_bj: datetime,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Build strictly future-free timeline points, subportfolio points, and cumulative-diff capital flows for FUND_CN.

    Guarantees:
    - Actions with explicit timestamps on `target_day` NEVER take effect on earlier bars; an explicit point + flow
      is injected at the action timestamp using then-known NAV (`<= action_ts`, never future lookahead).
    - Daily-rule actions (without intraday time, or effective from prior-day post-cutoff) follow the daily rule.
    - Cumulative capital flow equals `close_v - open_v - pnl` at EVERY point, emitting incremental delta flows so
      unpriced redemptions tracking changing NAV never create FX jumps or undershoots on intermediate bars.
    """
    day_start_ts = int(datetime(target_day.year, target_day.month, target_day.day, 0, 0, tzinfo=BJ_TZ).timestamp())
    day_end_ts = day_start_ts + 86400
    now_ts = int(now_bj.timestamp())
    upper_ts = min(now_ts, day_end_ts - 1) if is_today else (day_end_ts - 1)

    bar_nav_map: dict[int, Decimal] = {}
    for pt in intraday_points:
        pt_ts = int(pt['ts'])
        if pt_ts < day_start_ts or pt_ts > upper_ts:
            continue
        px_bar = _to_decimal(pt.get('proxy_price'))
        if px_bar is not None and proxy_ref_price is not None and proxy_ref_price > 0:
            with localcontext() as ctx:
                ctx.prec = 36
                bar_ret = (px_bar + ex_div) / proxy_ref_price - Decimal('1')
                bar_nav_exact = base_nav * (Decimal('1') + bar_ret * ratio)
        else:
            bar_nav_exact = _to_decimal(pt.get('price')) or base_nav
        bar_nav_map[pt_ts] = bar_nav_exact

    buys, sells = _normalize_fund_cn_adj_events(adj, target_day)
    ev_ts_set: set[int] = set()
    for b in buys:
        if b['_ev_ts'] is not None and day_start_ts <= b['_ev_ts'] <= upper_ts:
            ev_ts_set.add(b['_ev_ts'])
    for s in sells:
        if s['_ev_ts'] is not None and day_start_ts <= s['_ev_ts'] <= upper_ts:
            ev_ts_set.add(s['_ev_ts'])

    all_ts = sorted(set(bar_nav_map.keys()) | ev_ts_set)
    if not all_ts:
        return [], [], []

    known_nav = base_nav
    prev_cum_flow = Decimal(0)
    timeline_pts: list[dict[str, Any]] = []
    sub_pts: list[dict[str, Any]] = []
    sub_flows: list[dict[str, Any]] = []

    for ts in all_ts:
        is_bar = ts in bar_nav_map
        if is_bar:
            known_nav = bar_nav_map[ts]
        t_str = datetime.fromtimestamp(ts, timezone.utc).astimezone(BJ_TZ).strftime('%H:%M')
        adj_ts = _slice_fund_cn_adj_at(adj, buys, sells, ts, include_daily=True)
        open_v, pt_close_v, pt_pnl, _, _ = _evaluate_fund_cn_day_position(
            start_qty=start_qty, ref_nav=base_nav, cur_nav=known_nav, adj=adj_ts
        )
        _, _, pt_pnl_no_est, _, _ = _evaluate_fund_cn_day_position(
            start_qty=start_qty, ref_nav=base_nav, cur_nav=base_nav, adj=adj_ts
        )
        cum_flow = pt_close_v - open_v - pt_pnl
        delta_flow = cum_flow - prev_cum_flow
        prev_cum_flow = cum_flow

        pnl_str = _fmt_money(pt_pnl, 6) or '0'
        pnl_no_est_str = _fmt_money(pt_pnl_no_est, 6) or '0'
        timeline_pts.append({
            'ts': ts,
            't': t_str,
            'price': _fmt_money(known_nav, 6) or '0',
            'pnl': pnl_str,
            'pnl_no_est': pnl_no_est_str,
        })
        sub_pts.append({
            'ts': ts,
            't': t_str,
            'val': _fmt_money(pt_close_v, 6) or '0',
            'pnl': pnl_str,
            'pnl_no_est': pnl_no_est_str,
            'is_trade': not is_bar,
        })
        if delta_flow != 0:
            sub_flows.append({
                'ts': ts,
                't': t_str,
                'amount': _fmt_money(delta_flow, 6) or '0',
            })

    return timeline_pts, sub_pts, sub_flows


def _compute_day_in_transit_state(
    session,
    owner: str,
    currency: str,
    target_day: date,
    *,
    fund_navs_by_code: dict[str, list[tuple[date, Decimal]]] | None = None,
    effective_day_sell_proceeds: dict[str, Decimal] | None = None,
) -> dict[str, Any]:
    """Compute in-transit subscriptions, redemption receivables, and pending-verification warnings for (currency, target_day).

    Strict P0 invariants:
    1. Auto-generated DCA executions (`pending`/`awaiting_nav` with `deducted=False`) NEVER create assets or flows!
    2. Explicitly deducted subscriptions retain principal in `in_transit` without taking market gain/loss.
    3. Redemptions stop market exposure after `effective_nav_date`, sit in `receivable` until arrival, and never duplicate on arrival.
    4. Any explicitly-deducted or in-transit record missing funding source / effective date / proceeds is flagged in
       `pending_verification` and NEVER guessed.
    """
    cur = currency.upper()
    day_start = datetime(target_day.year, target_day.month, target_day.day, 0, 0, 0, tzinfo=BJ_TZ)
    day_end = day_start + timedelta(days=1)

    sub_open = Decimal(0)
    sub_close = Decimal(0)
    rec_open = Decimal(0)
    rec_close = Decimal(0)
    in_transit_items: list[dict[str, Any]] = []
    pending_verification: list[dict[str, Any]] = []

    # 1. Explicitly-deducted DCA executions (BEFORE confirmation into a position_action)
    for ex in load_dca_execs(session, owner):
        if str(ex.get('currency') or '').upper() != cur:
            continue
        status = ex.get('status')
        if status in {'confirmed', 'skipped'} or ex.get('action_id'):
            continue
        # CRITICAL NEGATIVE RULE: auto-generated `pending` / `awaiting_nav` without explicit deduction evidence are schedule-only!
        is_explicit_deducted = (status == 'in_transit') or bool(ex.get('deducted'))
        if not is_explicit_deducted:
            continue

        err = _validate_in_transit_dca(ex)
        if err is not None:
            pending_verification.append({
                'id': ex.get('id'),
                'kind': 'dca_in_transit',
                'symbol': ex.get('symbol') or '',
                'currency': cur,
                'amount': ex.get('deducted_amount') or ex.get('amount'),
                'reason': err,
            })
            continue

        ded_dt = _parse_iso_bj(ex.get('deducted_at'))
        amt = _to_decimal(ex.get('deducted_amount') or ex.get('amount')) or Decimal(0)
        assert ded_dt is not None
        if target_day < ded_dt.date():
            continue
        if target_day == ded_dt.date():
            sub_close += amt
        else:
            sub_open += amt
            sub_close += amt
        in_transit_items.append({
            'id': ex.get('id'),
            'kind': 'subscription',
            'source': 'dca_in_transit',
            'symbol': ex.get('symbol') or '',
            'currency': cur,
            'funding_source': ex.get('funding_source'),
            'deducted_at': ded_dt.isoformat(),
            'effective_nav_date': ex.get('effective_nav_date') or ex.get('effective_date'),
            'amount': _fmt_money(amt, 6) or '0',
            'status': 'in_transit',
        })

    # 2. Structured position actions (in-transit subscriptions, cross-day T+1 subscriptions, redemption receivables)
    for act in load_position_actions(session, owner):
        if act.get('reverted') or act.get('record_only'):
            continue
        if str(act.get('currency') or '').upper() != cur:
            continue
        at = act.get('action_type')
        st = act.get('settlement_status') or 'settled'
        mkt = str(act.get('market') or '').upper()

        if at not in {'buy_external', 'buy_cash', 'sell_cash', 'sell_withdraw', 'baseline_correction'}:
            pending_verification.append({
                'id': act.get('id'),
                'kind': 'position_action',
                'symbol': act.get('symbol') or '',
                'currency': cur,
                'amount': act.get('amount'),
                'reason': '仓位变动记录缺少有效资金来源或方向（无法区分外部转入/内部现金/赎回），待核对',
            })
            continue

        if at in {'buy_external', 'buy_cash'}:
            ded_dt = _parse_iso_bj(act.get('deducted_at') or act.get('occurred_at'))
            eff_d = _action_effective_nav_date(act)
            amt_raw = _to_decimal(act.get('amount'))
            fee = _to_decimal(act.get('fee')) or Decimal(0)
            outlay = (amt_raw + fee) if (amt_raw is not None and amt_raw > 0) else None
            if st == 'in_transit':
                missing_parts: list[str] = []
                if ded_dt is None:
                    missing_parts.append('扣款时间')
                if outlay is None:
                    missing_parts.append('扣款金额')
                if mkt == 'FUND_CN' and eff_d is None:
                    missing_parts.append('生效净值日')
                if missing_parts:
                    pending_verification.append({
                        'id': act.get('id'),
                        'kind': 'subscription_in_transit',
                        'symbol': act.get('symbol') or '',
                        'currency': cur,
                        'amount': act.get('amount'),
                        'reason': f'在途申购记录缺少{"、".join(missing_parts)}，待核对，未计入在途本金与资金流',
                    })
                    continue
                assert ded_dt is not None and outlay is not None
                if target_day < ded_dt.date():
                    continue
                if target_day == ded_dt.date():
                    sub_close += outlay
                else:
                    sub_open += outlay
                    sub_close += outlay
                in_transit_items.append({
                    'id': act.get('id'),
                    'kind': 'subscription',
                    'source': 'position_action',
                    'symbol': act.get('symbol') or '',
                    'currency': cur,
                    'funding_source': 'external' if at == 'buy_external' else 'cash',
                    'deducted_at': ded_dt.isoformat(),
                    'effective_nav_date': eff_d.isoformat() if eff_d else None,
                    'amount': _fmt_money(outlay, 6) or '0',
                    'status': 'in_transit',
                })
            elif mkt == 'FUND_CN' and ded_dt is not None and eff_d is not None and outlay is not None:
                # Cross-day subscription (e.g. submitted after 15:00 -> deducted on T, effective NAV on T+1)
                if ded_dt.date() <= target_day < eff_d:
                    if target_day == ded_dt.date():
                        sub_close += outlay
                    else:
                        sub_open += outlay
                        sub_close += outlay
                    in_transit_items.append({
                        'id': act.get('id'),
                        'kind': 'subscription',
                        'source': 'position_action_t1',
                        'symbol': act.get('symbol') or '',
                        'currency': cur,
                        'funding_source': 'external' if at == 'buy_external' else 'cash',
                        'deducted_at': ded_dt.isoformat(),
                        'effective_nav_date': eff_d.isoformat(),
                        'amount': _fmt_money(outlay, 6) or '0',
                        'status': 'in_transit',
                    })
                elif target_day == eff_d and ded_dt.date() < eff_d:
                    sub_open += outlay

        elif at in {'sell_cash', 'sell_withdraw'}:
            eff_d = _action_effective_nav_date(act)
            set_dt = None if st == 'in_transit' else _parse_iso_bj(act.get('settled_at') or act.get('occurred_at'))
            qty = _to_decimal(act.get('quantity'))
            amt_raw = _to_decimal(act.get('amount'))
            fee = _to_decimal(act.get('fee')) or Decimal(0)

            net_proceeds: Decimal | None = None
            if amt_raw is not None and amt_raw > 0:
                net_proceeds = max(Decimal(0), amt_raw - fee)
            elif act.get('id') and effective_day_sell_proceeds and str(act['id']) in effective_day_sell_proceeds:
                net_proceeds = effective_day_sell_proceeds[str(act['id'])]
            elif mkt == 'FUND_CN' and eff_d is not None and qty is not None and qty > 0 and fund_navs_by_code:
                fcode = _resolve_fund_cn_code(act)
                if fcode and fcode in fund_navs_by_code:
                    nav_map = dict(fund_navs_by_code[fcode])
                    if eff_d in nav_map:
                        net_proceeds = max(Decimal(0), qty * nav_map[eff_d] - fee)

            if st == 'in_transit':
                missing_parts = []
                if eff_d is None:
                    missing_parts.append('生效净值日')
                if qty is None or qty <= 0:
                    missing_parts.append('赎回份额')
                if missing_parts:
                    pending_verification.append({
                        'id': act.get('id'),
                        'kind': 'redemption_in_transit',
                        'symbol': act.get('symbol') or '',
                        'currency': cur,
                        'amount': act.get('amount'),
                        'reason': f'在途赎回记录缺少{"、".join(missing_parts)}，待核对，未计入应收款',
                    })
                    continue
                if eff_d is not None and target_day > eff_d and net_proceeds is None:
                    pending_verification.append({
                        'id': act.get('id'),
                        'kind': 'redemption_in_transit',
                        'symbol': act.get('symbol') or '',
                        'currency': cur,
                        'amount': None,
                        'reason': f'赎回（生效日 {eff_d.isoformat()}）缺少确认金额且尚未获取到生效日正式净值，待核对，未猜测应收金额',
                    })
                    continue

            if eff_d is None or target_day < eff_d:
                continue

            if target_day == eff_d:
                not_arrived_by_end = (st == 'in_transit') or (set_dt is None) or (set_dt >= day_end)
                if not_arrived_by_end and net_proceeds is not None:
                    rec_close += net_proceeds
                    in_transit_items.append({
                        'id': act.get('id'),
                        'kind': 'receivable',
                        'source': 'redemption',
                        'symbol': act.get('symbol') or '',
                        'currency': cur,
                        'destination': 'cash' if at == 'sell_cash' else 'external',
                        'effective_nav_date': eff_d.isoformat(),
                        'amount': _fmt_money(net_proceeds, 6) or '0',
                        'status': 'in_transit',
                    })
            else:  # target_day > eff_d
                if net_proceeds is None:
                    continue
                if st == 'in_transit' or set_dt is None or set_dt >= day_end:
                    rec_open += net_proceeds
                    rec_close += net_proceeds
                    in_transit_items.append({
                        'id': act.get('id'),
                        'kind': 'receivable',
                        'source': 'redemption',
                        'symbol': act.get('symbol') or '',
                        'currency': cur,
                        'destination': 'cash' if at == 'sell_cash' else 'external',
                        'effective_nav_date': eff_d.isoformat(),
                        'amount': _fmt_money(net_proceeds, 6) or '0',
                        'status': 'in_transit',
                    })
                elif day_start <= set_dt < day_end:
                    # Proceeds arrived TODAY: leaves receivable at arrival (rec_open -> 0), enters cash/withdrawal ONCE!
                    rec_open += net_proceeds

    return {
        'sub_open': sub_open,
        'sub_close': sub_close,
        'rec_open': rec_open,
        'rec_close': rec_close,
        'in_transit_open': sub_open + rec_open,
        'in_transit_close': sub_close + rec_close,
        'in_transit_items': in_transit_items,
        'pending_verification': pending_verification,
    }


def _upsert_setting(session, key: str, value: dict[str, Any]) -> None:
    stmt = (
        pg_insert(Setting)
        .values(key=key, value=value)
        .on_conflict_do_update(index_elements=[Setting.key], set_={'value': value})
    )
    session.execute(stmt)


CALENDAR_SCHEMA_VERSION = 3


def _should_skip_existing(existing: dict[str, Any] | None, target_day: date, today: date, force: bool) -> bool:
    if force or existing is None or existing.get('schema') != CALENDAR_SCHEMA_VERSION:
        return False
    # Never skip a day that ran in calendar-degraded mode (settlement forbidden until official calendar covers it)
    if existing.get('calendar_degraded') or (existing.get('settlement_allowed') is False):
        return False
    # Never skip a day that still contains proxy-estimated funds, in-transit balances, or pending verification items
    if existing.get('has_proxy_estimate') or existing.get('pending_verification'):
        return False
    if (_to_decimal(existing.get('in_transit_close')) or Decimal(0)) > 0:
        return False
    stamp = _parse_iso_bj(existing.get('updated_at'))
    if target_day >= today or (stamp and stamp.date() == target_day + timedelta(days=1) and stamp.hour == 0):
        return False
    return existing.get('status') in {'final', 'closed'} and int(existing.get('missing_count') or 0) == 0


def _is_better_result(new_doc: dict[str, Any], old_doc: dict[str, Any] | None) -> bool:
    if old_doc is None or old_doc.get('schema') != CALENDAR_SCHEMA_VERSION:
        return True
    # Official NAV settlement always supersedes proxy estimate
    if old_doc.get('has_proxy_estimate') and not new_doc.get('has_proxy_estimate') and int(new_doc.get('missing_count') or 0) == 0:
        return True
    old_cov = int(old_doc.get('covered_count') or 0) + int(old_doc.get('closed_count') or 0)
    new_cov = int(new_doc.get('covered_count') or 0) + int(new_doc.get('closed_count') or 0)
    if old_cov > new_cov and (new_doc.get('missing_count') or new_doc.get('date', '') < bj_today().isoformat()):
        return False
    return True


def _ledger_cash_change(ev, currency: str, *, include_opening: bool = False) -> Decimal:
    """Match domain.compute. Opening cash belongs to the start of its first day."""
    qty = _to_decimal(ev.quantity) or Decimal(0)
    if ev.kind == 'OPENING':
        return qty if include_opening and ev.symbol == currency else Decimal(0)
    if ev.kind in {'DIVIDEND', 'DEPOSIT'}:
        return qty
    if ev.kind in {'FEE', 'WITHDRAWAL'}:
        return -qty
    if ev.kind in {'BUY', 'SELL'}:
        fee = (_to_decimal(ev.fee) or Decimal(0)) if ev.fee_currency == currency else Decimal(0)
        gross = qty * (_to_decimal(ev.price) or Decimal(0))
        return (gross if ev.kind == 'SELL' else -gross) - fee
    return Decimal(0)


def _day_cash_components(session, owner, currency, start, end):
    amounts = dict.fromkeys(('dividends', 'standalone_fees', 'withholding_tax', 'trade_fees', 'opening_cash'), Decimal(0))
    for ev in session.scalars(select(Event).where(
        Event.owner_id == owner, Event.active == 1, Event.currency == currency,
        Event.occurred_at >= start, Event.occurred_at < end,
    )):
        if ev.kind == 'DIVIDEND':
            amounts['dividends'] += ev.quantity
        elif ev.kind == 'FEE':
            amounts['standalone_fees'] += ev.quantity
            if (ev.evidence or {}).get('sub_kind') == 'withholding_tax':
                amounts['withholding_tax'] += ev.quantity
        elif ev.kind == 'OPENING' and ev.symbol == currency:
            amounts['opening_cash'] += ev.quantity
        elif ev.kind in {'BUY', 'SELL'} and ev.fee_currency == currency:
            amounts['trade_fees'] += ev.fee
    return amounts


def _collect_day_ledger_trade_fees_by_acct_sym(
    session,
    owner: str,
    currency: str,
    start: datetime,
    end: datetime,
) -> dict[tuple[str, str], tuple[Decimal, list[str]]]:
    """Collect active same-currency ledger cash trade commissions grouped by `(account_id, SYMBOL)`."""
    by_key: dict[tuple[str, str], list[Any]] = {}
    for ev in session.scalars(select(Event).where(
        Event.owner_id == owner,
        Event.active == 1,
        Event.currency == currency,
        Event.occurred_at >= start,
        Event.occurred_at < end,
        Event.kind.in_(['BUY', 'SELL']),
        Event.fee_currency == currency,
    )):
        fee_val = ev.fee if ev.fee is not None else Decimal(0)
        if fee_val == 0:
            continue
        k = (str(ev.account_id or ''), str(ev.symbol or '').strip().upper())
        slot = by_key.setdefault(k, [Decimal(0), []])
        slot[0] += fee_val
        slot[1].append(f'ev:{ev.id}')
    return {k: (v[0], sorted(set(v[1]))) for k, v in by_key.items()}


def _collect_cash_delta_in_window(
    session,
    owner: str,
    currency: str,
    start_dt: datetime,
    end_dt: datetime | None,
) -> Decimal:
    """Total cash balance change within [start_dt, end_dt) (or [start_dt, +inf) if end_dt is None).

    Anchors buy_cash to `deducted_at` (never double-counted on share confirmation) and sell_cash to
    `settled_at` (never credited before cash arrival, never duplicated after arrival).
    Auto-generated un-deducted DCA executions (`pending`/`awaiting_nav`) have ZERO cash delta.
    """
    cur = currency.upper()
    delta = Decimal(0)

    ev_query = (
        select(Event)
        .where(
            Event.active == 1,
            Event.currency == cur,
            Event.occurred_at >= start_dt,
            Event.owner_id == owner,
            Event.kind.in_(['DEPOSIT', 'WITHDRAWAL', 'BUY', 'SELL', 'DIVIDEND', 'FEE', 'OPENING']),
        )
        .order_by(Event.occurred_at.asc())
    )
    if end_dt is not None:
        ev_query = ev_query.where(Event.occurred_at < end_dt)
    for ev in session.scalars(ev_query).all():
        delta += _ledger_cash_change(ev, cur, include_opening=end_dt is None)

    for act in load_position_actions(session, owner):
        if act.get('reverted') or act.get('record_only'):
            continue
        if str(act.get('currency') or '').upper() != cur:
            continue
        at = act.get('action_type')
        if at not in {'buy_external', 'buy_cash', 'sell_cash', 'sell_withdraw', 'baseline_correction'}:
            continue
        anchor_dt = _action_flow_timestamp(act)
        if anchor_dt is None or anchor_dt < start_dt or (end_dt is not None and anchor_dt >= end_dt):
            continue
        cd = _to_decimal(act.get('cash_delta')) or Decimal(0)
        if cd == 0 and at == 'buy_cash' and act.get('already_deducted'):
            cd = _to_decimal(act.get('deducted_cash_delta')) or Decimal(0)
        delta += cd

    # Explicitly-deducted in-transit cash-funded DCA executions (before confirmation into position_action)
    for ex in load_dca_execs(session, owner):
        if str(ex.get('currency') or '').upper() != cur:
            continue
        if ex.get('status') in {'confirmed', 'skipped'} or ex.get('action_id'):
            continue
        if not ((ex.get('status') == 'in_transit') or bool(ex.get('deducted'))):
            continue
        if _validate_in_transit_dca(ex) is not None:
            continue
        if ex.get('funding_source') != 'cash':
            continue
        ded_dt = _parse_iso_bj(ex.get('deducted_at'))
        if ded_dt is None or ded_dt < start_dt or (end_dt is not None and ded_dt >= end_dt):
            continue
        cd = _to_decimal(ex.get('cash_delta'))
        if cd is None or cd == 0:
            amt = _to_decimal(ex.get('deducted_amount') or ex.get('amount')) or Decimal(0)
            cd = -amt
        delta += cd

    return delta


def _collect_day_cash_delta(
    session,
    owner: str,
    currency: str,
    day_start: datetime,
    day_end: datetime,
) -> Decimal:
    """Total cash balance change within [day_start, day_end) from ledger events, position_actions & deducted DCA."""
    return _collect_cash_delta_in_window(session, owner, currency, day_start, day_end)


def _collect_cash_delta_after(
    session,
    owner: str,
    currency: str,
    after_dt: datetime,
) -> Decimal:
    """Total cash balance change strictly at or after `after_dt` (used to reconstruct historical day cash_close)."""
    return _collect_cash_delta_in_window(session, owner, currency, after_dt, None)


def _cn_trading_days_between(start_exclusive: date, end_exclusive: date) -> list[date]:
    """Return all actual A-share (CN_SH) trading days strictly between start_exclusive and end_exclusive.

    Uses the real CN_SH exchange calendar so weekends and official Chinese holidays are excluded,
    while any genuine missing trading day is caught and never silently skipped.
    """
    if end_exclusive <= start_exclusive + timedelta(days=1):
        return []
    days: list[date] = []
    cur = start_exclusive + timedelta(days=1)
    while cur < end_exclusive:
        if is_market_trading_day('CN_SH', cur):
            days.append(cur)
        cur += timedelta(days=1)
    return days


def fx_effective_cutoff_bj(
    fx_open_doc: dict[str, Any] | None,
    fx_close_doc: dict[str, Any] | None,
    target_day: date,
) -> datetime | None:
    """Determine the Beijing timestamp when `fx_close_doc` rates became available on `target_day`.

    Returns None when rates_close == rates_open (no intraday FX step).
    Never back-applies an end-of-day/later FX fix to early-morning timestamps.
    """
    rates_open = (fx_open_doc or {}).get('rates') or {}
    rates_close = (fx_close_doc or {}).get('rates') or {}
    if not rates_close or rates_close == rates_open:
        return None
    day_str = target_day.isoformat()
    if (fx_close_doc or {}).get('fx_as_of_date') and str(fx_close_doc.get('fx_as_of_date')) < day_str:
        return None
    for field in ('as_of', 'fetched_at'):
        dt = _parse_iso_bj((fx_close_doc or {}).get(field))
        if dt is not None and dt.date() == target_day:
            # Ignore synthetic 00:00:00 UTC/BJ midnight date-only markers (e.g. ECB daily close)
            if not (dt.hour == 0 and dt.minute == 0 and dt.second == 0) and not (dt.hour == 8 and dt.minute == 0 and dt.second == 0):
                return dt
    # Daily EOD fix without intraday timestamp -> effective at end of day (23:59 BJ), never at 00:00
    return datetime(target_day.year, target_day.month, target_day.day, 23, 59, 0, tzinfo=BJ_TZ)


def compute_fund_cn_proxy_valuation(
    *,
    proxy_sym: str,
    ratio: Decimal,
    prev_nav_date: date,
    prev_nav: Decimal,
    start_qty: Decimal,
    target_day: date,
    p_bars: list[tuple[datetime, Decimal]],
    p_prev_close: Decimal | None,
    allow_event_fetch: bool = True,
) -> dict[str, Any]:
    """Shared ETF-feeder proxy valuation engine (used by both PnL calendar & live portfolio chart).

    Implements Section 3 & 4 of 组合实时收益图方案_v1.md:
    - Unadjusted raw price P + verified ex-dividend D: proxy_ret = (P + D) / P0 - 1
    - est_nav_exact = base_nav * (1 + w * proxy_ret), w = ratio (model assumption, default 0.95)
    - Pauses proxy on split/dividend conflict or anomalous jump (>12%) without dividend basis
    - Strictly checks EVERY A-share trading day between prev_nav_date and target_day via CN_SH calendar:
      weekends & official holidays are skipped, while ANY missing intermediate trading day immediately
      freezes/pauses proxy chaining (never silently skipping an intermediate trading day or its ex-dividend!).
    - Produces intraday points matching closing asset_pnl with unrounded Decimal reconciliation.
    """
    # Group proxy bars by Beijing trading day
    bars_by_day: dict[date, list[tuple[datetime, Decimal]]] = {}
    for dt_bj, px in p_bars:
        bars_by_day.setdefault(dt_bj.date(), []).append((dt_bj, px))

    base_nav = prev_nav
    base_nav_date = prev_nav_date
    chained_days = 0

    # Enumerate ALL required CN trading days strictly between prev_nav_date and target_day
    required_mid_days = _cn_trading_days_between(prev_nav_date, target_day)
    chained_prev_close: Decimal | None = None

    if required_mid_days:
        # Must have closing benchmark from prev_nav_date before chaining intermediate trading days
        if prev_nav_date in bars_by_day:
            prev_day_close: Decimal | None = bars_by_day[prev_nav_date][-1][1]
        elif p_prev_close is not None and p_prev_close > 0 and not any(d < prev_nav_date for d in bars_by_day):
            prev_day_close = p_prev_close
        else:
            return {
                'ok': False,
                'paused': True,
                'reason': f'前序净值滞后且缺少基准交易日 {prev_nav_date.isoformat()} 的目标 ETF ({proxy_sym}) 收盘行情，已冻结代理估值',
            }

        for mid_day in required_mid_days:
            if mid_day not in bars_by_day:
                return {
                    'ok': False,
                    'paused': True,
                    'reason': f'前序净值滞后且缺少中间交易日 {mid_day.isoformat()} 的目标 ETF ({proxy_sym}) 行情，已冻结代理估值待核对',
                }
            ev_mid = get_etf_corporate_action(proxy_sym, mid_day, allow_fetch=allow_event_fetch)
            if ev_mid['conflict']:
                return {'ok': False, 'paused': True, 'reason': ev_mid['reason']}
            mid_close = bars_by_day[mid_day][-1][1]
            with localcontext() as ctx:
                ctx.prec = 36
                mid_ret = (mid_close + ev_mid['dividend']) / prev_day_close - Decimal('1')
                if ev_mid['dividend'] == 0 and abs(mid_ret) > _ANOMALOUS_ETF_RETURN_THRESHOLD:
                    return {
                        'ok': False,
                        'paused': True,
                        'reason': f'目标 ETF ({proxy_sym}) 在 {mid_day.isoformat()} 出现异常跳变且无除息依据，已暂停串联估值',
                    }
                base_nav = base_nav * (Decimal('1') + mid_ret * ratio)
            prev_day_close = mid_close
            base_nav_date = mid_day
            chained_days += 1
        chained_prev_close = prev_day_close
    else:
        # No intermediate CN trading days (e.g. consecutive trading days, weekend, or CN holiday).
        # Verify reference close comes from prev_nav_date (not a stale earlier date when prev_nav_date is missing!).
        if prev_nav_date in bars_by_day:
            chained_prev_close = bars_by_day[prev_nav_date][-1][1]
        elif any(d < prev_nav_date for d in bars_by_day) and target_day in bars_by_day:
            return {
                'ok': False,
                'paused': True,
                'reason': f'缺少基准交易日 {prev_nav_date.isoformat()} 的目标 ETF ({proxy_sym}) 收盘行情，已冻结代理估值',
            }

    # Check today's (target_day) corporate action (dividend / split / conflict)
    ev_today = get_etf_corporate_action(proxy_sym, target_day, allow_fetch=allow_event_fetch)
    if ev_today['conflict']:
        return {'ok': False, 'paused': True, 'reason': ev_today['reason']}
    div_d: Decimal = ev_today['dividend']

    p_ref_sliced, p_day_bars = _slice_day_bars(p_bars, target_day, fallback_prev_close=p_prev_close)
    p_ref = chained_prev_close if chained_prev_close is not None else p_ref_sliced
    if not p_day_bars or p_ref is None or p_ref <= 0:
        # Before A-share open (00:00-09:30) or market holiday: carry base_nav cleanly with 0 intraday change
        base_nav_q = base_nav.quantize(Decimal('0.0001'))
        return {
            'ok': True,
            'paused': False,
            'has_intraday_bars': False,
            'base_nav': base_nav,
            'base_nav_date': base_nav_date.isoformat(),
            'official_nav_date': prev_nav_date.isoformat(),
            'chained_days': chained_days,
            'est_nav': base_nav_q,
            'est_nav_exact': base_nav,
            'asset_pnl': Decimal(0),
            'proxy_ref_price': p_ref,
            'proxy_last_price': p_ref,
            'proxy_last_time': None,
            'proxy_ret': Decimal(0),
            'proxy_raw_ret': Decimal(0),
            'ret_pct': Decimal('0.00'),
            'raw_ret_pct': Decimal('0.00'),
            'ex_div': div_d,
            'ex_div_source': ev_today['source'],
            'ex_div_evidence_url': ev_today['evidence_url'],
            'intraday_points': [],
        }

    p_last_dt, p_last = p_day_bars[-1]
    with localcontext() as ctx:
        ctx.prec = 36
        proxy_raw_ret = p_last / p_ref - Decimal('1')
        proxy_ret = (p_last + div_d) / p_ref - Decimal('1')
        if div_d == 0 and abs(proxy_ret) > _ANOMALOUS_ETF_RETURN_THRESHOLD:
            return {
                'ok': False,
                'paused': True,
                'reason': f'目标 ETF ({proxy_sym}) 出现无可靠除息依据的异常跳变（{(proxy_ret * 100):.2f}%），已暂停估值待核对',
            }
        # Reconcile using unrounded Decimal precision so closing asset_pnl == intraday_points[-1]['pnl'] exactly!
        est_nav_exact = base_nav * (Decimal('1') + proxy_ret * ratio)
        est_nav = est_nav_exact.quantize(Decimal('0.0001'))
        asset_pnl = (est_nav_exact - base_nav) * start_qty
        ret_pct = (proxy_ret * Decimal('100')).quantize(Decimal('0.01'))
        raw_ret_pct = (proxy_raw_ret * Decimal('100')).quantize(Decimal('0.01'))

        intraday_points: list[dict[str, Any]] = []
        for dt_bj, px in p_day_bars:
            bar_ret = (px + div_d) / p_ref - Decimal('1')
            if div_d == 0 and abs(bar_ret) > _ANOMALOUS_ETF_RETURN_THRESHOLD:
                continue
            bar_nav = base_nav * (Decimal('1') + bar_ret * ratio)
            bar_pnl = (bar_nav - base_nav) * start_qty
            intraday_points.append({
                'ts': int(dt_bj.timestamp()),
                't': dt_bj.strftime('%H:%M'),
                'price': _fmt_money(bar_nav, 6) or '0',
                'proxy_price': decimal_text(px),
                'pnl': _fmt_money(bar_pnl, 6) or '0',
            })

    return {
        'ok': True,
        'paused': False,
        'has_intraday_bars': True,
        'base_nav': base_nav,
        'base_nav_date': base_nav_date.isoformat(),
        'official_nav_date': prev_nav_date.isoformat(),
        'chained_days': chained_days,
        'est_nav': est_nav,
        'est_nav_exact': est_nav_exact,
        'asset_pnl': asset_pnl,
        'proxy_ref_price': p_ref,
        'proxy_last_price': p_last,
        'proxy_last_time': p_last_dt.isoformat(),
        'proxy_ret': proxy_ret,
        'proxy_raw_ret': proxy_raw_ret,
        'ret_pct': ret_pct,
        'raw_ret_pct': raw_ret_pct,
        'ex_div': div_d,
        'ex_div_source': ev_today['source'],
        'ex_div_evidence_url': ev_today['evidence_url'],
        'intraday_points': intraday_points,
    }


def _extract_flow_fx_evidence(meta: Any, default_source: str) -> dict[str, str]:
    """Extract optional evidenced per-flow FX fields (`fx_rate`, `fx_currency`, `fx_source`) without fabrication."""
    if not isinstance(meta, dict):
        return {}
    raw_rate = _to_decimal(meta.get('fx_rate'))
    raw_cur_val = meta.get('fx_currency')
    raw_cur = raw_cur_val.strip().upper() if isinstance(raw_cur_val, str) else ''
    if raw_rate is None or raw_rate <= 0 or not re.fullmatch(r'[A-Z]{2,10}', raw_cur):
        return {}
    out = {
        'fx_rate': decimal_text(raw_rate.normalize()),
        'fx_currency': raw_cur,
    }
    fx_src_val = meta.get('fx_source')
    fx_src = (fx_src_val if isinstance(fx_src_val, str) else default_source or '').strip()
    if fx_src:
        out['fx_source'] = fx_src[:64]
    return out


def _collect_day_external_flows(
    session,
    owner: str,
    currency: str,
    day_start: datetime,
    day_end: datetime,
) -> list[dict[str, Any]]:
    """Collect external inflows/outflows (ledger DEPOSIT/WITHDRAWAL + position_actions buy_external/sell_withdraw) in [day_start, day_end)."""
    flows: list[dict[str, Any]] = []
    cur = currency.upper()

    ev_rows = session.scalars(
        select(Event)
        .where(
            Event.owner_id == owner,
            Event.active == 1,
            Event.currency == cur,
            Event.occurred_at >= day_start,
            Event.occurred_at < day_end,
            Event.kind.in_(['DEPOSIT', 'WITHDRAWAL']),
        )
        .order_by(Event.occurred_at.asc(), Event.id.asc())
    ).all()
    for ev in ev_rows:
        amt = _ledger_cash_change(ev, cur)
        if amt == 0:
            continue
        fx_ev = _extract_flow_fx_evidence(ev.evidence, 'ledger_evidence')
        flows.append({
            'occurred_at': ev.occurred_at.astimezone(BJ_TZ).isoformat(),
            't': ev.occurred_at.astimezone(BJ_TZ).strftime('%H:%M'),
            'currency': cur,
            'amount': _fmt_money(amt, 6) or '0',
            'kind': ev.kind.lower(),
            'symbol': ev.symbol,
            'source': 'ledger',
            'note': '账本外部转入' if amt > 0 else '账本外部转出',
            'dca_plan_id': None,
            **fx_ev,
        })

    for act in load_position_actions(session, owner):
        if act.get('reverted') or act.get('record_only'):
            continue
        if str(act.get('currency') or '').upper() != cur:
            continue
        at = act.get('action_type')
        if at not in {'buy_external', 'buy_cash', 'sell_cash', 'sell_withdraw', 'baseline_correction'}:
            continue
        st = act.get('settlement_status') or 'settled'
        # In-transit redemption has NOT left the portfolio yet (sits in receivable until settled_at!)
        if st == 'in_transit' and at in {'sell_cash', 'sell_withdraw'}:
            continue
        if st == 'in_transit' and at in {'buy_external', 'buy_cash'}:
            ded_chk = _parse_iso_bj(act.get('deducted_at') or act.get('occurred_at'))
            eff_chk = _action_effective_nav_date(act)
            if ded_chk is None or (str(act.get('market') or '').upper() == 'FUND_CN' and eff_chk is None):
                continue
        ef = _to_decimal(act.get('external_flow'))
        if ef is None or ef == 0:
            continue
        # Anchor external inflow ONCE at deducted_at, and external withdrawal ONCE at settled_at!
        anchor_dt = _action_flow_timestamp(act)
        if anchor_dt is None or not (day_start <= anchor_dt < day_end):
            continue
        fx_ev = _extract_flow_fx_evidence(act, 'position_action')
        flows.append({
            'occurred_at': anchor_dt.isoformat(),
            't': anchor_dt.strftime('%H:%M'),
            'currency': cur,
            'amount': _fmt_money(ef, 6) or '0',
            'kind': 'dca_buy' if act.get('dca_plan_id') else act.get('action_type'),
            'symbol': act.get('symbol'),
            'source': 'dca' if act.get('dca_plan_id') else 'position_action',
            'note': act.get('note') or ('定投加仓' if act.get('dca_plan_id') else '仓位变动'),
            'dca_plan_id': act.get('dca_plan_id'),
            **fx_ev,
        })

    # Explicitly-deducted external DCA executions (before confirmation into position_action).
    # Auto-generated `pending` / `awaiting_nav` executions without explicit deduction are NEVER counted!
    for ex in load_dca_execs(session, owner):
        if str(ex.get('currency') or '').upper() != cur:
            continue
        if ex.get('status') in {'confirmed', 'skipped'} or ex.get('action_id'):
            continue
        if not ((ex.get('status') == 'in_transit') or bool(ex.get('deducted'))):
            continue
        if _validate_in_transit_dca(ex) is not None:
            continue
        if ex.get('funding_source') != 'external':
            continue
        ded_dt = _parse_iso_bj(ex.get('deducted_at'))
        if ded_dt is None or not (day_start <= ded_dt < day_end):
            continue
        ef = _to_decimal(ex.get('external_flow'))
        if ef is None or ef == 0:
            ef = _to_decimal(ex.get('deducted_amount') or ex.get('amount')) or Decimal(0)
        if ef <= 0:
            continue
        fx_ev = _extract_flow_fx_evidence(ex, 'dca_in_transit')
        flows.append({
            'occurred_at': ded_dt.isoformat(),
            't': ded_dt.strftime('%H:%M'),
            'currency': cur,
            'amount': _fmt_money(ef, 6) or '0',
            'kind': 'dca_in_transit',
            'symbol': ex.get('symbol'),
            'source': 'dca_in_transit',
            'note': ex.get('note') or '定投扣款在途（外部资金）',
            'dca_plan_id': ex.get('plan_id'),
            **fx_ev,
        })

    flows.sort(key=lambda f: f['occurred_at'])
    return flows


def _manual_action_intraday_deltas(
    session,
    owner: str,
    account_id: str,
    symbol: str,
    day_start: datetime,
    day_end: datetime,
) -> list[tuple[datetime, Decimal, Decimal | None, Decimal]]:
    """Return intraday (dt, signed_qty, price, fee) deltas from structured position_actions for non-FUND_CN holdings."""
    deltas: list[tuple[datetime, Decimal, Decimal | None, Decimal]] = []
    for act in load_position_actions(session, owner):
        if act.get('reverted') or act.get('record_only') or act.get('snapshot_id') is None:
            continue
        if act.get('account_id') != account_id or str(act.get('symbol') or '').upper() != symbol.upper():
            continue
        occ = _parse_iso_bj(act.get('occurred_at'))
        if occ is None or not (day_start <= occ < day_end):
            continue
        q = _to_decimal(act.get('quantity')) or Decimal(0)
        if q <= 0:
            continue
        px = _to_decimal(act.get('price'))
        fee = _to_decimal(act.get('fee')) or Decimal(0)
        at = act.get('action_type')
        if at in {'buy_external', 'buy_cash'}:
            deltas.append((occ, q, px, fee))
        elif at in {'sell_cash', 'sell_withdraw'}:
            deltas.append((occ, -q, px, fee))
    deltas.sort(key=lambda item: item[0])
    return deltas


def _merge_portfolio_timeline(asset_entries: list[dict[str, Any]]) -> list[dict[str, str]]:
    """Build combined portfolio cumulative PnL timeline across all covered assets (forward-fill)."""
    all_times: set[str] = set()
    per_asset_map: list[dict[str, Decimal]] = []
    for entry in asset_entries:
        pts = entry.get('points') or []
        if not pts:
            continue
        tmap: dict[str, Decimal] = {}
        for p in pts:
            d = _to_decimal(p.get('pnl'))
            if d is not None:
                tmap[p['t']] = d
                all_times.add(p['t'])
        if tmap:
            per_asset_map.append(tmap)

    if not all_times:
        return []

    sorted_times = sorted(all_times)
    last_val = [Decimal(0)] * len(per_asset_map)
    timeline: list[dict[str, str]] = []
    for t in sorted_times:
        total = Decimal(0)
        for idx, tmap in enumerate(per_asset_map):
            if t in tmap:
                last_val[idx] = tmap[t]
            total += last_val[idx]
        timeline.append({'t': t, 'pnl': _fmt_money(total, 6) or '0'})
    return timeline


def compute_and_store_day(
    session,
    owner: str,
    target_day: date,
    holding_view: dict[str, Any],
    manual_history: dict,
    yahoo_cache: dict[str, tuple[list[tuple[datetime, Decimal]], Decimal | None] | Exception],
    fund_cache: dict[str, list[tuple[date, Decimal]] | Exception] | None = None,
    currency_filter: str | None = None,
    force: bool = False,
    okx_cache: dict[str, list[tuple[datetime, Decimal]] | Exception] | None = None,
    rewritten_valid_by_cur: dict[str, set[date]] | None = None,
) -> dict[str, dict[str, Any]]:
    """Compute and persist PnL calendar records for `target_day` across currencies.

    Returns {currency: stored_day_doc}. Never touches holdings/accounts/ledger tables.
    """
    today = bj_today()
    if target_day > today:
        return {}

    day_str = target_day.isoformat()
    day_start = datetime(target_day.year, target_day.month, target_day.day, 0, 0, 0, tzinfo=BJ_TZ)
    day_end = day_start + timedelta(days=1)
    is_today = target_day == today
    updated_at = now().isoformat()
    if fund_cache is None:
        fund_cache = {}

    holding_view = _augment_holding_view_with_day_liquidated_assets(
        session, owner, target_day, holding_view, manual_history
    )

    assets_by_currency: dict[str, list[dict[str, Any]]] = {}
    for asset in holding_view.get('assets') or []:
        cur = str(asset.get('currency') or '').upper()
        if not cur:
            continue
        if currency_filter and cur != currency_filter.upper():
            continue
        assets_by_currency.setdefault(cur, []).append(asset)

    # Include cash-only and in-transit-only currencies if no active assets exist
    for grp in holding_view.get('groups') or []:
        cur = str(grp.get('currency') or '').upper()
        if not cur:
            continue
        if currency_filter and cur != currency_filter.upper():
            continue
        assets_by_currency.setdefault(cur, [])
    for cur in _collect_in_transit_currencies(session, owner, target_day):
        if currency_filter and cur != currency_filter.upper():
            continue
        assets_by_currency.setdefault(cur, [])

    # Prefetch official NAVs for any in-transit redemptions needing effective-date official NAV
    for need_fc in _collect_in_transit_needed_funds(session, owner, target_day):
        if need_fc not in fund_cache:
            try:
                fund_cache[need_fc] = fetch_eastmoney_fund_nav_history(need_fc)
            except Exception as exc:
                fund_cache[need_fc] = exc

    results: dict[str, dict[str, Any]] = {}

    from .analytics import backfill as _bf

    for cur, cur_assets in sorted(assets_by_currency.items()):
        skey = day_setting_key(owner, cur, day_str)
        existing_row = session.get(Setting, skey)
        existing_doc = existing_row.value if existing_row and isinstance(existing_row.value, dict) else None

        active_marks = _bf._active_recalc_marks(session, owner, cur)
        earliest_mark_date = min((m.earliest_affected_date for m in active_marks), default=None)
        invalidated_by_mark = earliest_mark_date is not None and target_day >= earliest_mark_date

        revision = holding_view.get('ledger_version')
        same_revision = bool(existing_doc and existing_doc.get('calculation_version') == 2
                             and existing_doc.get('ledger_version') == revision)
        if same_revision and not invalidated_by_mark and _should_skip_existing(existing_doc, target_day, today, force):
            results[cur] = existing_doc  # type: ignore[assignment]
            continue

        group_meta = next((g for g in (holding_view.get('groups') or []) if str(g.get('currency') or '').upper() == cur), None)
        cur_cash = _to_decimal(group_meta.get('cash')) if group_meta else Decimal(0)
        cur_cash = cur_cash or Decimal(0)
        day_flows = _collect_day_external_flows(session, owner, cur, day_start, day_end)
        ledger_trade_fees_by_acct_sym = _collect_day_ledger_trade_fees_by_acct_sym(
            session, owner, cur, day_start, day_end
        )
        asset_fee_meta: dict[str, dict[str, Any]] = {}
        net_flow_orig = sum((_to_decimal(f['amount']) or Decimal(0) for f in day_flows), Decimal(0))
        day_cash_delta = _collect_day_cash_delta(session, owner, cur, day_start, day_end)
        cash_after = _collect_cash_delta_after(session, owner, cur, day_end) if target_day < today else Decimal(0)
        cash_close = cur_cash - cash_after
        cash_open = cash_close - day_cash_delta
        cash_parts = _day_cash_components(session, owner, cur, day_start, day_end)

        asset_entries: list[dict[str, Any]] = []
        total_pnl = Decimal(0)
        opening_mkt_val = Decimal(0)
        closing_mkt_val = Decimal(0)
        covered_count = 0
        missing_count = 0
        closed_count = 0
        any_estimated = False
        any_proxy_estimated = False
        calendar_degraded = False
        effective_day_sell_proceeds: dict[str, Decimal] = {}
        notes: list[str] = ['持仓损益按标的汇总。净损益按期末总值减期初总值及外部净流计算，已含账本分红和费用。']

        for asset in cur_assets:
            rows = asset.get('rows') or []

            # 1. Resolve market data provider first so snapshot-time fixed shares can be derived accurately
            yahoo_sym = _resolve_yahoo_symbol(asset)
            fund_cn_code = _resolve_fund_cn_code(asset) if not yahoo_sym else None
            okx_inst = _resolve_okx_inst_id(asset) if (not yahoo_sym and not fund_cn_code) else None

            if fund_cn_code:
                td_info = market_sessions.is_trading_day_detailed('CN_SH', target_day)
                if td_info.get('calendar_degraded') or td_info.get('is_anomaly'):
                    calendar_degraded = True
            elif yahoo_sym:
                eff_mkt = _infer_yahoo_market(yahoo_sym, hint_market=asset.get('market'))
                if eff_mkt:
                    td_info = market_sessions.is_trading_day_detailed(eff_mkt, target_day)
                    if td_info.get('calendar_degraded') or td_info.get('is_anomaly'):
                        calendar_degraded = True

            provider_source: str | None = None
            fetch_error: str | None = None
            yahoo_bars: list[tuple[datetime, Decimal]] = []
            yahoo_prev_close: Decimal | None = None
            okx_bars: list[tuple[datetime, Decimal]] = []
            fund_navs: list[tuple[date, Decimal]] = []

            if yahoo_sym:
                provider_source = f'Yahoo Finance ({yahoo_sym})'
                if yahoo_sym not in yahoo_cache:
                    try:
                        yahoo_cache[yahoo_sym] = fetch_yahoo_intraday(yahoo_sym, range_str='10d')
                    except Exception as exc:
                        yahoo_cache[yahoo_sym] = exc
                cached = yahoo_cache[yahoo_sym]
                if isinstance(cached, Exception):
                    fetch_error = str(cached)
                else:
                    yahoo_bars, yahoo_prev_close = cached
            elif fund_cn_code:
                provider_source = f'东方财富净值 ({fund_cn_code})'
                if fund_cn_code not in fund_cache:
                    try:
                        fund_cache[fund_cn_code] = fetch_eastmoney_fund_nav_history(fund_cn_code)
                    except Exception as exc:
                        fund_cache[fund_cn_code] = exc
                cached_fund = fund_cache[fund_cn_code]
                if isinstance(cached_fund, Exception):
                    fetch_error = str(cached_fund)
                else:
                    fund_navs = cached_fund
            elif okx_inst:
                provider_source = f'OKX ({okx_inst})'
                if okx_cache is not None and okx_inst in okx_cache:
                    cached_okx = okx_cache[okx_inst]
                    if isinstance(cached_okx, Exception):
                        fetch_error = str(cached_okx)
                    else:
                        okx_bars = cached_okx
                else:
                    try:
                        okx_bars = fetch_okx_intraday_for_day(okx_inst, target_day)
                        if okx_cache is not None:
                            okx_cache[okx_inst] = okx_bars
                    except Exception as exc:
                        fetch_error = str(exc)
                        if okx_cache is not None:
                            okx_cache[okx_inst] = exc
            else:
                fetch_error = '暂不支持该资产的历史行情（缺市场标识）'

            # 2. Resolve effective quantity & intraday deltas across underlying rows of this asset
            #    For manual rows without entered_quantity, derive fixed shares from snapshot as_of price/NAV
            #    (never divide old snapshot value by today's latest price to prevent share drift).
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
            qty_missing_reason = '缺少持仓数量，无法按行情计算当日盈亏'
            asset_estimated = False
            basis_tags: set[str] = set()

            for r in rows:
                if r.get('source') == 'ledger':
                    l_start, l_deltas = _ledger_quantity_timeline(
                        session, r['account_id'], r['symbol'], day_start, day_end
                    )
                    if l_start > 0 or l_deltas:
                        start_qty += l_start
                        intraday_deltas.extend(l_deltas)
                        basis_tags.add('ledger_historical')
                else:
                    is_liq_asset = bool(asset.get('liquidated_on_or_after_day'))
                    record = _snapshot_for_day(
                        manual_history,
                        r,
                        min(day_end, bj_now()),
                        day_start=day_start,
                        allow_archived_for_day=is_liq_asset,
                    )
                    if record is None:
                        continue
                    hist_list = manual_history.get((r['account_id'], r['symbol']), [])
                    entered_q = _to_decimal(record.quantity)
                    share_key = 'pnlcal_qty:' + sha256(f'{owner}:{record.id}:{record.value}:{record.as_of}'.encode()).hexdigest()
                    cached_shares = session.get(Setting, share_key) if entered_q is None else None
                    q: Decimal | None = None
                    row_basis = 'manual_snapshot'

                    if entered_q is not None and (entered_q > 0 or (record.archived and entered_q == 0)):
                        q = entered_q
                    elif cached_shares is not None:
                        q = _to_decimal(cached_shares.value.get('quantity'))
                        asset_estimated = True
                        row_basis = 'snapshot_implied_shares'
                    else:
                        snap_val = _to_decimal(record.value)
                        snap_dt = record.as_of.astimezone(BJ_TZ)
                        if snap_val is not None and snap_val > 0 and snap_dt is not None and not fetch_error:
                            snap_price: Decimal | None = None
                            if fund_cn_code and fund_navs:
                                nav_hit = _nav_at_or_before(fund_navs, snap_dt.date())
                                snap_price = nav_hit[1] if nav_hit else None
                            elif yahoo_sym and yahoo_bars:
                                snap_price = _price_at_or_before(yahoo_bars, snap_dt)
                            elif okx_inst and okx_bars:
                                snap_price = _price_at_or_before(okx_bars, snap_dt)

                            if snap_price is not None and snap_price > 0:
                                q = _divide_fixed_shares(snap_val, snap_price)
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
                        f_adj = _manual_fund_cn_day_adjustments(
                            session, owner, r['account_id'], r['symbol'], target_day, record, hist_list
                        )
                        row_start = max(Decimal(0), q - f_adj['start_qty_undo'])
                        if record.archived and row_start <= 0 and not f_adj['has_day_activity']:
                            continue
                        start_qty += row_start
                        fund_adj_combined['day_buy_qty'] += f_adj['day_buy_qty']
                        fund_adj_combined['day_buy_amount'] += f_adj['day_buy_amount']
                        fund_adj_combined['day_buy_fee'] += f_adj['day_buy_fee']
                        fund_adj_combined['day_buys'].extend(f_adj.get('day_buys') or [])
                        fund_adj_combined['day_sells'].extend(f_adj['day_sells'])
                        if f_adj['has_day_activity']:
                            fund_adj_combined['has_day_activity'] = True
                            basis_tags.add('position_action_split')
                    else:
                        m_deltas = _manual_action_intraday_deltas(
                            session, owner, r['account_id'], r['symbol'], day_start, day_end
                        )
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

            # Compute exact per-asset fee attribution metadata for this day
            sep_fee = Decimal(0)
            emb_fee = Decimal(0)
            fee_ev_keys: list[str] = []
            seen_acct_syms: set[tuple[str, str]] = set()
            for r in asset.get('rows') or []:
                if r.get('source') == 'ledger':
                    ak_pair = (str(r.get('account_id') or ''), str(r.get('symbol') or '').strip().upper())
                    if ak_pair not in seen_acct_syms:
                        seen_acct_syms.add(ak_pair)
                        hit = ledger_trade_fees_by_acct_sym.get(ak_pair)
                        if hit is not None:
                            sep_fee += hit[0]
                            fee_ev_keys.extend(hit[1])
            if fund_adj_combined['has_day_activity']:
                if fund_adj_combined['day_buy_fee'] > 0:
                    emb_fee += fund_adj_combined['day_buy_fee']
                    fee_ev_keys.append(f'fund_buy:{asset["key"]}:{day_str}')
                for fs_idx, fs in enumerate(fund_adj_combined['day_sells']):
                    fs_fee = _to_decimal(fs.get('fee')) or Decimal(0)
                    if fs_fee > 0:
                        emb_fee += fs_fee
                        fee_ev_keys.append(f'fund_sell:{asset["key"]}:{day_str}:{fs_idx}')
            for d_idx, d_tup in enumerate(intraday_deltas):
                if len(d_tup) >= 4:
                    d_fee = _to_decimal(d_tup[3]) or Decimal(0)
                    if d_fee > 0:
                        emb_fee += d_fee
                        fee_ev_keys.append(f'pa_intraday:{asset["key"]}:{day_str}:{d_idx}')
            if emb_fee > 0 and sep_fee > 0:
                a_fee_basis = 'mixed'
            elif sep_fee > 0:
                a_fee_basis = 'excluded_ledger_cash_fee'
            elif emb_fee > 0:
                a_fee_basis = 'embedded_trade_fee'
            else:
                a_fee_basis = 'zero_fee'
            asset_fee_meta[asset['key']] = {
                'fee_attribution_version': 1,
                'fee_basis': a_fee_basis,
                'embedded_cash_fee': _fmt_money(emb_fee, 6) or '0',
                'separate_ledger_cash_fee': _fmt_money(sep_fee, 6) or '0',
                'fee_evidence_keys': sorted(set(fee_ev_keys)),
            }

            if has_qty_missing or (start_qty <= 0 and not intraday_deltas and not fund_adj_combined['has_day_activity']):
                if not has_qty_missing:
                    # Asset was not held on target_day (e.g. ledger buy happened later)
                    continue
                missing_count += 1
                asset_entries.append({
                    'asset_key': asset['key'],
                    'symbol': asset['symbol'],
                    'asset_type': asset.get('asset_type') or 'other',
                    'market': asset.get('market') or '',
                    'market_symbol': asset.get('market_symbol') or '',
                    'quantity': None,
                    'market_value': None,
                    'quantity_basis': 'missing_quantity',
                    'is_estimated': False,
                    'ref_price': None,
                    'end_price': None,
                    'pnl': None,
                    'status': 'missing',
                    'valuation_tier': 'unvalued',
                    'source': provider_source,
                    'error': fetch_error or qty_missing_reason,
                    'points': [],
                })
                continue

            if asset_estimated:
                any_estimated = True

            if fetch_error:
                missing_count += 1
                asset_entries.append({
                    'asset_key': asset['key'],
                    'symbol': asset['symbol'],
                    'asset_type': asset.get('asset_type') or 'other',
                    'market': asset.get('market') or '',
                    'market_symbol': asset.get('market_symbol') or '',
                    'quantity': decimal_text(start_qty),
                    'market_value': None,
                    'quantity_basis': basis_str,
                    'is_estimated': asset_estimated,
                    'ref_price': None,
                    'end_price': None,
                    'pnl': None,
                    'status': 'missing',
                    'valuation_tier': 'unvalued',
                    'source': provider_source,
                    'error': fetch_error,
                    'points': [],
                })
                continue

            # 3. Special handling for CN Mutual Funds (FUND_CN): disclosed daily NAV only, NO intraday curve
            if fund_cn_code:
                nav_map = dict(fund_navs)
                nav_today = nav_map.get(target_day)
                prev_hit = _nav_at_or_before(fund_navs, target_day - timedelta(days=1))
                if nav_today is not None and prev_hit is not None:
                    prev_nav = prev_hit[1]
                    open_v, close_v, asset_pnl, _, sell_proc_map = _evaluate_fund_cn_day_position(
                        start_qty=start_qty, ref_nav=prev_nav, cur_nav=nav_today, adj=fund_adj_combined
                    )
                    effective_day_sell_proceeds.update(sell_proc_map)
                    total_pnl += asset_pnl
                    opening_mkt_val += open_v
                    closing_mkt_val += close_v
                    covered_count += 1
                    asset_entries.append({
                        'asset_key': asset['key'],
                        'symbol': asset['symbol'],
                        'asset_type': asset.get('asset_type') or 'fund',
                        'market': asset.get('market') or 'FUND_CN',
                        'market_symbol': asset.get('market_symbol') or fund_cn_code,
                        'quantity': decimal_text(start_qty),
                        'market_value': _fmt_money(close_v, 6),
                        'quantity_basis': basis_str,
                        'is_estimated': asset_estimated,
                        'ref_price': decimal_text(prev_nav),
                        'end_price': decimal_text(nav_today),
                        'pnl': _fmt_money(asset_pnl, 6),
                        'status': 'ok',
                        'valuation_tier': 'official_nav',
                        'official_nav_date': target_day.isoformat(),
                        'is_proxy_estimate': False,
                        'source': f'{provider_source} · 仅日终净值',
                        'error': None,
                        'points': [],
                    })
                elif not is_market_trading_day('CN_SH', target_day):
                    # Weekend or official CN public holiday: CN mutual fund market closed
                    closed_count += 1
                    ref_nav = prev_hit[1] if prev_hit else None
                    closed_mv: Decimal | None = None
                    if ref_nav is not None:
                        open_v, close_v, asset_pnl, _, sell_proc_map = _evaluate_fund_cn_day_position(
                            start_qty=start_qty, ref_nav=ref_nav, cur_nav=ref_nav, adj=fund_adj_combined
                        )
                        effective_day_sell_proceeds.update(sell_proc_map)
                        opening_mkt_val += open_v
                        closing_mkt_val += close_v
                        closed_mv = close_v
                        total_pnl += asset_pnl
                    asset_entries.append({
                        'asset_key': asset['key'],
                        'symbol': asset['symbol'],
                        'asset_type': asset.get('asset_type') or 'fund',
                        'market': asset.get('market') or 'FUND_CN',
                        'market_symbol': asset.get('market_symbol') or fund_cn_code,
                        'quantity': decimal_text(start_qty),
                        'market_value': _fmt_money(closed_mv, 6) if closed_mv is not None else None,
                        'quantity_basis': basis_str,
                        'is_estimated': asset_estimated,
                        'ref_price': decimal_text(ref_nav) if ref_nav is not None else None,
                        'end_price': decimal_text(ref_nav) if ref_nav is not None else None,
                        'pnl': '0',
                        'status': 'closed',
                        'valuation_tier': 'carry_nav' if ref_nav is not None else 'unvalued',
                        'official_nav_date': prev_hit[0].isoformat() if prev_hit else None,
                        'is_proxy_estimate': False,
                        'source': f'{provider_source} · 仅日终净值',
                        'error': None,
                        'points': [],
                    })
                else:
                    # Official NAV not yet disclosed: try configured ETF proxy valuation (with ex-dividend correction)
                    proxy_cfg = get_effective_fund_proxy(session, owner, fund_cn_code)
                    proxy_applied = False
                    proxy_pause_reason: str | None = None
                    if proxy_cfg and prev_hit is not None:
                        proxy_sym = str(proxy_cfg['proxy_symbol']).strip().upper()
                        ratio = _to_decimal(proxy_cfg.get('ratio')) or Decimal('0.95')
                        if proxy_sym not in yahoo_cache:
                            try:
                                yahoo_cache[proxy_sym] = fetch_yahoo_intraday(proxy_sym, range_str='10d')
                            except Exception as exc:
                                yahoo_cache[proxy_sym] = exc
                        p_cached = yahoo_cache[proxy_sym]
                        if not isinstance(p_cached, Exception):
                            p_bars, p_prev = p_cached
                            pv = compute_fund_cn_proxy_valuation(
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
                                proxy_pause_reason = pv.get('reason')
                            elif pv.get('ok') and pv.get('has_intraday_bars'):
                                base_nav = pv['base_nav']
                                est_nav = pv['est_nav']
                                est_nav_exact = pv.get('est_nav_exact') or est_nav
                                open_v, close_v, asset_pnl, _, sell_proc_map = _evaluate_fund_cn_day_position(
                                    start_qty=start_qty, ref_nav=base_nav, cur_nav=est_nav_exact, adj=fund_adj_combined
                                )
                                effective_day_sell_proceeds.update(sell_proc_map)
                                ret_pct = pv['ret_pct']
                                ex_div = pv['ex_div']
                                total_pnl += asset_pnl
                                opening_mkt_val += open_v
                                closing_mkt_val += close_v
                                covered_count += 1
                                any_estimated = True
                                any_proxy_estimated = True
                                proxy_applied = True
                                ratio_pct = int((ratio * Decimal('100')).quantize(Decimal('1')))
                                sign_str = '+' if ret_pct > 0 else ''
                                ex_div_tag = f'，含除息 +{decimal_text(ex_div)}' if ex_div and ex_div > 0 else ''
                                chain_tag = f'，串联 {pv["chained_days"]} 日' if pv.get('chained_days') else ''
                                asset_entries.append({
                                    'asset_key': asset['key'],
                                    'symbol': asset['symbol'],
                                    'asset_type': asset.get('asset_type') or 'fund',
                                    'market': asset.get('market') or 'FUND_CN',
                                    'market_symbol': asset.get('market_symbol') or fund_cn_code,
                                    'quantity': decimal_text(start_qty),
                                    'market_value': _fmt_money(close_v, 6),
                                    'quantity_basis': basis_str,
                                    'is_estimated': True,
                                    'is_proxy_estimate': True,
                                    'valuation_tier': 'feeder_estimate',
                                    'proxy_symbol': proxy_sym,
                                    'proxy_ratio': decimal_text(ratio),
                                    'proxy_return_pct': decimal_text(ret_pct),
                                    'proxy_last_time': pv.get('proxy_last_time'),
                                    'ex_div_amount': decimal_text(ex_div) if ex_div and ex_div > 0 else None,
                                    'ex_div_source': pv.get('ex_div_source'),
                                    'ex_div_evidence_url': pv.get('ex_div_evidence_url'),
                                    'official_nav_date': prev_hit[0].isoformat(),
                                    'ref_price': decimal_text(base_nav),
                                    'end_price': decimal_text(est_nav),
                                    'pnl': _fmt_money(asset_pnl, 6),
                                    'status': 'provisional',
                                    'source': f'估值参考 {proxy_sym} {sign_str}{ret_pct}% × 模型假设{ratio_pct}%{ex_div_tag}{chain_tag}（待官方净值转正）',
                                    'error': None,
                                    'points': [],
                                })
                    if not proxy_applied:
                        # Disclosed NAV not yet published and no active ETF proxy (e.g. pure bond fund 007169 or paused proxy):
                        # Keep principal inside opening/closing market value (retaining FX change in foreign currencies)
                        if prev_hit is not None:
                            open_v, close_v, asset_pnl, _, sell_proc_map = _evaluate_fund_cn_day_position(
                                start_qty=start_qty, ref_nav=prev_hit[1], cur_nav=prev_hit[1], adj=fund_adj_combined
                            )
                            effective_day_sell_proceeds.update(sell_proc_map)
                            opening_mkt_val += open_v
                            closing_mkt_val += close_v
                            total_pnl += asset_pnl
                        missing_count += 1
                        asset_entries.append({
                            'asset_key': asset['key'],
                            'symbol': asset['symbol'],
                            'asset_type': asset.get('asset_type') or 'fund',
                            'market': asset.get('market') or 'FUND_CN',
                            'market_symbol': asset.get('market_symbol') or fund_cn_code,
                            'quantity': decimal_text(start_qty),
                            'market_value': None,
                            'quantity_basis': basis_str,
                            'is_estimated': asset_estimated,
                            'is_proxy_estimate': False,
                            'valuation_tier': 'carry_nav' if prev_hit is not None else 'unvalued',
                            'official_nav_date': prev_hit[0].isoformat() if prev_hit else None,
                            'ref_price': decimal_text(prev_hit[1]) if prev_hit else None,
                            'end_price': None,
                            'pnl': None,
                            'status': 'missing',
                            'source': f'{provider_source} · 仅日终净值',
                            'error': proxy_pause_reason or '当日净值尚未公布，公布后可补算（不虚构盘中行情）',
                            'points': [],
                        })
                continue

            # 4. Intraday bar slicing for Yahoo / OKX
            if yahoo_sym:
                ref_price, day_bars = _slice_day_bars(yahoo_bars, target_day, fallback_prev_close=yahoo_prev_close)
            else:
                ref_price, day_bars = _slice_day_bars(okx_bars, target_day)

            if not day_bars or ref_price is None:
                if yahoo_sym and ref_price is not None and (any(t >= day_end for t, _ in yahoo_bars) or target_day.weekday() == 6):
                    # Valid Yahoo symbol with 0 intraday bars on this Beijing day -> market closed / weekend / holiday
                    closed_count += 1
                    closed_mv = ref_price * start_qty
                    opening_mkt_val += closed_mv
                    closing_mkt_val += closed_mv
                    asset_entries.append({
                        'asset_key': asset['key'],
                        'symbol': asset['symbol'],
                        'asset_type': asset.get('asset_type') or 'other',
                        'market': asset.get('market') or '',
                        'market_symbol': asset.get('market_symbol') or '',
                        'quantity': decimal_text(start_qty),
                        'closing_quantity': decimal_text(start_qty),
                        'market_value': _fmt_money(closed_mv, 6),
                        'quantity_basis': basis_str,
                        'is_estimated': asset_estimated,
                        'ref_price': decimal_text(ref_price) if ref_price is not None else None,
                        'end_price': decimal_text(ref_price) if ref_price is not None else None,
                        'pnl': '0',
                        'status': 'closed',
                        'valuation_tier': 'market_quote',
                        'source': provider_source,
                        'error': None,
                        'points': [],
                    })
                else:
                    missing_count += 1
                    asset_entries.append({
                        'asset_key': asset['key'],
                        'symbol': asset['symbol'],
                        'asset_type': asset.get('asset_type') or 'other',
                        'market': asset.get('market') or '',
                        'market_symbol': asset.get('market_symbol') or '',
                        'quantity': decimal_text(start_qty),
                        'market_value': None,
                        'quantity_basis': basis_str,
                        'is_estimated': asset_estimated,
                        'ref_price': None,
                        'end_price': None,
                        'pnl': None,
                        'status': 'missing',
                        'valuation_tier': 'unvalued',
                        'source': provider_source,
                        'error': '缺少日初参考价或当日分时行情，等待更新',
                        'points': [],
                    })
                continue

            asset_pnl, end_price, points = _compute_asset_intraday_pnl(
                ref_price, day_bars, start_qty, intraday_deltas
            )
            end_qty = max(Decimal(0), start_qty + sum((d[1] for d in intraday_deltas), Decimal(0)))
            closing_asset_mv = end_price * end_qty
            opening_mkt_val += ref_price * start_qty
            closing_mkt_val += closing_asset_mv
            total_pnl += asset_pnl
            covered_count += 1
            asset_entries.append({
                'asset_key': asset['key'],
                'symbol': asset['symbol'],
                'asset_type': asset.get('asset_type') or 'other',
                'market': asset.get('market') or '',
                'market_symbol': asset.get('market_symbol') or '',
                'quantity': decimal_text(start_qty),
                'closing_quantity': decimal_text(end_qty),
                'market_value': _fmt_money(closing_asset_mv, 6),
                'quantity_basis': basis_str,
                'is_estimated': asset_estimated,
                'ref_price': decimal_text(ref_price),
                'end_price': decimal_text(end_price),
                'pnl': _fmt_money(asset_pnl, 6),
                'status': 'provisional' if is_today else 'ok',
                'valuation_tier': 'market_quote',
                'source': provider_source,
                'error': None,
                'points': points,
            })

        fund_navs_by_code = {
            code: val for code, val in fund_cache.items() if isinstance(val, list)
        }
        it_state = _compute_day_in_transit_state(
            session,
            owner,
            cur,
            target_day,
            fund_navs_by_code=fund_navs_by_code,
            effective_day_sell_proceeds=effective_day_sell_proceeds,
        )
        in_transit_open = it_state['in_transit_open']
        in_transit_close = it_state['in_transit_close']
        cur_pending_ver = it_state['pending_verification']

        total_count = len(asset_entries)
        if is_today:
            day_status = 'provisional' if (covered_count > 0 or closed_count > 0 or in_transit_close > 0 or in_transit_open > 0) else ('missing' if missing_count > 0 else 'empty')
        elif total_count == 0 and in_transit_close <= 0 and in_transit_open <= 0:
            day_status = 'empty'
        elif covered_count == 0 and closed_count > 0 and missing_count == 0:
            day_status = 'closed'
        elif covered_count == 0 and missing_count > 0:
            day_status = 'missing'
        elif missing_count > 0:
            day_status = 'partial'
        else:
            day_status = 'final'

        if any_proxy_estimated:
            notes.append('含 ETF 联接基金收盘估值（按目标场内 ETF 涨跌幅推算），晚间官方净值公布后将自动转正。')
        if any_estimated:
            notes.append('含按当日快照假设全天持有或反推份额的估算。')
        if missing_count > 0:
            notes.append(f'有 {missing_count} 项标的缺少行情或数量，未计入当日盈亏合计。')
        if in_transit_close > 0:
            notes.append(f'含在途资产 {decimal_text(in_transit_close)} {cur}（扣款未确认申购本金或赎回待到账应收，不提前计入持仓涨跌）。')
        if cur_pending_ver:
            notes.append(f'有 {len(cur_pending_ver)} 项在途/资金记录信息不足，已标待核对，未猜测数据。')
        if is_today:
            notes.append('今日尚未收盘/跨日，当前为暂估结果。')
        if calendar_degraded:
            notes.append('交易日历已超出官方覆盖范围（按沪深工作日时段降级运行，禁止正式结算）；请补充官方本地日历。')

        timeline = _merge_portfolio_timeline(asset_entries)
        day_pnl_str = (
            _fmt_money(total_pnl, 6)
            if (covered_count > 0 or (closed_count > 0 and missing_count == 0) or (total_count == 0 and (in_transit_open > 0 or in_transit_close > 0)))
            else None
        )

        opening_total = opening_mkt_val + cash_open + in_transit_open
        closing_total = closing_mkt_val + cash_close + in_transit_close

        # Keep legacy asset-only pnl. Cash-based net includes trade fees exactly once.
        net = closing_total - opening_total - net_flow_orig
        income_after_cost = cash_parts['dividends'] - cash_parts['standalone_fees'] - cash_parts['trade_fees']
        residual = net - total_pnl - income_after_cost
        negative_cash = min(cash_open, cash_close) < 0
        if negative_cash:
            notes.append('反推现金为负，请核对期初、现金覆盖值和资金记录。')
        incomplete = bool(missing_count or cur_pending_ver or negative_cash)
        if day_status == 'empty' and any(cash_parts.values()):
            day_status = 'provisional' if is_today else 'final'
        eff_status = 'provisional' if ((any_proxy_estimated or calendar_degraded) and day_status == 'final') else day_status
        if incomplete and eff_status in {'final', 'closed', 'empty'}:
            eff_status = 'partial'
        for a_ent in asset_entries:
            fm = asset_fee_meta.get(str(a_ent.get('asset_key') or ''))
            if fm is not None:
                a_ent.update(fm)
            else:
                a_ent.setdefault('fee_attribution_version', 1)
                a_ent.setdefault('fee_basis', 'zero_fee')
                a_ent.setdefault('embedded_cash_fee', '0')
                a_ent.setdefault('separate_ledger_cash_fee', '0')
                a_ent.setdefault('fee_evidence_keys', [])

        new_doc: dict[str, Any] = {
            'schema': 3,
            'granularity': 'intraday_fine',
            'data_source': 'pnl_calendar',
            'fee_attribution_version': 1,
            'date': day_str,
            'currency': cur,
            'timezone': 'Asia/Shanghai',
            'status': eff_status,
            'is_provisional': is_today or any_proxy_estimated or calendar_degraded,
            'is_estimated': any_estimated,
            'has_proxy_estimate': any_proxy_estimated,
            'calendar_degraded': calendar_degraded,
            'settlement_allowed': not (calendar_degraded or negative_cash),
            'pnl': day_pnl_str,
            'calculation_version': 2,
            'ledger_version': revision,
            'net_pnl': None if incomplete else _fmt_money(net, 6),
            'cash_conflict': negative_cash,
            'unattributed_pnl': None if incomplete else _fmt_money(residual, 6),
            'ledger_components': {k: _fmt_money(v, 6) for k, v in cash_parts.items()},
            'opening_market_value': _fmt_money(opening_mkt_val, 6),
            'closing_market_value': _fmt_money(closing_mkt_val, 6),
            'cash_open': _fmt_money(cash_open, 6),
            'cash_close': _fmt_money(cash_close, 6),
            'in_transit_open': _fmt_money(in_transit_open, 6),
            'in_transit_close': _fmt_money(in_transit_close, 6),
            'in_transit_subscription': _fmt_money(it_state['sub_close'], 6),
            'in_transit_receivable': _fmt_money(it_state['rec_close'], 6),
            'in_transit_items': it_state['in_transit_items'],
            'pending_verification': cur_pending_ver,
            'opening_total': _fmt_money(opening_total, 6),
            'closing_total': _fmt_money(closing_total, 6),
            'net_flow': _fmt_money(net_flow_orig, 6),
            'external_flows': day_flows,
            'covered_count': covered_count,
            'closed_count': closed_count,
            'missing_count': missing_count,
            'total_count': total_count,
            'timeline': timeline,
            'assets': asset_entries,
            'notes': notes,
            'updated_at': updated_at,
        }

        changed_ledger = (existing_doc is not None and revision is not None
                          and existing_doc.get('ledger_version') is not None
                          and existing_doc['ledger_version'] != revision)
        if ((changed_ledger or invalidated_by_mark) and not incomplete) or _is_better_result(new_doc, existing_doc):
            _upsert_setting(session, skey, new_doc)
            from . import v3_relational as _v3r
            _v3r.sync_daily_pnl_v3(session, owner, cur, day_str, new_doc, require_complete=True)
            results[cur] = new_doc
            if (
                rewritten_valid_by_cur is not None
                and not incomplete
                and eff_status in {'final', 'closed'}
                and missing_count == 0
                and not negative_cash
                and not new_doc.get('is_provisional')
                and new_doc.get('settlement_allowed') is not False
            ):
                rewritten_valid_by_cur.setdefault(cur, set()).add(target_day)
        else:
            results[cur] = existing_doc  # type: ignore[assignment]

    return results


def write_daily_pnl_backfill_shard(
    session,
    owner: str,
    items: list[tuple[str, date | str, dict[str, Any]]],
) -> dict[str, Any]:
    """Strictly dual-write a backfill shard of complete schema-3 daily PnL docs (`pnlcal:*` + v3).

    Guarantees:
    - Validates owner identity & active request_owner context (rejects wrong-owner writes).
    - Only accepts complete schema-3 daily PnL documents (rejects missing/empty keys, invalid currency,
      duplicate/truncated-colliding assets, total_count mismatch, and duplicate day keys before writing).
    - Writes legacy `pnlcal:{owner}:{CUR}:{date}` and calls `sync_daily_pnl_v3(..., require_complete=True)`
      inside the same savepoint transaction.
    - Checks `sync_daily_pnl_v3` return value; if `False`, raises `DailyPnlSyncError` and rolls back
      the entire shard so legacy and v3 never diverge.
    """
    from . import v3_relational as _v3r

    if not isinstance(owner, str) or not owner.strip() or owner.strip() != owner or owner == '__no_owner__':
        raise ValueError(f'回填分片归属无效：{owner!r}')
    ctx_owner = request_owner.get()
    if ctx_owner not in (None, '', '__no_owner__') and ctx_owner != owner:
        raise ValueError(f'回填分片归属不匹配：目标为 {owner!r}，当前请求上下文为 {ctx_owner!r}。')

    validated: list[tuple[str, str, dict[str, Any]]] = []
    seen_day_keys: set[tuple[str, str]] = set()
    for raw_cur, raw_day, doc in items:
        _v3r.validate_complete_daily_pnl_doc(doc, owner=owner, currency=raw_cur, trading_date=raw_day)
        cur = str(raw_cur)
        day_str = raw_day.isoformat() if isinstance(raw_day, date) else str(raw_day)
        day_key = (cur, day_str)
        if day_key in seen_day_keys:
            raise ValueError(f'回填分片包含重复日键：{cur}:{day_str}')
        seen_day_keys.add(day_key)
        validated.append((cur, day_str, doc))

    written_keys: list[str] = []
    if not validated:
        return {'ok': True, 'written': 0, 'keys': written_keys}

    with session.begin_nested():
        for cur, day_str, doc in validated:
            skey = day_setting_key(owner, cur, day_str)
            _upsert_setting(session, skey, doc)
            synced = _v3r.sync_daily_pnl_v3(session, owner, cur, day_str, doc, require_complete=True)
            if synced is not True:
                raise _v3r.DailyPnlSyncError(
                    f'日历回填分片双写失败（sync_daily_pnl_v3 返回 False），已回滚分片：{owner}:{cur}:{day_str}'
                )
            written_keys.append(skey)

    return {'ok': True, 'written': len(written_keys), 'keys': written_keys}


def refresh_calendar_range(
    session,
    owner: str,
    target_dates: list[date],
    currency: str | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """Refresh PnL calendar for a list of Beijing dates for `owner`."""
    today = bj_today()
    # Serialize automatic and manual runs across API workers, without blocking readers.
    if not session.scalar(text("SELECT pg_try_advisory_xact_lock(hashtextextended(:key, 0))"),
                          {'key': meta_setting_key(owner)}):
        raise HTTPException(409, '平台正在更新收益日历，完成后页面会自动同步。')
    valid_dates = sorted({d for d in target_dates if d <= today})
    if not valid_dates:
        return {'dates': [], 'updated_records': 0, 'updated_at': now().isoformat()}

    portfolio = _load_portfolio(session)
    holding_view = build_holding_view(session, portfolio)
    holding_view['ledger_version'] = portfolio.get('ledger_version')
    manual_history = _manual_history(session)
    yahoo_cache: dict[str, tuple[list[tuple[datetime, Decimal]], Decimal | None] | Exception] = {}
    fund_cache: dict[str, list[tuple[date, Decimal]] | Exception] = {}

    updated_records = 0
    rewritten_valid_by_cur: dict[str, set[date]] = {}
    for d in valid_dates:
        fx_mod.get_historical_fx_rates(session, d - timedelta(days=1), allow_fetch=True)
        fx_mod.get_historical_fx_rates(session, d, allow_fetch=True)
        res = compute_and_store_day(
            session,
            owner=owner,
            target_day=d,
            holding_view=holding_view,
            manual_history=manual_history,
            yahoo_cache=yahoo_cache,
            fund_cache=fund_cache,
            currency_filter=currency,
            force=force,
            rewritten_valid_by_cur=rewritten_valid_by_cur,
        )
        updated_records += len(res)

    if rewritten_valid_by_cur:
        from .analytics.backfill import advance_recalc_marks_after_write

        for cur_code, clean_days in rewritten_valid_by_cur.items():
            advance_recalc_marks_after_write(session, owner, cur_code, clean_days)

    meta = {
        'last_run_at': now().isoformat(),
        'dates': [d.isoformat() for d in valid_dates],
        'updated_records': updated_records,
    }
    _upsert_setting(session, meta_setting_key(owner), meta)
    return meta


def _available_currencies_for_owner(session, owner: str) -> list[str]:
    portfolio = _load_portfolio(session)
    holding_view = build_holding_view(session, portfolio)
    curs = {str(g['currency']).upper() for g in (holding_view.get('groups') or []) if g.get('currency')}
    curs |= {str(a['currency']).upper() for a in (holding_view.get('assets') or []) if a.get('currency')}
    # Also include any currencies that already have stored calendar records
    prefix = f'{CAL_PREFIX}:{owner}:'
    stored_keys = session.scalars(select(Setting.key).where(Setting.key.startswith(prefix, autoescape=True))).all()
    for k in stored_keys:
        parts = k.split(':')
        if len(parts) >= 4 and parts[2]:
            curs.add(parts[2].upper())
    return sorted(curs)


def _doc_opening_and_closing_orig(doc: dict[str, Any]) -> tuple[Decimal, Decimal, Decimal, Decimal, Decimal]:
    """Return (opening_total, closing_total, cash_open, cash_close, orig_pnl) for a stored single-currency day doc."""
    orig_pnl = _to_decimal(doc.get('net_pnl', doc.get('pnl'))) or Decimal(0)
    if doc.get('opening_total') is not None and doc.get('closing_total') is not None:
        opening_t = _to_decimal(doc.get('opening_total')) or Decimal(0)
        closing_t = _to_decimal(doc.get('closing_total')) or Decimal(0)
        cash_o = _to_decimal(doc.get('cash_open')) or Decimal(0)
        cash_c = _to_decimal(doc.get('cash_close')) or Decimal(0)
        return opening_t, closing_t, cash_o, cash_c, orig_pnl

    # Backward-compatible fallback for older schema-2 docs without opening_total/closing_total
    open_mkt = Decimal(0)
    close_mkt = Decimal(0)
    for a in doc.get('assets') or []:
        q = _to_decimal(a.get('quantity'))
        rp = _to_decimal(a.get('ref_price'))
        ep = _to_decimal(a.get('end_price'))
        if q is not None and rp is not None:
            open_mkt += q * rp
            close_mkt += q * (ep if ep is not None else rp)
    return open_mkt, close_mkt, Decimal(0), Decimal(0), orig_pnl


def _format_lag_cn(diff_sec: int) -> str:
    sec = abs(int(diff_sec))
    if sec < 60:
        return f'{sec} 秒'
    mins, rem = divmod(sec, 60)
    if mins < 60:
        return f'{mins} 分 {rem} 秒' if rem else f'{mins} 分钟'
    hrs, rem_m = divmod(mins, 60)
    return f'{hrs} 小时 {rem_m} 分' if rem_m else f'{hrs} 小时'


def _load_today_complete_live_view(session, owner: str, day_str: str, disp: str) -> dict[str, Any] | None:
    """Load persisted `portfolio_live` for today and return converted view ONLY when genuinely complete & trusted."""
    try:
        from .portfolio_live import LIVE_SCHEMA_VERSION, _convert_stored_live_doc, live_setting_key
        live_row = session.get(Setting, live_setting_key(owner, day_str))
        if not live_row or not isinstance(live_row.value, dict) or live_row.value.get('schema') != LIVE_SCHEMA_VERSION:
            return None
        live_view = _convert_stored_live_doc(live_row.value, disp, mode='auto')
        if (
            live_view.get('is_complete_portfolio') is True
            and live_view.get('net_pnl') is not None
            and live_view.get('opening_total') is not None
            and live_view.get('total_assets') is not None
            and not (live_view.get('missing_fx_currencies') or [])
            and int((live_view.get('coverage') or {}).get('unvalued_count') or 0) == 0
            and int(live_view.get('pending_verification_count') or 0) == 0
        ):
            return live_view
    except Exception:
        return None
    return None


def _build_today_live_preferred_result(
    live_view: dict[str, Any],
    *,
    day_str: str,
    disp: str,
    cal_updated_at: str | None,
    cal_unvalued_count: int,
    cal_covered_count: int,
    cal_closed_count: int,
    cal_total_count: int,
    cal_any_estimated: bool,
    currency_rows: list[dict[str, Any]],
    asset_rows: list[dict[str, Any]],
    all_flows: list[dict[str, Any]],
    base_notes: list[str],
) -> dict[str, Any]:
    """Assemble today's portfolio day detail using newer complete `portfolio_live` summary & curve,
    preserving any older `pnlcal` per-asset rows honestly with explicit time-gap notice (never fabricating details).
    """
    live_open = _to_decimal(live_view.get('opening_total')) or Decimal(0)
    live_close = _to_decimal(live_view.get('total_assets')) or Decimal(0)
    live_net = _to_decimal(live_view.get('net_pnl')) or Decimal(0)
    live_flow = _to_decimal(live_view.get('net_flow')) or Decimal(0)
    live_asset_chg = live_close - live_open
    bd = live_view.get('breakdown') or {}
    live_price_pnl = (
        (_to_decimal(bd.get('cn_fund')) or Decimal(0))
        + (_to_decimal(bd.get('equity')) or Decimal(0))
        + (_to_decimal(bd.get('crypto')) or Decimal(0))
    )
    live_fx_pnl = _to_decimal(bd.get('fx')) or (live_net - live_price_pnl)

    live_timeline: list[dict[str, str]] = []
    for lp in live_view.get('points') or []:
        lp_pnl = _to_decimal(lp.get('net_pnl')) or Decimal(0)
        lp_flow = _to_decimal(lp.get('net_flow')) or Decimal(0)
        live_timeline.append({
            't': lp['t'],
            'pnl': _fmt_money(lp_pnl, 6) or '0',
            'asset_change': _fmt_money(lp_pnl + lp_flow, 6) or '0',
        })

    live_upd_str = live_view.get('updated_at')
    live_dt = _parse_iso_bj(live_upd_str)
    cal_dt = _parse_iso_bj(cal_updated_at)
    live_hms = live_dt.strftime('%H:%M:%S') if live_dt else '最新'
    cal_hms = cal_dt.strftime('%H:%M:%S') if cal_dt else None

    diff_sec: int | None = None
    assets_stale = False
    assets_stale_notice: str | None = None
    if cal_dt is None:
        assets_stale = True
        assets_stale_notice = (
            f'头部总额、净收益与曲线已同步最新完整实时快照（{live_hms}）；当日逐资产日历明细尚未生成，待定时任务或手动补算后展示。'
        )
    else:
        if live_dt is not None:
            diff_sec = int((live_dt - cal_dt).total_seconds())
        lag_txt = _format_lag_cn(diff_sec or 0)
        if cal_unvalued_count > 0:
            assets_stale = True
            if diff_sec is not None and diff_sec >= 0:
                assets_stale_notice = (
                    f'头部总额、净收益与曲线已同步最新完整实时快照（{live_hms}）；下方逐资产明细为较早日历快照（{cal_hms}，滞后 {lag_txt}，当时缺 {cal_unvalued_count} 项），未伪造补齐，待下次日历补算后同步。'
                )
            else:
                assets_stale_notice = (
                    f'头部总额、净收益与曲线已同步完整实时快照（{live_hms}）；下方逐资产明细为 {cal_hms} 日历快照（当时缺 {cal_unvalued_count} 项），未伪造补齐，待下次日历补算后同步。'
                )
        elif diff_sec is not None and diff_sec > 0:
            assets_stale = True
            assets_stale_notice = (
                f'头部总额、净收益与曲线已同步最新实时快照（{live_hms}）；下方逐资产明细为较早日历快照（{cal_hms}，滞后 {lag_txt}）。'
            )

    dq = live_view.get('data_quality') or {}
    fsum = live_view.get('fund_summary') or {}
    is_est = bool(
        cal_any_estimated
        or dq.get('fx_is_estimated')
        or int(fsum.get('feeder_estimate_count') or 0) > 0
    )

    live_valued_cnt = int(live_view.get('valued_count') or 0)
    out_total = max(live_valued_cnt, cal_total_count)
    out_closed = min(cal_closed_count, out_total)
    out_covered = max(0, out_total - out_closed)

    out_notes: list[str] = []
    if assets_stale_notice:
        out_notes.append(assets_stale_notice)
    for n in base_notes:
        if '存在行情超时或未计价标的' in n:
            continue
        out_notes.append(n)
    if not base_notes:
        out_notes.append('今日尚未跨日结算，当前为暂估结果。')
        out_notes.append(f'按各时点可得汇率折算为 {disp}，包含汇率波动影响。')

    cal_alerts_today = market_sessions.get_calendar_coverage_alerts(cal_dt.date() if cal_dt else bj_today())
    cal_degraded_live = bool(dq.get('calendar_degraded'))
    return {
        'scope': 'portfolio',
        'date': day_str,
        'display_currency': disp,
        'currency': disp,
        'timezone': 'Asia/Shanghai',
        'status': 'degraded' if cal_degraded_live else 'provisional',
        'is_provisional': True,
        'is_estimated': is_est,
        'calendar_degraded': cal_degraded_live,
        'settlement_allowed': not cal_degraded_live,
        'calendar_alerts': dq.get('calendar_alerts') or cal_alerts_today,
        'is_complete_portfolio': True,
        'summary_source': 'live',
        'live_updated_at': live_upd_str,
        'assets_updated_at': cal_updated_at,
        'assets_stale': assets_stale,
        'assets_time_diff_sec': diff_sec,
        'assets_stale_notice': assets_stale_notice,
        'opening_total': _fmt_money(live_open, 6),
        'closing_total': _fmt_money(live_close, 6),
        'asset_change': _fmt_money(live_asset_chg, 6),
        'net_flow': _fmt_money(live_flow, 6),
        'net_pnl': _fmt_money(live_net, 6),
        'pnl': _fmt_money(live_net, 6),
        'price_pnl': _fmt_money(live_price_pnl, 6),
        'fx_pnl': _fmt_money(live_fx_pnl, 6),
        'covered_price_pnl': _fmt_money(live_price_pnl, 6),
        'covered_fx_pnl': _fmt_money(live_fx_pnl, 6),
        'covered_net_pnl': _fmt_money(live_net, 6),
        'unvalued_count': 0,
        'unvalued_items': [],
        'in_transit': live_view.get('in_transit') or {'subscription_total': '0', 'receivable_total': '0', 'total': '0', 'items': []},
        'pending_verification_count': 0,
        'pending_verification': [],
        'reconcile_diff': '0',
        'missing_fx_currencies': [],
        'covered_count': out_covered,
        'closed_count': out_closed,
        'missing_count': 0,
        'total_count': out_total,
        'currencies': currency_rows,
        'assets': asset_rows,
        'flows': all_flows,
        'timeline': live_timeline,
        'notes': out_notes,
        'updated_at': live_upd_str or cal_updated_at,
    }


def build_portfolio_day_detail(
    session,
    owner: str,
    target_day: date,
    display_currency: str,
    docs_by_currency: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Aggregate all original currencies for `target_day` into `display_currency` using opening/closing FX rates.

    Strictly guarantees: opening_total + net_flow + net_pnl == closing_total.
    """
    today = bj_today()
    day_str = target_day.isoformat()
    disp = display_currency.strip().upper() or 'CNY'

    if target_day > today:
        return {
            'scope': 'portfolio',
            'date': day_str,
            'display_currency': disp,
            'currency': disp,
            'timezone': 'Asia/Shanghai',
            'status': 'future',
            'is_provisional': False,
            'is_estimated': False,
            'opening_total': None,
            'closing_total': None,
            'asset_change': None,
            'net_flow': None,
            'net_pnl': None,
            'pnl': None,
            'price_pnl': None,
            'fx_pnl': None,
            'reconcile_diff': None,
            'missing_fx_currencies': [],
            'covered_count': 0,
            'closed_count': 0,
            'missing_count': 0,
            'total_count': 0,
            'currencies': [],
            'assets': [],
            'flows': [],
            'timeline': [],
            'notes': ['未来日期暂无数据。'],
            'updated_at': None,
        }

    if docs_by_currency is None:
        prefix = f'{CAL_PREFIX}:{owner}:'
        suffix = f':{day_str}'
        rows = session.scalars(select(Setting).where(Setting.key.startswith(prefix, autoescape=True))).all()
        docs_by_currency = {}
        for row in rows:
            if row.key.endswith(suffix) and isinstance(row.value, dict):
                parts = row.key.split(':')
                if len(parts) >= 4:
                    docs_by_currency[parts[2].upper()] = row.value

    if not docs_by_currency:
        if target_day == today:
            live_view = _load_today_complete_live_view(session, owner, day_str, disp)
            if live_view is not None:
                return _build_today_live_preferred_result(
                    live_view,
                    day_str=day_str,
                    disp=disp,
                    cal_updated_at=None,
                    cal_unvalued_count=0,
                    cal_covered_count=0,
                    cal_closed_count=0,
                    cal_total_count=0,
                    cal_any_estimated=False,
                    currency_rows=[],
                    asset_rows=[],
                    all_flows=[],
                    base_notes=[],
                )
        return {
            'scope': 'portfolio',
            'date': day_str,
            'display_currency': disp,
            'currency': disp,
            'timezone': 'Asia/Shanghai',
            'status': 'empty',
            'is_provisional': target_day == today,
            'is_estimated': False,
            'opening_total': None,
            'closing_total': None,
            'asset_change': None,
            'net_flow': None,
            'net_pnl': None,
            'pnl': None,
            'price_pnl': None,
            'fx_pnl': None,
            'reconcile_diff': None,
            'missing_fx_currencies': [],
            'covered_count': 0,
            'closed_count': 0,
            'missing_count': 0,
            'total_count': 0,
            'currencies': [],
            'assets': [],
            'flows': [],
            'timeline': [],
            'notes': ['该日期暂无全组合记录，可点击「补算全部资产近 7 日」生成。'],
            'updated_at': None,
        }

    fx_open_doc = fx_mod.get_historical_fx_rates(session, target_day - timedelta(days=1), allow_fetch=False)
    fx_close_doc = fx_mod.get_historical_fx_rates(session, target_day, allow_fetch=False)
    rates_open = (fx_open_doc or {}).get('rates') or {}
    rates_close = (fx_close_doc or {}).get('rates') or {}
    # If opening FX missing for a date while closing exists, mark estimated but never fabricate from future
    fx_estimated = bool((fx_open_doc or {}).get('is_estimated') or (fx_close_doc or {}).get('is_estimated'))

    opening_total = Decimal(0)
    closing_total = Decimal(0)
    net_flow_total = Decimal(0)
    price_pnl_total = Decimal(0)
    fx_pnl_total = Decimal(0)

    missing_fx_currencies: list[str] = []
    unverifiable_flow_currencies: list[str] = []
    flow_fx_estimated_currencies: list[str] = []
    unvalued_items: list[dict[str, Any]] = []
    pending_verification: list[dict[str, Any]] = []
    in_transit_sub_total = Decimal(0)
    in_transit_rec_total = Decimal(0)
    in_transit_items_all: list[dict[str, Any]] = []
    currency_rows: list[dict[str, Any]] = []
    asset_rows: list[dict[str, Any]] = []
    all_flows: list[dict[str, Any]] = []
    notes: list[str] = []

    covered_count = 0
    closed_count = 0
    missing_count = 0
    total_count = 0
    any_estimated = fx_estimated
    any_provisional = target_day == today
    calendar_degraded = False
    cash_conflict = False
    latest_updated_at: str | None = None

    # Intraday multi-currency timelines:
    # Each entry: {cur, r0, r1, open_orig, tmap, non_intraday_pnl, non_intraday_t, flow_fx_entries}
    intraday_parts: list[dict[str, Any]] = []
    from . import valuation_core as _vc

    for cur, doc in sorted(docs_by_currency.items()):
        upd = doc.get('updated_at')
        if upd and (latest_updated_at is None or upd > latest_updated_at):
            latest_updated_at = upd
        if doc.get('is_estimated'):
            any_estimated = True
        if doc.get('is_provisional'):
            any_provisional = True
        if doc.get('cash_conflict'):
            cash_conflict = True
            pending_verification.append({'currency': cur, 'reason': '反推现金为负，需核对账本和现金覆盖值。'})
        if doc.get('calendar_degraded') or (doc.get('settlement_allowed') is False and not doc.get('cash_conflict')):
            calendar_degraded = True
            any_provisional = True

        c_cov = int(doc.get('covered_count') or 0)
        c_cls = int(doc.get('closed_count') or 0)
        c_mis = int(doc.get('missing_count') or 0)
        c_tot = int(doc.get('total_count') or 0)
        covered_count += c_cov
        closed_count += c_cls
        missing_count += c_mis
        total_count += c_tot

        open_orig, close_orig, cash_o, cash_c, orig_pnl = _doc_opening_and_closing_orig(doc)
        has_raw_flows = 'external_flows' in doc and doc.get('external_flows') is not None
        raw_flows_val = doc.get('external_flows') if has_raw_flows else None
        raw_net_flow = doc.get('net_flow')
        if raw_net_flow is not None:
            orig_net_flow_opt = _to_decimal(raw_net_flow)
        elif isinstance(raw_flows_val, (list, tuple)):
            # Legacy record missing `net_flow` but having `external_flows`: sum original-currency amounts
            sum_f = Decimal(0)
            valid_sum = True
            for f_it in raw_flows_val:
                if not isinstance(f_it, dict):
                    valid_sum = False
                    break
                amt_it = _to_decimal(f_it.get('amount'))
                if amt_it is None:
                    valid_sum = False
                    break
                sum_f += amt_it
            orig_net_flow_opt = sum_f if valid_sum else None
        else:
            orig_net_flow_opt = Decimal(0)

        for pv_item in doc.get('pending_verification') or []:
            if isinstance(pv_item, dict):
                pending_verification.append(pv_item)

        # Identify genuinely unvalued/timed-out assets (distinct from pure-bond carry_nav whose principal is known)
        for a in doc.get('assets') or []:
            tier = a.get('valuation_tier')
            is_carry_nav = tier == 'carry_nav' or (
                tier is None and a.get('market') == 'FUND_CN' and a.get('ref_price') is not None and a.get('quantity') is not None
            )
            if tier == 'unvalued' or (a.get('status') == 'missing' and not is_carry_nav):
                unvalued_items.append({
                    'asset_key': a.get('asset_key') or '',
                    'symbol': a.get('symbol') or '',
                    'currency': cur,
                    'reason': a.get('error') or '行情超时或缺失',
                })

        r0 = Decimal(1) if cur == disp else fx_mod.cross_rate(cur, disp, rates_open)
        r1 = Decimal(1) if cur == disp else fx_mod.cross_rate(cur, disp, rates_close)

        if r0 is None or r1 is None:
            missing_fx_currencies.append(cur)
            currency_rows.append({
                'currency': cur,
                'status': doc.get('status') or 'missing',
                'missing_fx': True,
                'fx_rate_open': _fmt_money(r0, 6) if r0 is not None else None,
                'fx_rate_close': _fmt_money(r1, 6) if r1 is not None else None,
                'opening_orig': _fmt_money(open_orig, 6),
                'closing_orig': _fmt_money(close_orig, 6),
                'cash_close_orig': _fmt_money(cash_c, 6),
                'orig_pnl': doc.get('net_pnl', doc.get('pnl')),
                'price_pnl': None,
                'fx_pnl': None,
                'total_contrib': None,
            })
            continue

        cur_tol = Decimal('1') if cur == 'JPY' else (
            Decimal('0.02') if cur in {'USD', 'CNY', 'HKD', 'MYR', 'EUR', 'GBP', 'SGD', 'USDT', 'USDC'} else Decimal('0.01')
        )
        flow_res = _vc.resolve_day_external_flows_in_display(
            raw_flows=raw_flows_val,
            net_flow_orig=orig_net_flow_opt,  # type: ignore[arg-type]
            src_currency=cur,
            dst_currency=disp,
            rate_close=r1,
            tolerance=cur_tol,
        )
        if not flow_res['ok']:
            unverifiable_flow_currencies.append(cur)
            if flow_res['reason_code'] == 'multi_flow_fx_unverifiable':
                pending_verification.append({
                    'currency': cur,
                    'reason': f'{cur} 当日存在多笔外部资金流但缺少逐笔折算至 {disp} 的汇率，无法核实汇兑影响，已隐藏不可靠显示币种合计（原币不受影响）。',
                })
            else:
                pending_verification.append({
                    'currency': cur,
                    'reason': f'{cur} 当日外部资金流明细与原币净流不符或含异常条目，已隐藏不可靠显示币种合计（原币不受影响）。',
                })
            currency_rows.append({
                'currency': cur,
                'status': doc.get('status') or 'partial',
                'missing_fx': False,
                'flow_fx_unverifiable': True,
                'flow_fx_reason': flow_res['reason_code'],
                'fx_rate_open': _fmt_money(r0, 6),
                'fx_rate_close': _fmt_money(r1, 6),
                'opening_orig': _fmt_money(open_orig, 6),
                'closing_orig': _fmt_money(close_orig, 6),
                'cash_close_orig': _fmt_money(cash_c, 6),
                'orig_pnl': doc.get('net_pnl', doc.get('pnl')),
                'price_pnl': None,
                'fx_pnl': None,
                'total_contrib': None,
            })
            continue

        if flow_res['is_estimated']:
            any_estimated = True
            flow_fx_estimated_currencies.append(cur)

        assert orig_net_flow_opt is not None and flow_res['flow_disp'] is not None
        with localcontext() as ctx:
            ctx.prec = 48
            v_open_c = open_orig * r0
            v_close_c = close_orig * r1
            f_c = flow_res['flow_disp']
            price_pnl_c = orig_pnl * r1
            total_contrib_c = v_close_c - v_open_c - f_c
            flow_fx_adj = sum(
                (cf['amount'] * (r1 - cf['eff_fx_rate']) for cf in flow_res['converted_flows']),
                Decimal(0),
            )
            fx_pnl_c = (total_contrib_c - price_pnl_c) if flow_fx_adj != 0 else (open_orig * (r1 - r0))

        opening_total += v_open_c
        closing_total += v_close_c
        net_flow_total += f_c
        price_pnl_total += price_pnl_c
        fx_pnl_total += fx_pnl_c
        sub_orig = _to_decimal(doc.get('in_transit_subscription')) or Decimal(0)
        rec_orig = _to_decimal(doc.get('in_transit_receivable')) or Decimal(0)
        in_transit_sub_total += sub_orig * r1
        in_transit_rec_total += rec_orig * r1
        for it_item in doc.get('in_transit_items') or []:
            if isinstance(it_item, dict):
                it_amt = _to_decimal(it_item.get('amount')) or Decimal(0)
                in_transit_items_all.append({
                    **it_item,
                    'display_currency': disp,
                    'converted_amount': _fmt_money(it_amt * r1, 6),
                })

        currency_rows.append({
            'currency': cur,
            'status': doc.get('status') or 'ok',
            'missing_fx': False,
            'fx_rate_open': _fmt_money(r0, 6),
            'fx_rate_close': _fmt_money(r1, 6),
            'opening_orig': _fmt_money(open_orig, 6),
            'closing_orig': _fmt_money(close_orig, 6),
            'opening_converted': _fmt_money(v_open_c, 6),
            'closing_converted': _fmt_money(v_close_c, 6),
            'cash_close_orig': _fmt_money(cash_c, 6),
            'orig_pnl': doc.get('net_pnl', doc.get('pnl')),
            'price_pnl': _fmt_money(price_pnl_c, 6),
            'fx_pnl': _fmt_money(fx_pnl_c, 6),
            'total_contrib': _fmt_money(total_contrib_c, 6),
        })

        flow_fx_entries: list[tuple[str | None, Decimal, Decimal]] = []
        for cf in flow_res['converted_flows']:
            f_item = dict(cf['item'])
            all_flows.append({
                **f_item,
                'converted_amount': _fmt_money(cf['converted_amount'], 6),
                'fx_rate': _fmt_money(cf['eff_fx_rate'], 6),
                'fx_evidenced': bool(cf['fx_evidenced']),
                'display_currency': disp,
            })
            if cf['eff_fx_rate'] != r1:
                ft_str = str(f_item.get('t') or '').strip() or None
                flow_fx_entries.append((ft_str, cf['amount'], cf['eff_fx_rate']))

        # Per-asset converted rows & capture settled/proxy non-intraday asset PnL (e.g. FUND_CN with points=[])
        non_intraday_pnl = Decimal(0)
        has_proxy_fund = False
        for a in doc.get('assets') or []:
            a_pnl = _to_decimal(a.get('pnl'))
            a_qty = _to_decimal(a.get('quantity'))
            a_ref = _to_decimal(a.get('ref_price'))
            a_open_orig = (a_qty * a_ref) if (a_qty is not None and a_ref is not None) else Decimal(0)
            a_price_conv = (a_pnl * r1) if a_pnl is not None else None
            a_fx_conv = a_open_orig * (r1 - r0) if a_open_orig > 0 else Decimal(0)
            a_total_conv = (a_price_conv + a_fx_conv) if a_price_conv is not None else None
            if a_pnl is not None and a_pnl != 0 and not (a.get('points') or []):
                non_intraday_pnl += a_pnl
                if a.get('is_proxy_estimate'):
                    has_proxy_fund = True
            asset_rows.append({
                **a,
                'orig_currency': cur,
                'converted_price_pnl': _fmt_money(a_price_conv, 6),
                'fx_pnl': _fmt_money(a_fx_conv, 6),
                'total_contrib': _fmt_money(a_total_conv, 6),
                'display_currency': disp,
            })

        # Show the non-asset contribution once, including any unresolved residual.
        cash_income = orig_pnl - (_to_decimal(doc.get('pnl')) or Decimal(0)) if doc.get('net_pnl') is not None else Decimal(0)
        if cash_o > 0 or cash_c > 0 or cash_income:
            cash_fx = cash_o * (r1 - r0)
            asset_rows.append({
                'asset_key': f'cash:{cur}',
                'symbol': f'{cur} 现金',
                'orig_currency': cur,
                'asset_type': 'cash',
                'market': '',
                'market_symbol': '',
                'quantity': _fmt_money(cash_c, 6),
                'quantity_basis': 'cash_balance',
                'is_estimated': False,
                'ref_price': '1',
                'end_price': '1',
                'pnl': _fmt_money(cash_income, 6) if cash_income else '0',
                'ledger_components': doc.get('ledger_components'),
                'unattributed_pnl': doc.get('unattributed_pnl'),
                'converted_price_pnl': _fmt_money(cash_income * r1, 6) if cash_income else '0',
                'fx_pnl': _fmt_money(cash_fx, 6),
                'total_contrib': _fmt_money(cash_fx + cash_income * r1, 6),
                'display_currency': disp,
                'status': 'ok',
                'source': '现金余额',
                'error': None,
                'points': [],
            })

        # Intraday timeline contribution for this currency (plus any settled/estimated FUND_CN PnL!)
        tmap: dict[str, Decimal] = {}
        for pt in doc.get('timeline') or []:
            val = _to_decimal(pt.get('pnl'))
            if val is not None:
                tmap[pt['t']] = val
        # Reconcile any residual non-intraday PnL (e.g. settled FUND_CN with points=[]) so curve end == net_pnl!
        last_tmap_val = tmap[sorted(tmap)[-1]] if tmap else Decimal(0)
        residual_non_intraday = orig_pnl - last_tmap_val
        if abs(residual_non_intraday) < Decimal('0.000001'):
            residual_non_intraday = non_intraday_pnl
        if tmap or residual_non_intraday != 0 or (r1 != r0 and open_orig > 0) or flow_fx_entries:
            settle_t = '15:00' if has_proxy_fund else ('20:00' if not is_today_flag else bj_now().strftime('%H:%M')) if (is_today_flag := (target_day == today)) else '20:00'
            intraday_parts.append({
                'cur': cur,
                'r0': r0,
                'r1': r1,
                'open_orig': open_orig,
                'tmap': tmap,
                'non_intraday_pnl': residual_non_intraday,
                'non_intraday_t': settle_t,
                'flow_fx_entries': flow_fx_entries,
            })

    # Build combined multi-currency intraday timeline using per-point available FX (NEVER stamping EOD r1/fx_c on 00:00!)
    # and including settled/estimated FUND_CN & per-flow FX contributions so timeline[-1]['pnl'] == net_pnl exactly.
    has_complete_fx = len(missing_fx_currencies) == 0 and len(unverifiable_flow_currencies) == 0
    has_unvalued = len(unvalued_items) > 0
    has_pending_ver = len(pending_verification) > 0
    asset_change = closing_total - opening_total
    net_pnl = asset_change - net_flow_total
    reconcile_diff = net_pnl - price_pnl_total - fx_pnl_total

    # Prefer shared persisted portfolio_live per-point FX curve when available and reconciled with calendar totals
    timeline: list[dict[str, str]] = []
    used_shared_live_timeline = False
    if has_complete_fx and not has_unvalued and not has_pending_ver:
        try:
            from .portfolio_live import LIVE_SCHEMA_VERSION, _convert_stored_live_doc, live_setting_key
            live_row = session.get(Setting, live_setting_key(owner, day_str))
            if live_row and isinstance(live_row.value, dict) and live_row.value.get('schema') == LIVE_SCHEMA_VERSION:
                live_view = _convert_stored_live_doc(live_row.value, disp, mode='auto')
                live_pts = live_view.get('points') or []
                live_net = _to_decimal(live_view.get('net_pnl'))
                if live_pts and live_net is not None and abs(live_net - net_pnl) <= Decimal('0.02'):
                    for lp in live_pts:
                        lp_pnl = _to_decimal(lp.get('net_pnl')) or Decimal(0)
                        lp_flow = _to_decimal(lp.get('net_flow')) or Decimal(0)
                        timeline.append({
                            't': lp['t'],
                            'pnl': _fmt_money(lp_pnl, 6) or '0',
                            'asset_change': _fmt_money(lp_pnl + lp_flow, 6) or '0',
                        })
                    used_shared_live_timeline = True
        except Exception:
            used_shared_live_timeline = False

    if not used_shared_live_timeline:
        fx_cutoff_bj = fx_effective_cutoff_bj(fx_open_doc, fx_close_doc, target_day)
        fx_cutoff_t = fx_cutoff_bj.strftime('%H:%M') if fx_cutoff_bj is not None else None

        time_set: set[str] = set()
        for part in intraday_parts:
            time_set.update(part['tmap'].keys())
            if part['non_intraday_pnl'] != 0:
                time_set.add(part['non_intraday_t'])
        for f in all_flows:
            if f.get('t'):
                time_set.add(f['t'])
        if time_set:
            time_set.add('00:00')
            if fx_cutoff_t is not None and fx_cutoff_t > max(time_set):
                time_set.add(fx_cutoff_t)

        all_times = sorted(time_set)
        if all_times:
            last_orig = [Decimal(0)] * len(intraday_parts)
            last_idx = len(all_times) - 1
            for t_idx, t in enumerate(all_times):
                is_start = (t_idx == 0 and t == '00:00' and len(all_times) > 1)
                is_last = (t_idx == last_idx)
                p_sum = Decimal(0)
                for idx, part in enumerate(intraday_parts):
                    tm = part['tmap']
                    if t in tm:
                        last_orig[idx] = tm[t]
                    cur_orig_pnl = last_orig[idx]
                    if part['non_intraday_pnl'] != 0 and not is_start and (is_last or t >= part['non_intraday_t']):
                        cur_orig_pnl = cur_orig_pnl + part['non_intraday_pnl']
                    if is_start:
                        r_t = part['r0']
                    elif is_last or fx_cutoff_t is None or t >= fx_cutoff_t:
                        r_t = part['r1']
                    else:
                        r_t = part['r0']
                    fx_c_t = part['open_orig'] * (r_t - part['r0'])
                    for ft_str, f_orig_amt, eff_r_f in part.get('flow_fx_entries') or ():
                        if is_last or (not is_start and ft_str and ft_str <= t):
                            fx_c_t += f_orig_amt * (r_t - eff_r_f)
                    p_sum += cur_orig_pnl * r_t + fx_c_t

                flow_so_far = sum(
                    (_to_decimal(f.get('converted_amount')) or Decimal(0) for f in all_flows if (f.get('t') or '') <= t),
                    Decimal(0),
                )
                timeline.append({
                    't': t,
                    'pnl': _fmt_money(p_sum, 6) or '0',
                    'asset_change': _fmt_money(p_sum + flow_so_far, 6) or '0',
                })

    if has_unvalued or not has_complete_fx or has_pending_ver:
        day_status = 'partial' if (covered_count > 0 or closed_count > 0 or closing_total > 0) else 'missing'
    elif any_provisional:
        day_status = 'provisional' if (covered_count > 0 or closed_count > 0 or closing_total > 0) else 'missing'
    elif missing_count > 0:
        day_status = 'partial' if (covered_count > 0 or closed_count > 0) else 'missing'
    elif covered_count == 0 and closed_count > 0:
        day_status = 'provisional' if calendar_degraded else 'closed'
    else:
        day_status = 'provisional' if calendar_degraded else 'final'

    if missing_fx_currencies:
        notes.append(f'缺少 {", ".join(missing_fx_currencies)} 折算至 {disp} 的历史汇率，完整合计暂不可用。')
    if unverifiable_flow_currencies:
        notes.append(
            f'{", ".join(unverifiable_flow_currencies)} 存在无法核实的同日多笔外部资金流汇率或原币净流对账异常，已隐藏不可靠显示币种合计（原币不受影响）。'
        )
    if flow_fx_estimated_currencies:
        notes.append(
            f'{", ".join(flow_fx_estimated_currencies)} 外部资金流缺少逐笔汇率或为旧版单日净流记录，已按当日收盘汇率估算折算。'
        )
    if has_unvalued:
        bad_syms = '、'.join(sorted({u['symbol'] for u in unvalued_items if u.get('symbol')}))
        notes.append(f'存在行情超时或未计价标的（{bad_syms}），暂不显示全组合总额与完整净收益，仅展示已覆盖资产部分损益。')
    if has_pending_ver:
        notes.append(f'存在 {len(pending_verification)} 项在途/资金变动记录缺少生效时间、资金来源或确认金额，已标记待核对，暂不显示完整净收益。')
    if fx_estimated:
        notes.append('含周末/休市沿用最近有效汇率或稳定币估算汇率。')
    if missing_count > len(unvalued_items):
        notes.append(f'有 {missing_count - len(unvalued_items)} 项日更基金待晚间净值公布，本金按最近官方净值保留在总资产内。')
    if target_day == today and any_provisional:
        notes.append('今日尚未跨日结算，当前为暂估结果。')
    if calendar_degraded:
        notes.append('沪深交易日历已超出官方覆盖范围（按工作日时段降级运行，标明降级且禁止正式结算）；请补充官方本地日历。')
    notes.append(f'按各时点可得汇率折算为 {disp}，包含汇率波动影响。')

    can_show_full = has_complete_fx and (not has_unvalued) and (not has_pending_ver) and (covered_count > 0 or closed_count > 0 or closing_total > 0)

    # For TODAY ONLY (never alter historical days!): prefer a newer or complete `portfolio_live` summary & curve
    # over an older or incomplete `pnlcal` snapshot, while preserving older asset details with an explicit time-gap notice.
    if target_day == today:
        live_view = _load_today_complete_live_view(session, owner, day_str, disp)
        if live_view is not None:
            live_dt = _parse_iso_bj(live_view.get('updated_at'))
            cal_dt = _parse_iso_bj(latest_updated_at)
            live_is_newer = (cal_dt is None) or (live_dt is not None and live_dt >= cal_dt)
            if not cash_conflict and ((not can_show_full) or live_is_newer):
                return _build_today_live_preferred_result(
                    live_view,
                    day_str=day_str,
                    disp=disp,
                    cal_updated_at=latest_updated_at,
                    cal_unvalued_count=len(unvalued_items),
                    cal_covered_count=covered_count,
                    cal_closed_count=closed_count,
                    cal_total_count=total_count,
                    cal_any_estimated=any_estimated,
                    currency_rows=currency_rows,
                    asset_rows=asset_rows,
                    all_flows=all_flows,
                    base_notes=notes,
                )

    calendar_alerts = market_sessions.get_calendar_coverage_alerts(today)
    return {
        'scope': 'portfolio',
        'date': day_str,
        'display_currency': disp,
        'currency': disp,
        'timezone': 'Asia/Shanghai',
        'status': day_status,
        'is_provisional': any_provisional,
        'is_estimated': any_estimated,
        'calendar_degraded': calendar_degraded,
        'settlement_allowed': not calendar_degraded,
        'calendar_alerts': calendar_alerts,
        'is_complete_portfolio': can_show_full,
        'summary_source': 'calendar',
        'live_updated_at': None,
        'assets_updated_at': latest_updated_at,
        'assets_stale': False,
        'assets_time_diff_sec': 0,
        'assets_stale_notice': None,
        'opening_total': _fmt_money(opening_total, 6) if can_show_full else None,
        'closing_total': _fmt_money(closing_total, 6) if can_show_full else None,
        'asset_change': _fmt_money(asset_change, 6) if can_show_full else None,
        'net_flow': _fmt_money(net_flow_total, 6) if has_complete_fx else None,
        'net_pnl': _fmt_money(net_pnl, 6) if can_show_full else None,
        'pnl': _fmt_money(net_pnl, 6) if can_show_full else None,
        'price_pnl': _fmt_money(price_pnl_total, 6) if can_show_full else None,
        'fx_pnl': _fmt_money(fx_pnl_total, 6) if can_show_full else None,
        'covered_price_pnl': _fmt_money(price_pnl_total, 6) if has_complete_fx else None,
        'covered_fx_pnl': _fmt_money(fx_pnl_total, 6) if has_complete_fx else None,
        'covered_net_pnl': _fmt_money(net_pnl, 6) if has_complete_fx else None,
        'unvalued_count': len(unvalued_items),
        'unvalued_items': unvalued_items,
        'in_transit': {
            'subscription_total': _fmt_money(in_transit_sub_total, 6) or '0',
            'receivable_total': _fmt_money(in_transit_rec_total, 6) or '0',
            'total': _fmt_money(in_transit_sub_total + in_transit_rec_total, 6) or '0',
            'items': in_transit_items_all,
        },
        'pending_verification_count': len(pending_verification),
        'pending_verification': pending_verification,
        'reconcile_diff': _fmt_money(reconcile_diff, 6) if (can_show_full and abs(reconcile_diff) > Decimal('0.00001')) else '0',
        'missing_fx_currencies': missing_fx_currencies,
        'covered_count': covered_count,
        'closed_count': closed_count,
        'missing_count': missing_count,
        'total_count': total_count,
        'currencies': currency_rows,
        'assets': asset_rows,
        'flows': all_flows,
        'timeline': timeline,
        'notes': notes,
        'updated_at': latest_updated_at,
    }


def _load_calendar_contemporaneous_events(
    session,
    owner: str,
    *,
    currency: str | None,
    date_from: date,
    date_to: date,
    max_events: int = 40,
) -> tuple[dict[str, list[dict[str, Any]]], str, int, bool]:
    """Read-only N3 contemporaneous event markers grouped by BJ date (strictly non-causal)."""
    from . import news_exposure as _ne

    try:
        res = _ne.collect_contemporaneous_event_markers_paged(
            session,
            owner,
            currency=currency,
            date_from=date_from,
            date_to=date_to,
            max_events=max_events,
        )
    except Exception:
        return {}, _ne.CONTEMPORANEOUS_DISCLAIMER, 0, False
    grouped: dict[str, list[dict[str, Any]]] = {}
    for m in res.items:
        grouped.setdefault(m.date_bj, []).append(m.model_dump())
    return grouped, res.disclaimer, res.total_matched, res.has_more


@router.get('/api/calendar/month')
def get_calendar_month(
    month: str | None = Query(default=None, description='YYYY-MM (Beijing Time)'),
    currency: str | None = Query(default=None),
    scope: str = Query(default='currency', pattern='^(currency|portfolio)$'),
    display_currency: str | None = Query(default=None),
):
    owner = require_active_owner()
    today = bj_today()
    month_str = month or today.strftime('%Y-%m')
    _parse_month(month_str)

    if scope == 'portfolio':
        disp = (display_currency or currency or 'CNY').strip().upper()
        with Session() as s:
            available = _available_currencies_for_owner(s, owner)
            prefix = f'{CAL_PREFIX}:{owner}:'
            all_rows = s.scalars(select(Setting).where(Setting.key.startswith(prefix, autoescape=True))).all()
            meta_row = s.get(Setting, meta_setting_key(owner))
            meta = meta_row.value if meta_row and isinstance(meta_row.value, dict) else None

            by_date: dict[str, dict[str, dict[str, Any]]] = {}
            for row in all_rows:
                if not isinstance(row.value, dict):
                    continue
                parts = row.key.split(':')
                if len(parts) < 4:
                    continue
                cur_code = parts[2].upper()
                d_str = parts[3]
                if not d_str.startswith(f'{month_str}-') or d_str > today.isoformat():
                    continue
                by_date.setdefault(d_str, {})[cur_code] = row.value

            # If today has a complete `portfolio_live` snapshot even before the hourly calendar job creates `pnlcal` docs,
            # ensure today's cell is included in the portfolio month grid!
            today_str = today.isoformat()
            if today_str.startswith(f'{month_str}-') and today_str not in by_date:
                if _load_today_complete_live_view(s, owner, today_str, disp) is not None:
                    by_date[today_str] = {}

            days_out: list[dict[str, Any]] = []
            month_net_pnl = Decimal(0)
            month_asset_change = Decimal(0)
            month_net_flow = Decimal(0)
            month_fx_pnl = Decimal(0)
            has_any_day = False
            complete_days = 0
            provisional_days = 0
            positive_days = 0
            negative_days = 0
            flat_days = 0
            closing_total_latest: str | None = None

            for d_str in sorted(by_date.keys()):
                detail = build_portfolio_day_detail(s, owner, date.fromisoformat(d_str), disp, docs_by_currency=by_date[d_str])
                p_dec = _to_decimal(detail.get('net_pnl'))
                ac_dec = _to_decimal(detail.get('asset_change'))
                nf_dec = _to_decimal(detail.get('net_flow'))
                fx_dec = _to_decimal(detail.get('fx_pnl'))
                if detail.get('closing_total') is not None:
                    closing_total_latest = detail['closing_total']
                if p_dec is not None:
                    month_net_pnl += p_dec
                    has_any_day = True
                    if detail['status'] in {'final', 'closed'}:
                        complete_days += 1
                        if p_dec > 0:
                            positive_days += 1
                        elif p_dec < 0:
                            negative_days += 1
                        else:
                            flat_days += 1
                    elif detail['status'] == 'provisional':
                        provisional_days += 1
                if ac_dec is not None:
                    month_asset_change += ac_dec
                if nf_dec is not None:
                    month_net_flow += nf_dec
                if fx_dec is not None:
                    month_fx_pnl += fx_dec

                days_out.append({
                    'date': d_str,
                    'currency': disp,
                    'status': detail['status'],
                    'is_provisional': detail['is_provisional'],
                    'is_estimated': detail['is_estimated'],
                    'pnl': detail['net_pnl'],
                    'net_pnl': detail['net_pnl'],
                    'asset_change': detail['asset_change'],
                    'net_flow': detail['net_flow'],
                    'fx_pnl': detail['fx_pnl'],
                    'opening_total': detail['opening_total'],
                    'closing_total': detail['closing_total'],
                    'covered_count': detail['covered_count'],
                    'closed_count': detail['closed_count'],
                    'missing_count': detail['missing_count'],
                    'total_count': detail['total_count'],
                    'missing_fx_currencies': detail['missing_fx_currencies'],
                    'updated_at': detail['updated_at'],
                })

        display_options = list(dict.fromkeys(['CNY', 'USD', 'USDT', 'MYR', 'HKD', 'EUR', 'JPY', 'GBP', *available]))
        calendar_alerts = market_sessions.get_calendar_coverage_alerts(today)
        m_y, m_m = map(int, month_str.split('-'))
        m_first = date(m_y, m_m, 1)
        m_last = date(m_y, m_m, calendar.monthrange(m_y, m_m)[1])
        with Session() as s_ev:
            ev_by_date, ev_disc, ev_total, ev_has_more = _load_calendar_contemporaneous_events(
                s_ev, owner, currency=None, date_from=m_first, date_to=m_last
            )
        return {
            'scope': 'portfolio',
            'month': month_str,
            'display_currency': disp,
            'currency': disp,
            'available_currencies': available,
            'display_currencies': display_options,
            'today_bj': today.isoformat(),
            'timezone': 'Asia/Shanghai',
            'calendar_alerts': calendar_alerts,
            'calendar_degraded': any(bool(a.get('degraded')) for a in calendar_alerts),
            'month_total_pnl': _fmt_money(month_net_pnl, 6) if has_any_day else None,
            'month_net_pnl': _fmt_money(month_net_pnl, 6) if has_any_day else None,
            'month_asset_change': _fmt_money(month_asset_change, 6) if has_any_day else None,
            'month_net_flow': _fmt_money(month_net_flow, 6) if has_any_day else None,
            'month_fx_pnl': _fmt_money(month_fx_pnl, 6) if has_any_day else None,
            'closing_total_assets': closing_total_latest,
            'covered_days': complete_days + provisional_days,
            'complete_days': complete_days,
            'provisional_days': provisional_days,
            'positive_days': positive_days,
            'negative_days': negative_days,
            'flat_days': flat_days,
            'days': days_out,
            'contemporaneous_events_by_date': ev_by_date,
            'contemporaneous_events_total': ev_total,
            'contemporaneous_events_has_more': ev_has_more,
            'contemporaneous_events_disclaimer': ev_disc,
            'last_job_run': meta,
        }

    with Session() as s:
        available = _available_currencies_for_owner(s, owner)
        selected_cur = (currency or '').strip().upper()
        if not selected_cur:
            selected_cur = available[0] if available else 'USD'

        prefix = f'{CAL_PREFIX}:{owner}:{selected_cur}:{month_str}-'
        rows = s.scalars(select(Setting).where(Setting.key.startswith(prefix, autoescape=True))).all()
        meta_row = s.get(Setting, meta_setting_key(owner))
        meta = meta_row.value if meta_row and isinstance(meta_row.value, dict) else None

    days: list[dict[str, Any]] = []
    month_total = Decimal(0)
    has_any_pnl = False
    monthly_net = Decimal(0)
    net_available = False
    net_incomplete = False
    covered_days = 0
    positive_days = 0
    negative_days = 0

    for row in sorted(rows, key=lambda r: r.key):
        doc = row.value if isinstance(row.value, dict) else None
        if not doc or not doc.get('date'):
            continue
        # Never expose future dates
        if doc['date'] > today.isoformat():
            continue
        net_dec = _to_decimal(doc.get('net_pnl'))
        if net_dec is not None:
            monthly_net += net_dec
            net_available = True
        elif doc.get('status') != 'empty':
            net_incomplete = True
        pnl_dec = _to_decimal(doc.get('pnl'))
        if pnl_dec is not None:
            month_total += pnl_dec
            has_any_pnl = True
            if doc.get('status') not in {'closed', 'empty'}:
                covered_days += 1
            if pnl_dec > 0:
                positive_days += 1
            elif pnl_dec < 0:
                negative_days += 1
        days.append({
            'date': doc['date'],
            'currency': doc.get('currency') or selected_cur,
            'status': doc.get('status') or 'missing',
            'is_provisional': bool(doc.get('is_provisional')),
            'is_estimated': bool(doc.get('is_estimated')),
            'pnl': doc.get('pnl'),
            'net_pnl': doc.get('net_pnl'),
            'calculation_version': doc.get('calculation_version', 1),
            'cash_conflict': bool(doc.get('cash_conflict')),
            'covered_count': int(doc.get('covered_count') or 0),
            'closed_count': int(doc.get('closed_count') or 0),
            'missing_count': int(doc.get('missing_count') or 0),
            'total_count': int(doc.get('total_count') or 0),
            'updated_at': doc.get('updated_at'),
        })

    calendar_alerts = market_sessions.get_calendar_coverage_alerts(today)
    m_y, m_m = map(int, month_str.split('-'))
    m_first = date(m_y, m_m, 1)
    m_last = date(m_y, m_m, calendar.monthrange(m_y, m_m)[1])
    with Session() as s_ev:
        ev_by_date, ev_disc, ev_total, ev_has_more = _load_calendar_contemporaneous_events(
            s_ev, owner, currency=selected_cur, date_from=m_first, date_to=m_last
        )
    return {
        'month': month_str,
        'currency': selected_cur,
        'available_currencies': available,
        'today_bj': today.isoformat(),
        'timezone': 'Asia/Shanghai',
        'calendar_alerts': calendar_alerts,
        'calendar_degraded': any(bool(a.get('degraded')) for a in calendar_alerts),
        'month_total_pnl': _fmt_money(month_total, 6) if has_any_pnl else None,
        'month_net_pnl': _fmt_money(monthly_net, 6) if net_available and not net_incomplete else None,
        'covered_days': covered_days,
        'positive_days': positive_days,
        'negative_days': negative_days,
        'days': days,
        'contemporaneous_events_by_date': ev_by_date,
        'contemporaneous_events_total': ev_total,
        'contemporaneous_events_has_more': ev_has_more,
        'contemporaneous_events_disclaimer': ev_disc,
        'last_job_run': meta,
    }


@router.get('/api/calendar/day')
def get_calendar_day(
    date_str: str = Query(..., alias='date', description='YYYY-MM-DD (Beijing Time)'),
    currency: str | None = Query(default=None, description='Currency code e.g. USD'),
    scope: str = Query(default='currency', pattern='^(currency|portfolio)$'),
    display_currency: str | None = Query(default=None),
):
    owner = require_active_owner()
    target_day = _parse_date(date_str)
    today = bj_today()

    if scope == 'portfolio':
        disp = (display_currency or currency or 'CNY').strip().upper()
        with Session() as s:
            detail = build_portfolio_day_detail(s, owner, target_day, disp)
            ev_by_date, ev_disc, ev_total, ev_has_more = _load_calendar_contemporaneous_events(
                s, owner, currency=None, date_from=target_day, date_to=target_day
            )
            detail['contemporaneous_events'] = ev_by_date.get(date_str, [])
            detail['contemporaneous_events_total'] = ev_total
            detail['contemporaneous_events_has_more'] = ev_has_more
            detail['contemporaneous_events_disclaimer'] = ev_disc
            return detail

    cur = (currency or 'USD').strip().upper()

    if target_day > today:
        with Session() as s_ev:
            ev_by_date, ev_disc, ev_total, ev_has_more = _load_calendar_contemporaneous_events(
                s_ev, owner, currency=cur, date_from=target_day, date_to=target_day
            )
        return {
            'date': date_str,
            'currency': cur,
            'timezone': 'Asia/Shanghai',
            'status': 'future',
            'is_provisional': False,
            'is_estimated': False,
            'pnl': None,
            'covered_count': 0,
            'closed_count': 0,
            'missing_count': 0,
            'total_count': 0,
            'timeline': [],
            'assets': [],
            'notes': ['未来日期暂无数据。'],
            'contemporaneous_events': ev_by_date.get(date_str, []),
            'contemporaneous_events_total': ev_total,
            'contemporaneous_events_has_more': ev_has_more,
            'contemporaneous_events_disclaimer': ev_disc,
            'updated_at': None,
        }

    with Session() as s:
        row = s.get(Setting, day_setting_key(owner, cur, date_str))
        ev_by_date, ev_disc, ev_total, ev_has_more = _load_calendar_contemporaneous_events(
            s, owner, currency=cur, date_from=target_day, date_to=target_day
        )
        if row and isinstance(row.value, dict):
            cal_alerts = market_sessions.get_calendar_coverage_alerts(today)
            return {
                **row.value,
                'calendar_alerts': cal_alerts,
                'calendar_degraded': bool(row.value.get('calendar_degraded')) or any(bool(a.get('degraded')) for a in cal_alerts),
                'contemporaneous_events': ev_by_date.get(date_str, []),
                'contemporaneous_events_total': ev_total,
                'contemporaneous_events_has_more': ev_has_more,
                'contemporaneous_events_disclaimer': ev_disc,
            }

    return {
        'date': date_str,
        'currency': cur,
        'timezone': 'Asia/Shanghai',
        'status': 'empty',
        'is_provisional': target_day == today,
        'is_estimated': False,
        'pnl': None,
        'covered_count': 0,
        'closed_count': 0,
        'missing_count': 0,
        'total_count': 0,
        'timeline': [],
        'assets': [],
        'notes': ['该日期尚未计算或暂无记录，可点击「刷新 / 补算」获取近几日行情。'],
        'contemporaneous_events': ev_by_date.get(date_str, []),
        'contemporaneous_events_total': ev_total,
        'contemporaneous_events_has_more': ev_has_more,
        'contemporaneous_events_disclaimer': ev_disc,
        'updated_at': None,
    }


class CalendarRefreshInput(BaseModel):
    date: str | None = None
    currency: str | None = None
    days: int = Field(default=DEFAULT_BACKFILL_DAYS, ge=1, le=MAX_BACKFILL_DAYS)
    force: bool = False


def has_pending_fund_cn_nav(session, owner: str, target_day: date | None = None) -> bool:
    """Return True if owner has any FUND_CN position on target_day still missing official NAV or using proxy estimate."""
    d = target_day or bj_today()
    row = session.get(Setting, day_setting_key(owner, 'CNY', d.isoformat()))
    if not row or not isinstance(row.value, dict):
        return True
    doc = row.value
    if doc.get('has_proxy_estimate'):
        return True
    for a in doc.get('assets') or []:
        if a.get('market') == 'FUND_CN' and a.get('status') in {'missing', 'provisional'}:
            return True
    return False


class FundProxyInput(BaseModel):
    proxy_symbol: str = Field(default='', max_length=24)
    ratio: Decimal = Field(default=Decimal('0.95'), gt=0, le=1)
    label: str = Field(default='', max_length=80)
    enabled: bool = True


@router.get('/api/fund-proxies')
def api_get_fund_proxies():
    owner = require_active_owner()
    with Session() as s:
        user_map = load_user_fund_proxies(s, owner)
    merged: dict[str, dict[str, Any]] = {}
    for code, cfg in DEFAULT_FUND_PROXIES.items():
        merged[code] = {**cfg, 'fund_code': code, 'source': 'default'}
    for code, cfg in user_map.items():
        merged[code] = {**cfg, 'fund_code': code, 'source': 'user'}
    return {'items': merged}


@router.put('/api/fund-proxies/{fund_code}')
def api_put_fund_proxy(fund_code: str, body: FundProxyInput):
    owner = require_active_owner()
    code = fund_code.strip()
    if not re.fullmatch(r'\d{6}', code):
        raise HTTPException(422, '基金代码必须为 6 位数字。')
    psym = body.proxy_symbol.strip().upper()
    if body.enabled and not psym:
        raise HTTPException(422, '启用收盘估值代理时必须填写目标 ETF 行情代码（例如 512890.SS）。')
    entry = {
        'proxy_symbol': psym,
        'ratio': decimal_text(body.ratio),
        'label': body.label.strip(),
        'enabled': bool(body.enabled),
        'updated_at': now().isoformat(),
    }
    with Session.begin() as s:
        user_map = load_user_fund_proxies(s, owner)
        user_map[code] = entry
        _upsert_setting(s, f'{FUND_PROXY_PREFIX}{owner}', {'items': user_map, 'updated_at': now().isoformat()})
        from . import v3_relational as _v3r
        _v3r.sync_fund_proxy_v3(s, owner, code, entry)
    return {'ok': True, 'fund_code': code, 'proxy': entry}


@router.delete('/api/fund-proxies/{fund_code}')
def api_delete_fund_proxy(fund_code: str):
    owner = require_active_owner()
    code = fund_code.strip()
    with Session.begin() as s:
        user_map = load_user_fund_proxies(s, owner)
        user_map.pop(code, None)
        _upsert_setting(s, f'{FUND_PROXY_PREFIX}{owner}', {'items': user_map, 'updated_at': now().isoformat()})
        from . import v3_relational as _v3r
        _v3r.sync_fund_proxy_v3(s, owner, code, None)
    return {'ok': True}


@router.post('/api/calendar/refresh')
def post_calendar_refresh(body: CalendarRefreshInput | None = None):
    owner = require_active_owner()
    req = body or CalendarRefreshInput()
    today = bj_today()

    if req.date:
        target = _parse_date(req.date)
        if target > today:
            raise HTTPException(422, '不能计算未来日期的收益日历。')
        target_dates = [target]
    else:
        target_dates = [today - timedelta(days=offset) for offset in range(req.days)]

    with Session.begin() as s:
        meta = refresh_calendar_range(
            s,
            owner=owner,
            target_dates=target_dates,
            currency=req.currency,
            force=req.force,
        )
    return {'ok': True, **meta}


# ---------------------------------------------------------------------------
# Public service wrappers (A3): allow sibling modules to consume canonical
# calendar/valuation/timeline services without reaching into `_private` names.
# Original `_`-prefixed implementations remain intact for backward compatibility.
# ---------------------------------------------------------------------------
ANOMALOUS_ETF_RETURN_THRESHOLD = _ANOMALOUS_ETF_RETURN_THRESHOLD
YAHOO_DAILY_CLOSE_TTL_SEC = _YAHOO_DAILY_CLOSE_TTL_SEC


def get_yahoo_daily_close_cache_entry(symbol: str):
    return _YAHOO_DAILY_CLOSE_CACHE.get(symbol.strip().upper())


def parse_date(raw: Any) -> date:
    return _parse_date(raw)


def parse_iso_bj(raw: Any) -> datetime | None:
    return _parse_iso_bj(raw)


def to_decimal(val: Any) -> Decimal | None:
    return _to_decimal(val)


def fmt_money(val: Any, places: int = 2) -> str | None:
    return _fmt_money(val, places)


def divide_fixed_shares(amount: Decimal, price: Decimal) -> Decimal:
    return _divide_fixed_shares(amount, price)


def load_portfolio(session):
    return _load_portfolio(session)


def manual_history(session):
    return _manual_history(session)


def ledger_quantity_timeline(*args, **kwargs):
    return _ledger_quantity_timeline(*args, **kwargs)


def snapshot_for_day(*args, **kwargs):
    return _snapshot_for_day(*args, **kwargs)


def nav_at_or_before(*args, **kwargs):
    return _nav_at_or_before(*args, **kwargs)


def price_at_or_before(*args, **kwargs):
    return _price_at_or_before(*args, **kwargs)


def slice_day_bars(*args, **kwargs):
    return _slice_day_bars(*args, **kwargs)


def resolve_yahoo_symbol(*args, **kwargs):
    return _resolve_yahoo_symbol(*args, **kwargs)


def resolve_fund_cn_code(*args, **kwargs):
    return _resolve_fund_cn_code(*args, **kwargs)


def resolve_okx_inst_id(*args, **kwargs):
    return _resolve_okx_inst_id(*args, **kwargs)


def cn_trading_days_between(*args, **kwargs):
    return _cn_trading_days_between(*args, **kwargs)


def collect_in_transit_currencies(*args, **kwargs):
    return _collect_in_transit_currencies(*args, **kwargs)


def collect_in_transit_needed_funds(*args, **kwargs):
    return _collect_in_transit_needed_funds(*args, **kwargs)


def collect_day_external_flows(*args, **kwargs):
    return _collect_day_external_flows(*args, **kwargs)


def collect_day_cash_delta(*args, **kwargs):
    return _collect_day_cash_delta(*args, **kwargs)


def collect_cash_delta_after(*args, **kwargs):
    return _collect_cash_delta_after(*args, **kwargs)


def compute_day_in_transit_state(*args, **kwargs):
    return _compute_day_in_transit_state(*args, **kwargs)


def augment_holding_view_with_day_liquidated_assets(*args, **kwargs):
    return _augment_holding_view_with_day_liquidated_assets(*args, **kwargs)


def manual_action_intraday_deltas(*args, **kwargs):
    return _manual_action_intraday_deltas(*args, **kwargs)


def manual_fund_cn_day_adjustments(*args, **kwargs):
    return _manual_fund_cn_day_adjustments(*args, **kwargs)


def evaluate_fund_cn_day_position(*args, **kwargs):
    return _evaluate_fund_cn_day_position(*args, **kwargs)


def compute_asset_intraday_pnl(*args, **kwargs):
    return _compute_asset_intraday_pnl(*args, **kwargs)
