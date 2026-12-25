"""Live/delayed and historical daily FX rate service with DB-backed caching and multi-provider fallback."""
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, localcontext
import json
import threading
from zoneinfo import ZoneInfo

import httpx
from fastapi import APIRouter
from sqlalchemy.dialects.postgresql import insert

from .db import Session, Setting, now, request_owner
from .local_mode import throttle

router = APIRouter()

FX_CACHE_KEY = 'fx_rates_cache'
FX_HIST_PREFIX = 'fx_hist:'
FX_CACHE_TTL = timedelta(minutes=30)
BJ_TZ = ZoneInfo('Asia/Shanghai')
COMMON_FX_CURRENCIES = ('CNY', 'USD', 'MYR', 'USDT', 'HKD', 'EUR', 'JPY', 'GBP', 'USDC')

_fetch_lock = threading.Lock()
_fx_http_lock = threading.Lock()
_fx_http_client: httpx.Client | None = None


def _get_fx_http_client() -> httpx.Client:
    global _fx_http_client
    with _fx_http_lock:
        if _fx_http_client is None or _fx_http_client.is_closed:
            _fx_http_client = httpx.Client(
                timeout=httpx.Timeout(4.5, connect=3.0),
                limits=httpx.Limits(max_connections=12, max_keepalive_connections=6),
                follow_redirects=True,
                headers={
                    'User-Agent': 'Mozilla/5.0 PortfolioObservatory/0.4',
                    'Accept': 'application/json',
                },
            )
        return _fx_http_client


def _http_get_json(url: str, timeout: int = 5) -> dict:
    from .market_data.gateway import ALLOWED_HOSTS, fetch_json
    from urllib.parse import urlparse
    host = (urlparse(url).hostname or '').lower()
    if host in ALLOWED_HOSTS:
        return fetch_json(url, timeout=float(timeout), cache_ttl=2.0)
    resp = _get_fx_http_client().get(
        url,
        timeout=httpx.Timeout(float(timeout), connect=min(3.0, float(timeout))),
    )
    resp.raise_for_status()
    raw = resp.content
    if len(raw) > 2 * 1024 * 1024:
        raise ValueError('FX response too large')
    return json.loads(raw.decode('utf-8-sig'))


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
        raise ValueError('ExchangeRate-API returned invalid payload')
    rates: dict[str, str] = {'USD': '1'}
    for code, raw_rate in data['rates'].items():
        if not isinstance(code, str) or len(code) > 10:
            continue
        parsed = _positive_decimal_str(raw_rate)
        if parsed:
            rates[code.upper()] = parsed
    if 'CNY' not in rates:
        raise ValueError('ExchangeRate-API missing CNY rate')
    ts = data.get('time_last_update_unix')
    as_of = (
        datetime.fromtimestamp(int(ts), timezone.utc).isoformat()
        if isinstance(ts, (int, float)) and ts > 0
        else now().isoformat()
    )
    return rates, as_of, 'ExchangeRate-API'


def _fetch_fiat_from_frankfurter() -> tuple[dict[str, str], str, str]:
    data = _http_get_json('https://api.frankfurter.app/latest?from=USD')
    if not isinstance(data.get('rates'), dict):
        raise ValueError('Frankfurter returned invalid payload')
    rates: dict[str, str] = {'USD': '1'}
    for code, raw_rate in data['rates'].items():
        if not isinstance(code, str) or len(code) > 10:
            continue
        parsed = _positive_decimal_str(raw_rate)
        if parsed:
            rates[code.upper()] = parsed
    if 'CNY' not in rates:
        raise ValueError('Frankfurter missing CNY rate')
    date_str = data.get('date')
    if isinstance(date_str, str) and len(date_str) == 10:
        as_of = datetime.fromisoformat(f'{date_str}T00:00:00+00:00').isoformat()
    else:
        as_of = now().isoformat()
    return rates, as_of, 'Frankfurter (ECB)'


def _fetch_okx_stablecoin_usd_rate(inst_id: str) -> str | None:
    """Return how many stablecoins equal 1 USD (i.e. 1 / (USD per stablecoin))."""
    try:
        data = _http_get_json(f'https://www.okx.com/api/v5/market/ticker?instId={inst_id}', timeout=6)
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
        day_end = datetime(target_day.year, target_day.month, target_day.day, 0, 0, 0, tzinfo=BJ_TZ) + timedelta(days=1)
        after_ms = int(day_end.timestamp() * 1000)
        url = f'https://www.okx.com/api/v5/market/history-candles?instId={inst_id}&bar=1Dutc&after={after_ms}&limit=3'
        data = _http_get_json(url, timeout=6)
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


def fetch_historical_fx_day(target_day: date) -> dict:
    """Fetch historical USD-based FX rates on or before target_day (never uses future dates)."""
    day_str = target_day.isoformat()
    data = _http_get_json(f'https://api.frankfurter.app/{day_str}?from=USD', timeout=8)
    if not isinstance(data.get('rates'), dict):
        raise ValueError(f'Frankfurter historical payload invalid for {day_str}')
    rates: dict[str, str] = {'USD': '1'}
    for code, raw_rate in data['rates'].items():
        if not isinstance(code, str) or len(code) > 10:
            continue
        parsed = _positive_decimal_str(raw_rate)
        if parsed:
            rates[code.upper()] = parsed
    if 'CNY' not in rates:
        raise ValueError(f'Frankfurter historical rates missing CNY for {day_str}')

    ecb_date = data.get('date') if isinstance(data.get('date'), str) else day_str
    as_of = datetime.fromisoformat(f'{ecb_date}T00:00:00+00:00').isoformat() if len(ecb_date) == 10 else now().isoformat()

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


def save_historical_fx_day(session, target_day: date, snapshot: dict) -> None:
    key = f'{FX_HIST_PREFIX}{target_day.isoformat()}'
    stmt = insert(Setting).values(key=key, value=snapshot)
    stmt = stmt.on_conflict_do_update(index_elements=['key'], set_={'value': snapshot})
    session.execute(stmt)
    from . import v3_relational as _v3r
    _v3r.sync_fx_snapshot_v3(session, snapshot)


def get_historical_fx_rates(session, target_day: date, *, allow_fetch: bool = False) -> dict | None:
    """Return FX snapshot for target_day (strictly on or before target_day; never uses future FX)."""
    today_bj = now().astimezone(BJ_TZ).date()
    day_str = target_day.isoformat()

    row = session.get(Setting, f'{FX_HIST_PREFIX}{day_str}')
    if row and isinstance(row.value, dict) and isinstance(row.value.get('rates'), dict) and row.value['rates']:
        return dict(row.value)

    if target_day >= today_bj:
        live = get_fx_rates(session, force_refresh=False) if allow_fetch else _read_cached_fx(session)
        if live and live.get('rates'):
            return {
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
        return None

    if allow_fetch:
        try:
            snap = fetch_historical_fx_day(target_day)
            save_historical_fx_day(session, target_day, snap)
            return snap
        except Exception:
            pass

    # Fallback: last stored historical FX strictly BEFORE target_day (never future!)
    for back in range(1, 8):
        prev_day = target_day - timedelta(days=back)
        prev_row = session.get(Setting, f'{FX_HIST_PREFIX}{prev_day.isoformat()}')
        if prev_row and isinstance(prev_row.value, dict) and prev_row.value.get('rates'):
            return {
                **prev_row.value,
                'date': day_str,
                'fx_as_of_date': prev_row.value.get('fx_as_of_date') or prev_day.isoformat(),
                'is_estimated': True,
            }
    return None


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
