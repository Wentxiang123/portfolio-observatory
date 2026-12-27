"""Live/delayed and historical daily FX rate service with DB-backed caching and multi-provider fallback."""
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, InvalidOperation, localcontext
import re
import threading
from urllib.parse import quote as urlquote
from zoneinfo import ZoneInfo

import httpx
from fastapi import APIRouter
from sqlalchemy.dialects.postgresql import insert

from .db import Session, Setting, now, request_owner
from .local_mode import throttle
from .outbound_http import (
    FX_ALLOWED_HOSTS,
    OutboundValidationError,
    fetch_domain_json,
    get_domain_client,
)

router = APIRouter()

FX_CACHE_KEY = 'fx_rates_cache'
FX_HIST_PREFIX = 'fx_hist:'
FX_CACHE_TTL = timedelta(minutes=30)
FX_HIST_MAX_WINDOW_DAYS = 7
BJ_TZ = ZoneInfo('Asia/Shanghai')
_STRICT_ISO_DATE_RE = re.compile(r'^\d{4}-\d{2}-\d{2}$')
COMMON_FX_CURRENCIES = ('CNY', 'USD', 'MYR', 'USDT', 'HKD', 'EUR', 'JPY', 'GBP', 'USDC')
FRANKFURTER_LATEST_URL = 'https://api.frankfurter.dev/v1/latest?from=USD'
FRANKFURTER_HISTORICAL_URL_TEMPLATE = 'https://api.frankfurter.dev/v1/{day_str}?from=USD'

_fetch_lock = threading.Lock()


def _get_fx_http_client() -> httpx.Client:
    """Return the domain-isolated FX `httpx.Client` (no redirects, no env proxies)."""
    return get_domain_client('fx')


def _http_get_json(url: str, timeout: int = 5, *, max_retries: int | None = None) -> dict:
    """Fetch JSON strictly via the FX domain outbound client (FX services only)."""
    return fetch_domain_json(
        'fx',
        url,
        timeout=float(timeout),
        max_retries=max_retries,
    )


def _positive_decimal_str(val: object) -> str | None:
    try:
        d = Decimal(str(val))
    except (InvalidOperation, TypeError, ValueError):
        return None
    if not d.is_finite() or d <= 0:
        return None
    normalized = format(d.normalize(), 'f')
    return normalized if normalized != '-0' else '0'


def _fetch_fiat_from_er_api() -> tuple[dict[str, str], str, str]:
    data = _http_get_json('https://open.er-api.com/v6/latest/USD')
    if data.get('result') != 'success' or not isinstance(data.get('rates'), dict):
        raise OutboundValidationError(
            domain='fx',
            kind='format_changed',
            safe_message='ExchangeRate-API returned invalid payload',
            retryable=False,
        )
    rates: dict[str, str] = {'USD': '1'}
    for code, raw_rate in data['rates'].items():
        if not isinstance(code, str) or len(code) > 10:
            continue
        parsed = _positive_decimal_str(raw_rate)
        if parsed:
            rates[code.upper()] = parsed
    if 'CNY' not in rates:
        raise OutboundValidationError(
            domain='fx',
            kind='format_changed',
            safe_message='ExchangeRate-API missing CNY rate',
            retryable=False,
        )
    ts = data.get('time_last_update_unix')
    as_of = (
        datetime.fromtimestamp(int(ts), timezone.utc).isoformat()
        if isinstance(ts, (int, float)) and ts > 0
        else now().isoformat()
    )
    return rates, as_of, 'ExchangeRate-API'


def _fetch_fiat_from_frankfurter() -> tuple[dict[str, str], str, str]:
    data = _http_get_json(FRANKFURTER_LATEST_URL)
    if not isinstance(data.get('rates'), dict):
        raise OutboundValidationError(
            domain='fx',
            kind='format_changed',
            safe_message='Frankfurter returned invalid payload',
            retryable=False,
        )
    rates: dict[str, str] = {'USD': '1'}
    for code, raw_rate in data['rates'].items():
        if not isinstance(code, str) or len(code) > 10:
            continue
        parsed = _positive_decimal_str(raw_rate)
        if parsed:
            rates[code.upper()] = parsed
    if 'CNY' not in rates:
        raise OutboundValidationError(
            domain='fx',
            kind='format_changed',
            safe_message='Frankfurter missing CNY rate',
            retryable=False,
        )
    date_str = data.get('date')
    if isinstance(date_str, str) and len(date_str) == 10:
        as_of = datetime.fromisoformat(f'{date_str}T00:00:00+00:00').isoformat()
    else:
        as_of = now().isoformat()
    return rates, as_of, 'Frankfurter (ECB)'


