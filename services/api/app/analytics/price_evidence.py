"""A2 historical daily price/NAV evidence adapters, persistence, session alignment & FX guard.

Guarantees:
- Uses `market_data.gateway` (`domain='market'`) strictly for all public upstream fetches.
- Uses unadjusted daily close (`indicators.quote[0].close`) for equities/ETFs so cash dividends
  booked in the ledger are NEVER double-counted; records split ratios & ex-date cash dividends
  separately for synchronous share/price split adjustment.
- Paginates Eastmoney F10 `lsjz` official NAV (with `pingzhongdata` fallback for deep ranges);
  official NAV supersedes estimated/proxy bars while keeping prior versions auditable.
- Adapts OKX `bar=1D` (UTC+8 / Beijing midnight-to-midnight) daily boundary candles with pagination.
- Uses `market_sessions.py` to distinguish closed days (carry forward verified prior close)
  from trading days with missing prices (NEVER fill with zero).
- Enforces strict no-look-ahead FX verification (rejects snapshots dated after target_day).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, InvalidOperation
import json
import re
from typing import Any
from urllib.parse import quote as urlquote
from zoneinfo import ZoneInfo

from sqlalchemy import select

from .. import db, fx as fx_mod, market_sessions
from ..market_data import gateway as gw
from ..outbound_http import OutboundHttpError

BJ_TZ = ZoneInfo('Asia/Shanghai')

_MARKET_TZ_MAP: dict[str, str] = {
    'US': 'America/New_York',
    'HK': 'Asia/Hong_Kong',
    'CN_SH': 'Asia/Shanghai',
    'CN_SZ': 'Asia/Shanghai',
    'FUND_CN': 'Asia/Shanghai',
    'CRYPTO': 'Asia/Shanghai',
    'MY': 'Asia/Kuala_Lumpur',
    'JP': 'Asia/Tokyo',
    'GB': 'Europe/London',
    'SG': 'Asia/Singapore',
}

_OFFICIAL_SOURCE_PRIORITY: dict[str, int] = {
    'eastmoney_lsjz': 50,
    'eastmoney_pingzhong': 45,
    'yahoo': 40,
    'okx': 40,
    'manual': 35,
    'synthetic': 30,
    'proxy_estimate': 10,
}


def _to_dec(raw: Any) -> Decimal | None:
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


def normalize_market_code(market: str | None, currency: str | None = None, asset_type: str | None = None) -> str:
    mkt = str(market or '').strip().upper()
    if mkt in {'US', 'HK', 'CN_SH', 'CN_SZ', 'FUND_CN', 'CRYPTO', 'MY', 'JP', 'GB', 'SG'}:
        return mkt
    at = str(asset_type or '').strip().lower()
    if at == 'crypto':
        return 'CRYPTO'
    if at == 'fund':
        return 'FUND_CN'
    cur = str(currency or '').strip().upper()
    if cur in {'USDT', 'USDC'}:
        return 'CRYPTO'
    if cur == 'HKD':
        return 'HK'
    if cur == 'CNY':
        return 'CN_SH'
    if cur == 'MYR':
        return 'MY'
    if cur == 'JPY':
        return 'JP'
    if cur == 'GBP':
        return 'GB'
    return 'US'


def market_timezone(market: str) -> ZoneInfo:
    return ZoneInfo(_MARKET_TZ_MAP.get(normalize_market_code(market), 'Asia/Shanghai'))


@dataclass(frozen=True)
class PriceBarRecord:
    market: str
    symbol: str
    trading_date: date
    business_date_bj: date
    price_basis: str
    source: str
    close_price: Decimal
    currency: str = ''
    split_numerator: Decimal | None = None
    split_denominator: Decimal | None = None
    cash_dividend: Decimal | None = None
    is_official: bool = True
    is_estimated: bool = False
    available_at: datetime | None = None
    version: int = 1
    payload: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class DayPriceResolution:
    status: str  # 'ok' | 'closed' | 'missing'
    price: Decimal | None
    trading_date: date | None
    carried_from_date: date | None
    price_basis: str | None
    source: str | None
    version: int | None
    is_official: bool
    is_estimated: bool
    available_at: datetime | None
    split_numerator: Decimal | None = None
    split_denominator: Decimal | None = None
    cash_dividend: Decimal | None = None
    is_half_day: bool = False
    calendar_degraded: bool = False


def inspect_market_day(market: str, target_day: date) -> tuple[bool, bool, datetime | None, bool]:
    """Return `(is_closed, is_half_day, close_utc, calendar_degraded)` via `market_sessions.py`."""
    mkt = normalize_market_code(market)
    if mkt == 'CRYPTO':
        close_bj = datetime.combine(target_day + timedelta(days=1), time(0, 0), tzinfo=BJ_TZ)
        return False, False, close_bj.astimezone(timezone.utc), False

    detail = market_sessions.is_trading_day_detailed(mkt, target_day)
    is_trading = bool(detail.get('is_trading_day'))
    degraded = bool(detail.get('degraded'))
    if not is_trading:
        return True, False, None, degraded

    bounds = market_sessions.get_session_bounds_utc(mkt, target_day)
    close_utc: datetime | None = None
    is_half_day = False
    if bounds is not None:
        close_utc = bounds.close_utc
        is_half_day = bool(bounds.is_half_day)
        degraded = degraded or bool(bounds.calendar_degraded)
    return False, is_half_day, close_utc, degraded


def fetch_yahoo_daily_bars(
    symbol: str,
    *,
    market: str = 'US',
    date_from: date,
    date_to: date,
    currency: str = 'USD',
    timeout: float = 8.0,
) -> list[PriceBarRecord]:
    """Fetch unadjusted daily closes + split/dividend events via Yahoo `period1/period2` range."""
    mkt = normalize_market_code(market, currency)
    sym = symbol.strip().upper()
    tz = market_timezone(mkt)
    # Pad window by 14 days before date_from to capture prior close across long holidays
    p1 = int(datetime.combine(date_from - timedelta(days=14), time(0, 0), tzinfo=timezone.utc).timestamp())
    p2 = int(datetime.combine(date_to + timedelta(days=2), time(23, 59, 59), tzinfo=timezone.utc).timestamp())
    enc = gw.encode_symbol(sym, safe='')
    qs = f'?interval=1d&period1={p1}&period2={p2}&events=div%2Csplit'

    payload: dict[str, Any] | None = None
    last_exc: Exception | None = None
    for host in ('query1.finance.yahoo.com', 'query2.finance.yahoo.com'):
        try:
            payload = gw.fetch_json(
                f'https://{host}/v8/finance/chart/{enc}{qs}',
                timeout=timeout,
                cache_ttl=0.0,
                max_retries=1,
            )
            break
        except Exception as exc:
            last_exc = exc
            if isinstance(exc, OutboundHttpError) and exc.kind == 'rate_limited':
                raise
    if payload is None:
        raise last_exc if last_exc is not None else RuntimeError(f'Yahoo 日线暂不可用：{sym}')

    results = (payload.get('chart') or {}).get('result') or []
    if not results or not isinstance(results[0], dict):
        return []
    res = results[0]

    # Parse splits & cash dividends indexed by exchange local trading_date
    splits_by_td: dict[date, tuple[Decimal, Decimal]] = {}
    divs_by_td: dict[date, Decimal] = {}
    events_obj = res.get('events') if isinstance(res.get('events'), dict) else {}
    for item in (events_obj.get('splits') or {}).values() if isinstance(events_obj.get('splits'), dict) else ():
        if not isinstance(item, dict):
            continue
        ts = item.get('date')
        num = _to_dec(item.get('numerator'))
        den = _to_dec(item.get('denominator'))
        if ts is None or num is None or den is None or num <= 0 or den <= 0:
            continue
        td = datetime.fromtimestamp(int(ts), timezone.utc).astimezone(tz).date()
        splits_by_td[td] = (num, den)

    for item in (events_obj.get('dividends') or {}).values() if isinstance(events_obj.get('dividends'), dict) else ():
        if not isinstance(item, dict):
            continue
        ts = item.get('date')
        amt = _to_dec(item.get('amount'))
        if ts is None or amt is None or amt <= 0:
            continue
        td = datetime.fromtimestamp(int(ts), timezone.utc).astimezone(tz).date()
        divs_by_td[td] = divs_by_td.get(td, Decimal(0)) + amt

    timestamps = res.get('timestamp') or []
    quote_list = ((res.get('indicators') or {}).get('quote') or [{}])
    # Strictly unadjusted close (NEVER adjclose, avoiding cash-dividend double-counting!)
    closes = (quote_list[0] or {}).get('close') or []

    bars_by_td: dict[date, PriceBarRecord] = {}
    for ts, raw_close in zip(timestamps, closes):
        px = _to_dec(raw_close)
        if px is None or px <= 0:
            continue
        dt_utc = datetime.fromtimestamp(int(ts), timezone.utc)
        td = dt_utc.astimezone(tz).date()
        bounds = market_sessions.get_session_bounds_utc(mkt, td)
        avail_utc = bounds.close_utc if bounds is not None else dt_utc
        # For US sessions closing early next morning BJ, trading_date is the primary attribution day
        # while business_date_bj aligns with the local trading date for daily_close calendar matching.
        biz_bj = td
        sp = splits_by_td.get(td)
        bars_by_td[td] = PriceBarRecord(
            market=mkt,
            symbol=sym,
            trading_date=td,
            business_date_bj=biz_bj,
            price_basis='unadjusted_close',
            source='yahoo',
            close_price=px,
            currency=currency.upper(),
            split_numerator=sp[0] if sp else None,
            split_denominator=sp[1] if sp else None,
            cash_dividend=divs_by_td.get(td),
            is_official=True,
            is_estimated=False,
            available_at=avail_utc,
            payload={
                'exchange_tz': _MARKET_TZ_MAP.get(mkt, 'Asia/Shanghai'),
                'bar_timestamp_utc': dt_utc.isoformat(),
            },
        )
    return [bars_by_td[d] for d in sorted(bars_by_td)]


def fetch_eastmoney_fund_nav_bars(
    code: str,
    *,
    date_from: date,
    date_to: date,
    max_pages: int = 20,
    timeout: float = 8.0,
) -> tuple[list[PriceBarRecord], list[str]]:
    """Fetch paginated official CN mutual fund NAVs (`lsjz`, fallback `pingzhongdata`).

    Returns `(bars, warnings)` so rate limits or missing pages preserve already-fetched pages.
    """
    digits = code.strip()
    target_start = date_from - timedelta(days=14)
    bars_by_td: dict[date, PriceBarRecord] = {}
    warnings: list[str] = []

    oldest_seen: date | None = None
    for page in range(1, max(1, int(max_pages)) + 1):
        try:
            payload = gw.fetch_eastmoney_lsjz(digits, page_index=page, page_size=20, timeout=timeout, cache_ttl=0.0)
        except OutboundHttpError as exc:
            if exc.kind == 'rate_limited':
                raise
            warnings.append(f'eastmoney_lsjz 第 {page} 页抓取失败（{exc.kind}），保留已获取净值。')
            break
        except Exception as exc:
            warnings.append(f'eastmoney_lsjz 第 {page} 页抓取异常（{type(exc).__name__}），保留已获取净值。')
            break

        items = ((payload.get('Data') or {}).get('LSJZList')) if isinstance(payload, dict) else None
        if not isinstance(items, list) or not items:
            break

        page_dates: list[date] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            raw_d = str(item.get('FSRQ') or '').strip()
            nav = _to_dec(item.get('DWJZ'))
            if not raw_d or nav is None or nav <= 0:
                continue
            try:
                td = date.fromisoformat(raw_d[:10])
            except ValueError:
                continue
            page_dates.append(td)
            if td > date_to:
                continue
            avail_utc = datetime.combine(td, time(22, 0), tzinfo=BJ_TZ).astimezone(timezone.utc)
            bars_by_td[td] = PriceBarRecord(
                market='FUND_CN',
                symbol=digits,
                trading_date=td,
                business_date_bj=td,
                price_basis='official_nav',
                source='eastmoney_lsjz',
                close_price=nav,
                currency='CNY',
                is_official=True,
                is_estimated=False,
                available_at=avail_utc,
                payload={'page': page},
            )
        if not page_dates:
            break
        oldest_page = min(page_dates)
        if oldest_seen is not None and oldest_page >= oldest_seen:
            break
        oldest_seen = oldest_page
        if oldest_seen <= target_start or len(items) < 20:
            break

    # Fallback to pingzhongdata when range reaches deeper than lsjz pages fetched
    if oldest_seen is None or oldest_seen > target_start:
        try:
            text = gw.fetch_eastmoney_pingzhong(digits, timeout=timeout, cache_ttl=0.0)
            if len(text.encode('utf-8')) <= 4 * 1024 * 1024:
                m = re.search(r'Data_netWorthTrend\s*=\s*(\[.*?\])\s*;', text, re.S)
                if m:
                    for item in json.loads(m.group(1)):
                        if not isinstance(item, dict):
                            continue
                        ts_ms = item.get('x')
                        nav = _to_dec(item.get('y'))
                        if ts_ms is None or nav is None or nav <= 0:
                            continue
                        td = datetime.fromtimestamp(int(ts_ms) / 1000.0, timezone.utc).astimezone(BJ_TZ).date()
                        if td < target_start or td > date_to or td in bars_by_td:
                            continue
                        avail_utc = datetime.combine(td, time(22, 0), tzinfo=BJ_TZ).astimezone(timezone.utc)
                        bars_by_td[td] = PriceBarRecord(
                            market='FUND_CN',
                            symbol=digits,
                            trading_date=td,
                            business_date_bj=td,
                            price_basis='official_nav',
                            source='eastmoney_pingzhong',
                            close_price=nav,
                            currency='CNY',
                            is_official=True,
                            is_estimated=False,
                            available_at=avail_utc,
                            payload={},
                        )
        except OutboundHttpError as exc:
            if exc.kind == 'rate_limited':
                raise
            warnings.append(f'eastmoney_pingzhong 回退失败（{exc.kind}）。')
        except Exception as exc:
            warnings.append(f'eastmoney_pingzhong 回退异常（{type(exc).__name__}）。')

    return [bars_by_td[d] for d in sorted(bars_by_td)], warnings


def fetch_okx_daily_bars(
    inst_id: str,
    *,
    date_from: date,
    date_to: date,
    currency: str = 'USDT',
    max_pages: int = 8,
    timeout: float = 6.0,
) -> tuple[list[PriceBarRecord], list[str]]:
    """Fetch OKX Beijing-boundary (`bar=1D`, UTC+8 midnight-to-midnight) daily closes with pagination."""
    sym = inst_id.strip().upper()
    if '-' not in sym:
        sym = f'{sym}-{currency.strip().upper()}'
    enc = urlquote(sym, safe='-')
    target_start = date_from - timedelta(days=3)
    # End cursor: day after date_to at 00:00 BJ
    cursor_ms = int(datetime.combine(date_to + timedelta(days=2), time(0, 0), tzinfo=BJ_TZ).timestamp() * 1000)

    bars_by_td: dict[date, PriceBarRecord] = {}
    warnings: list[str] = []
    for _page in range(max(1, int(max_pages))):
        url = f'https://www.okx.com/api/v5/market/history-candles?instId={enc}&bar=1D&after={cursor_ms}&limit=100'
        try:
            payload = gw.fetch_json(url, timeout=timeout, cache_ttl=0.0, max_retries=1)
        except OutboundHttpError as exc:
            if exc.kind == 'rate_limited':
                raise
            warnings.append(f'OKX 日线分页抓取失败（{exc.kind}），保留已获取日线。')
            break
        except Exception as exc:
            warnings.append(f'OKX 日线分页异常（{type(exc).__name__}），保留已获取日线。')
            break

        if str(payload.get('code')) != '0':
            warnings.append('OKX 日线接口返回非零状态码。')
            break
        rows = payload.get('data') or []
        if not isinstance(rows, list) or not rows:
            break

        min_ts_ms: int | None = None
        for row in rows:
            if not isinstance(row, list) or len(row) < 5:
                continue
            try:
                ts_ms = int(row[0])
            except (TypeError, ValueError):
                continue
            close_px = _to_dec(row[4])
            if close_px is None or close_px <= 0:
                continue
            # OKX history-candles `confirm` flag at index 8 ('1' = confirmed candle)
            confirmed = len(row) < 9 or str(row[8]) != '0'
            if not confirmed:
                continue
            if min_ts_ms is None or ts_ms < min_ts_ms:
                min_ts_ms = ts_ms
            d_bj = datetime.fromtimestamp(ts_ms / 1000.0, timezone.utc).astimezone(BJ_TZ).date()
            if d_bj < target_start or d_bj > date_to:
                continue
            avail_utc = datetime.combine(d_bj + timedelta(days=1), time(0, 0), tzinfo=BJ_TZ).astimezone(timezone.utc)
            bars_by_td[d_bj] = PriceBarRecord(
                market='CRYPTO',
                symbol=sym,
                trading_date=d_bj,
                business_date_bj=d_bj,
                price_basis='bj_close',
                source='okx',
                close_price=close_px,
                currency=currency.strip().upper(),
                is_official=True,
                is_estimated=False,
                available_at=avail_utc,
                payload={'bar': '1D', 'candle_open_ms': ts_ms},
            )
        if min_ts_ms is None or min_ts_ms >= cursor_ms:
            break
        cursor_ms = min_ts_ms
        oldest_d = datetime.fromtimestamp(min_ts_ms / 1000.0, timezone.utc).astimezone(BJ_TZ).date()
        if oldest_d <= target_start or len(rows) < 100:
            break

    return [bars_by_td[d] for d in sorted(bars_by_td)], warnings


def persist_price_bars(session, bars: list[PriceBarRecord]) -> dict[str, int]:
    """Persist public daily price bars idempotently with version bump on revision (preserves prior evidence).

    Records owner-scoped invalidation marks ONLY on actual revisions (never on first-time cache inserts).
    """
    inserted = 0
    skipped = 0
    revised = 0
    if not bars:
        return {'inserted': 0, 'skipped': 0, 'revised': 0}

    # Track earliest revised business_date_bj per (market, symbol, currency) -> (earliest_day, is_split_revision)
    revisions_by_key: dict[tuple[str, str, str], tuple[date, bool]] = {}

    for bar in bars:
        if bar.close_price <= 0:
            continue
        existing_rows = list(
            session.scalars(
                select(db.HistoricalPriceBar)
                .where(
                    db.HistoricalPriceBar.market == bar.market,
                    db.HistoricalPriceBar.symbol == bar.symbol,
                    db.HistoricalPriceBar.trading_date == bar.trading_date,
                    db.HistoricalPriceBar.price_basis == bar.price_basis,
                    db.HistoricalPriceBar.source == bar.source,
                )
                .order_by(db.HistoricalPriceBar.version.desc())
            )
        )
        is_revision = False
        is_split_change = False
        if existing_rows:
            latest = existing_rows[0]
            same_price = latest.close_price == bar.close_price
            same_split = (
                latest.split_numerator == bar.split_numerator
                and latest.split_denominator == bar.split_denominator
            )
            same_div = latest.cash_dividend == bar.cash_dividend
            same_flags = (
                bool(latest.is_official) == bool(bar.is_official)
                and bool(latest.is_estimated) == bool(bar.is_estimated)
            )
            if same_price and same_split and same_div and same_flags:
                skipped += 1
                continue
            next_version = int(latest.version) + 1
            revised += 1
            is_revision = True
            is_split_change = not same_split
        else:
            # Check if a prior bar from another source/basis already existed on this day (supersede vs first cache)
            prior_day_rows = list(
                session.scalars(
                    select(db.HistoricalPriceBar).where(
                        db.HistoricalPriceBar.market == bar.market,
                        db.HistoricalPriceBar.symbol == bar.symbol,
                        db.HistoricalPriceBar.business_date_bj == bar.business_date_bj,
                    )
                )
            )
            next_version = max(1, int(bar.version))
            inserted += 1
            if prior_day_rows:
                prior_best = max(prior_day_rows, key=_bar_priority)
                new_synth = db.HistoricalPriceBar(
                    market=bar.market,
                    symbol=bar.symbol,
                    trading_date=bar.trading_date,
                    business_date_bj=bar.business_date_bj,
                    price_basis=bar.price_basis,
                    source=bar.source,
                    version=next_version,
                    close_price=bar.close_price,
                    currency=bar.currency,
                    split_numerator=bar.split_numerator,
                    split_denominator=bar.split_denominator,
                    cash_dividend=bar.cash_dividend,
                    is_official=bool(bar.is_official),
                    is_estimated=bool(bar.is_estimated),
                )
                if _bar_priority(new_synth) > _bar_priority(prior_best):
                    same_price = prior_best.close_price == bar.close_price
                    same_split = (
                        prior_best.split_numerator == bar.split_numerator
                        and prior_best.split_denominator == bar.split_denominator
                    )
                    same_div = prior_best.cash_dividend == bar.cash_dividend
                    if not (same_price and same_split and same_div):
                        is_revision = True
                        is_split_change = not same_split

        session.add(
            db.HistoricalPriceBar(
                market=bar.market,
                symbol=bar.symbol,
                trading_date=bar.trading_date,
                business_date_bj=bar.business_date_bj,
                price_basis=bar.price_basis,
                source=bar.source,
                version=next_version,
                close_price=bar.close_price,
                currency=bar.currency,
                split_numerator=bar.split_numerator,
                split_denominator=bar.split_denominator,
                cash_dividend=bar.cash_dividend,
                is_official=bool(bar.is_official),
                is_estimated=bool(bar.is_estimated),
                available_at=bar.available_at,
                fetched_at=db.now(),
                payload=dict(bar.payload or {}),
            )
        )
        if is_revision:
            rev_key = (bar.market, bar.symbol, str(bar.currency or '').strip().upper())
            prev_rev = revisions_by_key.get(rev_key)
            if prev_rev is None:
                revisions_by_key[rev_key] = (bar.business_date_bj, is_split_change)
            else:
                revisions_by_key[rev_key] = (
                    min(prev_rev[0], bar.business_date_bj),
                    prev_rev[1] or is_split_change,
                )

    if revisions_by_key:
        from .backfill import invalidate_owners_for_price_revision

        for (mkt, sym, cur), (earliest_d, is_split) in revisions_by_key.items():
            invalidate_owners_for_price_revision(
                session,
                market=mkt,
                symbol=sym,
                currency=cur,
                earliest_date=earliest_d,
                reason='split_price_revision' if is_split else 'price_bar_revision',
            )

    return {'inserted': inserted, 'skipped': skipped, 'revised': revised}


def _bar_priority(bar: db.HistoricalPriceBar) -> tuple[int, int, int, int]:
    """Official NAV/close always supersedes proxy/estimate; higher version wins within same source."""
    return (
        1 if bar.is_official else 0,
        0 if bar.is_estimated else 1,
        _OFFICIAL_SOURCE_PRIORITY.get(str(bar.source or ''), 20),
        int(bar.version or 1),
    )


def load_best_price_bars_by_bj_day(
    session,
    market: str,
    symbol: str,
    date_from: date,
    date_to: date,
) -> dict[date, db.HistoricalPriceBar]:
    """Load highest-priority persisted bar per Beijing business day (padded 14d prior for carry-forward)."""
    mkt = normalize_market_code(market)
    sym = symbol.strip().upper()
    rows = list(
        session.scalars(
            select(db.HistoricalPriceBar).where(
                db.HistoricalPriceBar.market == mkt,
                db.HistoricalPriceBar.symbol == sym,
                db.HistoricalPriceBar.business_date_bj >= date_from - timedelta(days=14),
                db.HistoricalPriceBar.business_date_bj <= date_to,
            )
        )
    )
    best: dict[date, db.HistoricalPriceBar] = {}
    for row in rows:
        prev = best.get(row.business_date_bj)
        if prev is None or _bar_priority(row) > _bar_priority(prev):
            best[row.business_date_bj] = row
    return best


def resolve_price_for_day(
    bars_by_bj_day: dict[date, db.HistoricalPriceBar],
    market: str,
    target_day: date,
    *,
    max_carry_days: int = 14,
) -> DayPriceResolution:
    """Resolve daily close for `target_day`: carry forward on closed days, NEVER fabricate zero on missing trading days."""
    is_closed, is_half_day, _close_utc, degraded = inspect_market_day(market, target_day)
    exact = bars_by_bj_day.get(target_day)
    if exact is not None:
        return DayPriceResolution(
            status='closed' if is_closed else 'ok',
            price=exact.close_price,
            trading_date=exact.trading_date,
            carried_from_date=None,
            price_basis=exact.price_basis,
            source=exact.source,
            version=int(exact.version),
            is_official=bool(exact.is_official),
            is_estimated=bool(exact.is_estimated),
            available_at=exact.available_at,
            split_numerator=exact.split_numerator,
            split_denominator=exact.split_denominator,
            cash_dividend=exact.cash_dividend,
            is_half_day=is_half_day,
            calendar_degraded=degraded,
        )

    if is_closed:
        for back in range(1, max(1, int(max_carry_days)) + 1):
            prev_day = target_day - timedelta(days=back)
            prev_bar = bars_by_bj_day.get(prev_day)
            if prev_bar is not None:
                return DayPriceResolution(
                    status='closed',
                    price=prev_bar.close_price,
                    trading_date=prev_bar.trading_date,
                    carried_from_date=prev_day,
                    price_basis=prev_bar.price_basis,
                    source=prev_bar.source,
                    version=int(prev_bar.version),
                    is_official=bool(prev_bar.is_official),
                    is_estimated=bool(prev_bar.is_estimated),
                    available_at=prev_bar.available_at,
                    is_half_day=False,
                    calendar_degraded=degraded,
                )
            prev_closed, _prev_half, _prev_close, _prev_deg = inspect_market_day(market, prev_day)
            if not prev_closed:
                # Never carry forward across a missing trading day!
                break

    return DayPriceResolution(
        status='missing',
        price=None,
        trading_date=None,
        carried_from_date=None,
        price_basis=None,
        source=None,
        version=None,
        is_official=False,
        is_estimated=False,
        available_at=None,
        is_half_day=is_half_day,
        calendar_degraded=degraded,
    )


def get_verified_historical_fx(
    session,
    target_day: date,
    *,
    allow_fetch: bool = False,
) -> tuple[dict[str, Any] | None, str | None]:
    """Read historical FX strictly on or before `target_day`, blocking future, expired, or invalid snapshots."""
    today_bj = fx_mod.now().astimezone(BJ_TZ).date()
    if target_day > today_bj:
        return None, 'future_fx_date_rejected'

    snap, fx_err = fx_mod.get_historical_fx_rates_with_reason(session, target_day, allow_fetch=allow_fetch)
    if not isinstance(snap, dict) or not isinstance(snap.get('rates'), dict) or not snap['rates']:
        return None, fx_err or 'missing_fx_beyond_window'

    day_str = target_day.isoformat()
    raw_as_of = snap.get('fx_as_of_date') if snap.get('fx_as_of_date') is not None else snap.get('date')
    parsed_as_of = fx_mod._parse_strict_iso_date(raw_as_of)
    if parsed_as_of is None:
        return None, 'invalid_fx_date_rejected'
    if parsed_as_of > target_day or parsed_as_of > today_bj:
        return None, 'future_fx_snapshot_rejected'
    if (target_day - parsed_as_of).days > fx_mod.FX_HIST_MAX_WINDOW_DAYS:
        return None, 'expired_fx_snapshot_rejected'
    fx_as_of_date = parsed_as_of.isoformat()

    as_of_raw = snap.get('as_of')
    if isinstance(as_of_raw, str) and as_of_raw.strip():
        try:
            as_of_dt = datetime.fromisoformat(as_of_raw.replace('Z', '+00:00'))
            if as_of_dt.tzinfo is None:
                as_of_dt = as_of_dt.replace(tzinfo=timezone.utc)
            # Valuation boundary: end of target_day Beijing time
            day_end_utc = datetime.combine(target_day + timedelta(days=1), time(0, 0), tzinfo=BJ_TZ).astimezone(timezone.utc)
            if as_of_dt > day_end_utc:
                return None, 'post_valuation_fx_snapshot_rejected'
        except ValueError:
            return None, 'invalid_fx_date_rejected'

    return {
        'date': day_str,
        'fx_as_of_date': fx_as_of_date,
        'base': snap.get('base', 'USD'),
        'rates': dict(snap['rates']),
        'source': snap.get('source'),
        'as_of': snap.get('as_of'),
        'is_estimated': bool(snap.get('is_estimated')) or (fx_as_of_date != day_str),
        'estimated_currencies': list(snap.get('estimated_currencies') or []),
    }, None