def _fetch_okx_stablecoin_usd_rate(inst_id: str) -> str | None:
    """Return how many stablecoins equal 1 USD (i.e. 1 / (USD per stablecoin))."""
    try:
        from .market_data.gateway import fetch_json
        enc = urlquote(inst_id.strip().upper(), safe='-')
        data = fetch_json(f'https://www.okx.com/api/v5/market/ticker?instId={enc}', timeout=6.0, cache_ttl=2.0)
        if data.get('code') != '0' or not data.get('data'):
            return None
        last_str = _positive_decimal_str(data['data'][0].get('last'))
        if not last_str:
            return None
        with localcontext() as ctx:
            ctx.prec = 28
            inv = (Decimal(1) / Decimal(last_str)).quantize(Decimal('0.000001'))
            return _positive_decimal_str(inv)
    except Exception:
        return None


def fetch_live_fx_snapshot() -> dict:
    """Fetch USD-based FX rates from public providers; raises if all fiat providers fail."""
    fiat_rates: dict[str, str] | None = None
    as_of = ''
    source = ''
    last_exc: Exception | None = None

    for fetcher in (_fetch_fiat_from_er_api, _fetch_fiat_from_frankfurter):
        try:
            fiat_rates, as_of, source = fetcher()
            break
        except Exception as exc:
            last_exc = exc

    if fiat_rates is None:
        raise RuntimeError(f'All FX providers failed: {type(last_exc).__name__ if last_exc else "Unknown"}')

    okx_used = False
    for code, inst_id in (('USDT', 'USDT-USD'), ('USDC', 'USDC-USD')):
        live_rate = _fetch_okx_stablecoin_usd_rate(inst_id)
        if live_rate:
            fiat_rates[code] = live_rate
            okx_used = True
        else:
            # Stablecoin fallback pegged 1:1 to USD when OKX ticker is unreachable
            fiat_rates.setdefault(code, '1')

    if okx_used:
        source = f'{source} + OKX'

    fetched_at = now().isoformat()
    return {
        'base': 'USD',
        'rates': fiat_rates,
        'source': source,
        'as_of': as_of,
        'fetched_at': fetched_at,
        'stale': False,
        'error': None,
    }


def _read_cached_fx(s) -> dict | None:
    row = s.get(Setting, FX_CACHE_KEY)
    if not row or not isinstance(row.value, dict):
        return None
    if not isinstance(row.value.get('rates'), dict):
        return None
    return dict(row.value)


def _save_cached_fx(snapshot: dict) -> None:
    if not isinstance(snapshot, dict) or not isinstance(snapshot.get('rates'), dict) or not snapshot['rates']:
        raise ValueError('Refusing to persist empty FX snapshot')
    today_bj = now().astimezone(BJ_TZ).date().isoformat()
    hist_snapshot = {
        'date': today_bj,
        'base': snapshot.get('base', 'USD'),
        'rates': dict(snapshot.get('rates') or {}),
        'source': snapshot.get('source'),
        'as_of': snapshot.get('as_of'),
        'fetched_at': snapshot.get('fetched_at'),
        'is_estimated': bool(snapshot.get('estimated_currencies')),
        'estimated_currencies': list(snapshot.get('estimated_currencies') or []),
    }
    with Session.begin() as s:
        stmt = insert(Setting).values(key=FX_CACHE_KEY, value=snapshot)
        stmt = stmt.on_conflict_do_update(
            index_elements=['key'],
            set_={'value': snapshot},
        )
        s.execute(stmt)
        from . import v3_relational as _v3r
        _v3r.sync_fx_snapshot_v3(s, snapshot)
        if hist_snapshot['rates']:
            hstmt = insert(Setting).values(key=f'{FX_HIST_PREFIX}{today_bj}', value=hist_snapshot)
            hstmt = hstmt.on_conflict_do_update(
                index_elements=['key'],
                set_={'value': hist_snapshot},
            )
            s.execute(hstmt)
            _v3r.sync_fx_snapshot_v3(s, hist_snapshot)


def _fetch_okx_historical_stablecoin_rate(inst_id: str, target_day: date) -> str | None:
    """Return historical daily close rate (stablecoins per 1 USD) on or before target_day."""
    try:
        from .market_data.gateway import fetch_json
        day_end = datetime(target_day.year, target_day.month, target_day.day, 0, 0, 0, tzinfo=BJ_TZ) + timedelta(days=1)
        after_ms = int(day_end.timestamp() * 1000)
        enc = urlquote(inst_id.strip().upper(), safe='-')
        url = f'https://www.okx.com/api/v5/market/history-candles?instId={enc}&bar=1Dutc&after={after_ms}&limit=3'
        data = fetch_json(url, timeout=6.0, cache_ttl=2.0)
        if str(data.get('code')) != '0' or not data.get('data'):
            return None
        close_str = _positive_decimal_str(data['data'][0][4])
        if not close_str:
            return None
        with localcontext() as ctx:
            ctx.prec = 28
            inv = (Decimal(1) / Decimal(close_str)).quantize(Decimal('0.000001'))
            return _positive_decimal_str(inv)
    except Exception:
        return None


def _parse_strict_iso_date(raw: object) -> date | None:
    if not isinstance(raw, str) or not _STRICT_ISO_DATE_RE.fullmatch(raw):
        return None
    try:
        return date.fromisoformat(raw)
    except ValueError:
        return None


def _has_valid_fx_rates(rates: object) -> bool:
    if not isinstance(rates, dict) or not rates:
        return False
    return any(_positive_decimal_str(v) is not None for v in rates.values())


def _inspect_historical_fx_snapshot(
    snapshot: object,
    target_day: date,
    today_bj: date,
    *,
    max_as_of_day: date | None = None,
) -> tuple[dict | None, date | None, str | None]:
    """Validate a historical FX snapshot against strict ISO date, no-future, and 7-day window rules.

    Returns `(validated_snapshot, parsed_as_of_date, rejection_reason_code)`.
    """
    if not isinstance(snapshot, dict) or not _has_valid_fx_rates(snapshot.get('rates')):
        return None, None, 'invalid_fx_snapshot_rejected'
    if 'fx_as_of_date' in snapshot and snapshot.get('fx_as_of_date') is not None:
        parsed_as_of = _parse_strict_iso_date(snapshot.get('fx_as_of_date'))
    else:
        parsed_as_of = _parse_strict_iso_date(snapshot.get('date'))
    if parsed_as_of is None:
        return None, None, 'invalid_fx_date_rejected'
    upper_day = min(target_day, today_bj) if max_as_of_day is None else min(target_day, today_bj, max_as_of_day)
    if parsed_as_of > upper_day:
        return None, None, 'future_fx_snapshot_rejected'
    if (target_day - parsed_as_of).days > FX_HIST_MAX_WINDOW_DAYS:
        return None, None, 'expired_fx_snapshot_rejected'

    as_of_raw = snapshot.get('as_of')
    if as_of_raw is not None and as_of_raw != '':
        if not isinstance(as_of_raw, str):
            return None, None, 'invalid_fx_date_rejected'
        try:
            as_of_dt = datetime.fromisoformat(as_of_raw.replace('Z', '+00:00'))
        except ValueError:
            return None, None, 'invalid_fx_date_rejected'
        if as_of_dt.tzinfo is None:
            as_of_dt = as_of_dt.replace(tzinfo=timezone.utc)
        day_end_utc = datetime.combine(upper_day + timedelta(days=1), time(0, 0), tzinfo=BJ_TZ).astimezone(timezone.utc)
        if as_of_dt > day_end_utc:
            return None, None, 'post_valuation_fx_snapshot_rejected'
    return dict(snapshot), parsed_as_of, None


def _validate_historical_fx_snapshot(
    snapshot: object,
    target_day: date,
    today_bj: date,
    *,
    max_as_of_day: date | None = None,
) -> tuple[dict, date] | None:
    snap, parsed_as_of, err = _inspect_historical_fx_snapshot(
        snapshot, target_day, today_bj, max_as_of_day=max_as_of_day
    )
    if err is not None or snap is None or parsed_as_of is None:
        return None
    return snap, parsed_as_of


def fetch_historical_fx_day(target_day: date) -> dict:
    """Fetch historical USD-based FX rates on or before target_day (never uses future dates)."""
    if isinstance(target_day, datetime) or not isinstance(target_day, date):
        raise OutboundValidationError(
            domain='fx',
            kind='format_changed',
            safe_message='Invalid target_day for historical FX fetch',
            retryable=False,
        )
    today_bj = now().astimezone(BJ_TZ).date()
    day_str = target_day.isoformat()
    if target_day > today_bj:
        raise OutboundValidationError(
            domain='fx',
            kind='format_changed',
            safe_message=f'Refusing to fetch future historical FX date {day_str}',
            retryable=False,
        )
    data = _http_get_json(FRANKFURTER_HISTORICAL_URL_TEMPLATE.format(day_str=day_str), timeout=8)
    if not isinstance(data.get('rates'), dict):
        raise OutboundValidationError(
            domain='fx',
            kind='format_changed',
            safe_message=f'Frankfurter historical payload invalid for {day_str}',
            retryable=False,
        )
    rates: dict[str, str] = {'USD': '1'}
    for code, raw_rate in data['rates'].items():
        if not isinstance(code, str) or len(code) > 10:
            continue
        parsed = _positive_decimal_str(raw_rate)
        if parsed:
            rates[code.upper()] = parsed
    if 'CNY' not in rates:
        raise OutboundValidationError(
            domain='fx',
            kind='format_changed',
            safe_message=f'Frankfurter historical rates missing CNY for {day_str}',
            retryable=False,
        )

    parsed_ecb = _parse_strict_iso_date(data.get('date'))
    if parsed_ecb is None:
        raise OutboundValidationError(
            domain='fx',
            kind='format_changed',
            safe_message=f'Frankfurter historical payload missing or invalid ISO date for {day_str}',
            retryable=False,
        )
    if parsed_ecb > target_day or parsed_ecb > today_bj:
        raise OutboundValidationError(
            domain='fx',
            kind='format_changed',
            safe_message=f'Frankfurter returned future FX date for {day_str}',
            retryable=False,
        )
    if (target_day - parsed_ecb).days > FX_HIST_MAX_WINDOW_DAYS:
        raise OutboundValidationError(
            domain='fx',
            kind='format_changed',
            safe_message=f'Frankfurter returned expired FX date beyond {FX_HIST_MAX_WINDOW_DAYS}-day window for {day_str}',
            retryable=False,
        )
    ecb_date = parsed_ecb.isoformat()
    as_of = datetime.fromisoformat(f'{ecb_date}T00:00:00+00:00').isoformat()

    estimated_currencies: list[str] = []
    okx_used = False
    for code, inst_id in (('USDT', 'USDT-USD'), ('USDC', 'USDC-USD')):
        hist_rate = _fetch_okx_historical_stablecoin_rate(inst_id, target_day)
        if hist_rate:
            rates[code] = hist_rate
            okx_used = True
        else:
            rates[code] = '1'
            estimated_currencies.append(code)

    source = 'Frankfurter (ECB)' + (' + OKX' if okx_used else '')
    return {
        'date': day_str,
        'fx_as_of_date': ecb_date,
        'base': 'USD',
        'rates': rates,
        'source': source,
        'as_of': as_of,
        'fetched_at': now().isoformat(),
        'is_estimated': bool(estimated_currencies) or (ecb_date != day_str),
        'estimated_currencies': estimated_currencies,
    }


def _diff_fx_rates(old_rates: dict | None, new_rates: dict | None) -> set[str]:
    """Return currency codes whose historical FX rate actually changed (empty on first cache)."""
    if not isinstance(old_rates, dict) or not old_rates or not isinstance(new_rates, dict) or not new_rates:
        return set()
    changed: set[str] = set()
    for code in set(old_rates.keys()) | set(new_rates.keys()):
        c_up = str(code or '').strip().upper()
        if not c_up or c_up == 'USD':
            continue
        old_s = _positive_decimal_str(old_rates.get(code))
        new_s = _positive_decimal_str(new_rates.get(code))
        if old_s != new_s:
            changed.add(c_up)
    return changed


def save_historical_fx_day(session, target_day: date, snapshot: dict) -> None:
    if isinstance(target_day, datetime) or not isinstance(target_day, date):
        raise ValueError('Invalid target_day for historical FX persistence')
    today_bj = now().astimezone(BJ_TZ).date()
    if target_day > today_bj:
        raise ValueError(f'Refusing to persist future historical FX date {target_day.isoformat()}')
    if _validate_historical_fx_snapshot(snapshot, target_day, today_bj, max_as_of_day=target_day) is None:
        raise ValueError('Refusing to persist invalid historical FX snapshot')
    key = f'{FX_HIST_PREFIX}{target_day.isoformat()}'
    existing = session.get(Setting, key)
    old_rates = existing.value.get('rates') if (existing and isinstance(existing.value, dict)) else None
    changed_currencies = _diff_fx_rates(old_rates, snapshot.get('rates'))

    stmt = insert(Setting).values(key=key, value=snapshot)
    stmt = stmt.on_conflict_do_update(index_elements=['key'], set_={'value': snapshot})
    session.execute(stmt)
    from . import v3_relational as _v3r
    _v3r.sync_fx_snapshot_v3(session, snapshot)

    if changed_currencies:
        from .analytics.backfill import invalidate_owners_for_fx_revision

        invalidate_owners_for_fx_revision(
            session,
            target_day=target_day,
            changed_currencies=changed_currencies,
            reason='historical_fx_revision',
        )


def get_historical_fx_rates_with_reason(
    session,
    target_day: date,
    *,
    allow_fetch: bool = False,
) -> tuple[dict | None, str | None]:
    """Return `(snapshot, rejection_reason_code)` strictly on or before `target_day` (never returns future/bad FX)."""
    if isinstance(target_day, datetime):
        target_day = target_day.date()
    if not isinstance(target_day, date):
        return None, 'invalid_fx_date_rejected'
    today_bj = now().astimezone(BJ_TZ).date()
    if target_day > today_bj:
        return None, 'future_fx_date_rejected'
    day_str = target_day.isoformat()

    direct_err: str | None = None
    row = session.get(Setting, f'{FX_HIST_PREFIX}{day_str}')
    if row is not None:
        validated_snap, _parsed_as_of, direct_err = _inspect_historical_fx_snapshot(
            row.value, target_day, today_bj, max_as_of_day=target_day
        )
        if direct_err is None and validated_snap is not None:
            return validated_snap, None
        # Direct cached row is poisoned/future/expired/invalid: NEVER return it; if read-only, surface exact reason!
        if not allow_fetch and direct_err in {
            'future_fx_snapshot_rejected',
            'post_valuation_fx_snapshot_rejected',
            'invalid_fx_date_rejected',
            'expired_fx_snapshot_rejected',
        }:
            return None, direct_err

    if target_day == today_bj:
        live = get_fx_rates(session, force_refresh=False) if allow_fetch else _read_cached_fx(session)
        if live and _has_valid_fx_rates(live.get('rates')):
            live_snap = {
                'date': day_str,
                'fx_as_of_date': day_str,
                'base': live.get('base', 'USD'),
                'rates': dict(live['rates']),
                'source': live.get('source'),
                'as_of': live.get('as_of'),
                'fetched_at': live.get('fetched_at'),
                'is_estimated': bool(live.get('stale')),
                'estimated_currencies': [],
            }
            valid_live, _parsed_live, live_err = _inspect_historical_fx_snapshot(
                live_snap, target_day, today_bj, max_as_of_day=today_bj
            )
            if live_err is None and valid_live is not None:
                return valid_live, None
            if direct_err is None and live_err is not None:
                direct_err = live_err

    if target_day < today_bj and allow_fetch:
        try:
            snap = fetch_historical_fx_day(target_day)
            save_historical_fx_day(session, target_day, snap)
            return snap, None
        except Exception:
            pass

    # Fallback: last stored valid historical FX strictly BEFORE target_day within 7-day window (never future/expired!)
    first_fallback_err: str | None = None
    for back in range(1, FX_HIST_MAX_WINDOW_DAYS + 1):
        prev_day = target_day - timedelta(days=back)
        prev_row = session.get(Setting, f'{FX_HIST_PREFIX}{prev_day.isoformat()}')
        if prev_row is None:
            continue
        prev_snap, parsed_prev_as_of, prev_err = _inspect_historical_fx_snapshot(
            prev_row.value,
            target_day,
            today_bj,
            max_as_of_day=prev_day,
        )
        if prev_err is None and prev_snap is not None and parsed_prev_as_of is not None:
            return {
                **prev_snap,
                'date': day_str,
                'fx_as_of_date': parsed_prev_as_of.isoformat(),
                'is_estimated': True,
            }, None
        if first_fallback_err is None and prev_err is not None:
            first_fallback_err = prev_err
    return None, direct_err or first_fallback_err or 'missing_fx_beyond_window'


def get_historical_fx_rates(session, target_day: date, *, allow_fetch: bool = False) -> dict | None:
    """Return FX snapshot for target_day (strictly on or before target_day; never uses future/expired/invalid FX)."""
    snap, _err = get_historical_fx_rates_with_reason(session, target_day, allow_fetch=allow_fetch)
    return snap


def cross_rate(from_cur: str, to_cur: str, rates: dict[str, str]) -> Decimal | None:
    """Return R(from_cur -> to_cur): how many units of to_cur equal 1 unit of from_cur."""
    return convert_amount(Decimal('1'), from_cur, to_cur, rates)


def _is_cache_fresh(cached: dict, stamp: datetime) -> bool:
    fetched_raw = cached.get('fetched_at')
    if not isinstance(fetched_raw, str):
        return False
    try:
        fetched_dt = datetime.fromisoformat(fetched_raw)
    except ValueError:
        return False
    return (stamp - fetched_dt) < FX_CACHE_TTL


def _format_response(snapshot: dict) -> dict:
    rates = snapshot.get('rates') or {}
    supported = [c for c in COMMON_FX_CURRENCIES if c in rates]
    return {
        'base': snapshot.get('base', 'USD'),
        'rates': rates,
        'source': snapshot.get('source'),
        'as_of': snapshot.get('as_of'),
        'fetched_at': snapshot.get('fetched_at'),
        'stale': bool(snapshot.get('stale', False)),
        'error': snapshot.get('error'),
        'ttl_minutes': int(FX_CACHE_TTL.total_seconds() // 60),
        'supported_currencies': supported,
    }


def get_fx_rates(session=None, *, force_refresh: bool = False, allow_network: bool = True) -> dict:
    """Return cached FX rates or refresh when missing/expired/forced.

    When `allow_network=False`, strictly reads local DB cache without opening new sessions,
    calling upstream APIs, or writing cache rows (safe inside `READ ONLY` transactions).
    """
    stamp = now()
    cached: dict | None = None
    if session is not None:
        cached = _read_cached_fx(session)
    else:
        with Session() as s:
            cached = _read_cached_fx(s)

    if not force_refresh and cached and _is_cache_fresh(cached, stamp):
        return _format_response({**cached, 'stale': False})

    if not allow_network:
        if cached and cached.get('rates'):
            out = _format_response({
                **cached,
                'stale': not _is_cache_fresh(cached, stamp),
            })
            out['read_only'] = True
            return out
        out = _format_response({
            'base': 'USD',
            'rates': {},
            'source': None,
            'as_of': None,
            'fetched_at': None,
            'stale': True,
            'error': '本地暂无缓存汇率（只读模式未触发联网）。',
        })
        out['read_only'] = True
        out['missing'] = True
        return out

    with _fetch_lock:
        # Re-check DB cache inside lock in case another request just refreshed it
        with Session() as s:
            cached = _read_cached_fx(s)
        if not force_refresh and cached and _is_cache_fresh(cached, now()):
            return _format_response({**cached, 'stale': False})

        try:
            fresh = fetch_live_fx_snapshot()
            _save_cached_fx(fresh)
            return _format_response(fresh)
        except Exception:
            if cached and cached.get('rates'):
                return _format_response({
                    **cached,
                    'stale': True,
                    'error': '实时汇率拉取失败，当前沿用上次缓存汇率。',
                })
            return _format_response({
                'base': 'USD',
                'rates': {},
                'source': None,
                'as_of': None,
                'fetched_at': None,
                'stale': True,
                'error': '暂无法获取汇率数据，请检查网络后点击刷新汇率。',
            })


def get_fx_rates_readonly(session) -> dict:
    """Pure read-only FX snapshot lookup (zero network, zero DB writes)."""
    return get_fx_rates(session, force_refresh=False, allow_network=False)


def convert_amount(amount: Decimal, from_cur: str, to_cur: str, rates: dict[str, str]) -> Decimal | None:
    """Convert amount from from_cur to to_cur using USD-based rates dict."""
    src = from_cur.strip().upper()
    dst = to_cur.strip().upper()
    if src == dst:
        return amount
    r_src = rates.get(src)
    r_dst = rates.get(dst)
    if not r_src or not r_dst:
        return None
    with localcontext() as ctx:
        ctx.prec = 48
        d_src = Decimal(r_src)
        d_dst = Decimal(r_dst)
        if d_src <= 0 or d_dst <= 0:
            return None
        return amount * d_dst / d_src


@router.get('/api/fx/rates')
def fx_rates():
    with Session() as s:
        return get_fx_rates(s, force_refresh=False)


@router.post('/api/fx/refresh')
def refresh_fx_rates():
    throttle('fx-refresh:' + (request_owner.get() or 'legacy'), 1, 10)
    return get_fx_rates(force_refresh=True)
