"""Shared public market-data HTTP gateway (A3 / H5 domain-separated).

Delegates pooled HTTP transport, strict host allowlist, no-proxy/no-redirect enforcement,
per-domain/per-host rate limiting, decompressed streaming byte caps, and sanitized error
classification (including 429 Retry-After) to `app.outbound_http` (`domain='market'`),
while keeping market-domain TTL caching and existing helper signatures compatible.
"""
from __future__ import annotations

import json
import threading
import time
from typing import Any
from urllib.parse import quote as urlquote

import httpx

from ..outbound_http import (
    DOMAIN_CONFIGS,
    MARKET_ALLOWED_HOSTS,
    OutboundHttpError,
    OutboundValidationError,
    fetch_domain_text,
    get_domain_client,
    reset_outbound_state,
    validate_domain_url,
)

ALLOWED_HOSTS: frozenset[str] = MARKET_ALLOWED_HOSTS
MAX_RESPONSE_BYTES = DOMAIN_CONFIGS['market'].max_response_bytes
DEFAULT_TIMEOUT_SEC = DOMAIN_CONFIGS['market'].timeout_sec
DEFAULT_CONNECT_TIMEOUT_SEC = DOMAIN_CONFIGS['market'].connect_timeout_sec
DEFAULT_MAX_RETRIES = DOMAIN_CONFIGS['market'].max_retries
DEFAULT_HOST_MIN_INTERVAL_SEC = DOMAIN_CONFIGS['market'].min_interval_sec
RETRYABLE_STATUS_CODES: frozenset[int] = frozenset({429, 500, 502, 503, 504})

_CACHE_LOCK = threading.Lock()
_RAW_CACHE: dict[str, tuple[float, float, str]] = {}
_MAX_CACHE_ENTRIES = 512


def get_http_client() -> httpx.Client:
    """Return process-wide pooled httpx.Client for public market-data requests."""
    return get_domain_client('market')


def reset_gateway_state() -> None:
    """Clear TTL cache & per-host rate limiter timestamps (useful in isolated tests)."""
    with _CACHE_LOCK:
        _RAW_CACHE.clear()
    reset_outbound_state('market')


def encode_symbol(symbol: str, *, safe: str = '') -> str:
    return urlquote((symbol or '').strip(), safe=safe)


def validate_public_url(url: str) -> str:
    return validate_domain_url('market', url)


def _cache_get(key: str, *, allow_stale: bool = False) -> str | None:
    now_m = time.monotonic()
    with _CACHE_LOCK:
        entry = _RAW_CACHE.get(key)
        if entry is None:
            return None
        stored_at, ttl, body = entry
        if allow_stale or (now_m - stored_at <= ttl):
            return body
        return None


def _cache_put(key: str, body: str, ttl: float) -> None:
    if ttl <= 0:
        return
    now_m = time.monotonic()
    with _CACHE_LOCK:
        if len(_RAW_CACHE) >= _MAX_CACHE_ENTRIES and key not in _RAW_CACHE:
            oldest = min(_RAW_CACHE, key=lambda k: _RAW_CACHE[k][0])
            _RAW_CACHE.pop(oldest, None)
        _RAW_CACHE[key] = (now_m, float(ttl), body)


def fetch_text(
    url: str,
    *,
    referer: str | None = None,
    timeout: float = DEFAULT_TIMEOUT_SEC,
    connect_timeout: float | None = None,
    cache_ttl: float = 0.0,
    max_retries: int = DEFAULT_MAX_RETRIES,
    allow_stale_on_error: bool = False,
    client: httpx.Client | None = None,
) -> str:
    """Fetch UTF-8 text from an allowlisted public market-data endpoint (with streaming byte cap)."""
    validate_public_url(url)
    if cache_ttl > 0:
        cached = _cache_get(url)
        if cached is not None:
            return cached

    eff_client = client if client is not None else get_http_client()
    try:
        text = fetch_domain_text(
            'market',
            url,
            referer=referer,
            timeout=timeout,
            connect_timeout=connect_timeout,
            max_retries=max_retries,
            max_response_bytes=MAX_RESPONSE_BYTES,
            client=eff_client,
        )
    except OutboundValidationError:
        raise
    except OutboundHttpError:
        if allow_stale_on_error:
            stale = _cache_get(url, allow_stale=True)
            if stale is not None:
                return stale
        raise
    except Exception:
        if allow_stale_on_error:
            stale = _cache_get(url, allow_stale=True)
            if stale is not None:
                return stale
        raise

    if cache_ttl > 0:
        _cache_put(url, text, cache_ttl)
    return text


def _parse_json_object(raw: str) -> dict[str, Any]:
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        raise OutboundValidationError(
            domain='market',
            kind='format_changed',
            safe_message='行情响应不是有效 JSON',
            retryable=False,
        ) from None
    if not isinstance(data, dict):
        raise OutboundValidationError(
            domain='market',
            kind='format_changed',
            safe_message='行情响应不是 JSON 对象',
            retryable=False,
        )
    return data


def fetch_json(
    url: str,
    *,
    referer: str | None = None,
    timeout: float = DEFAULT_TIMEOUT_SEC,
    connect_timeout: float | None = None,
    cache_ttl: float = 0.0,
    max_retries: int = DEFAULT_MAX_RETRIES,
    allow_stale_on_error: bool = False,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    validate_public_url(url)
    if cache_ttl > 0:
        cached = _cache_get(url)
        if cached is not None:
            try:
                return _parse_json_object(cached)
            except OutboundValidationError:
                pass

    try:
        raw = fetch_text(
            url,
            referer=referer,
            timeout=timeout,
            connect_timeout=connect_timeout,
            cache_ttl=0.0,
            max_retries=max_retries,
            allow_stale_on_error=False,
            client=client,
        )
        data = _parse_json_object(raw)
    except OutboundValidationError:
        raise
    except Exception:
        if allow_stale_on_error:
            stale = _cache_get(url, allow_stale=True)
            if stale is not None:
                try:
                    return _parse_json_object(stale)
                except OutboundValidationError:
                    pass
        raise

    if cache_ttl > 0:
        _cache_put(url, raw, cache_ttl)
    return data


def fetch_okx_ticker(inst_id: str, *, timeout: float = 6.0, cache_ttl: float = 2.0) -> dict[str, Any]:
    enc = encode_symbol(inst_id.upper(), safe='-')
    return fetch_json(f'https://www.okx.com/api/v5/market/ticker?instId={enc}', timeout=timeout, cache_ttl=cache_ttl)


def fetch_yahoo_chart(
    symbol: str,
    *,
    interval: str = '1m',
    range_str: str = '5d',
    include_pre_post: bool = False,
    timeout: float = 8.0,
    cache_ttl: float = 15.0,
) -> dict[str, Any]:
    enc = encode_symbol(symbol, safe='')
    pre_post = 'true' if include_pre_post else 'false'
    qs = f'?interval={encode_symbol(interval)}&range={encode_symbol(range_str)}&includePrePost={pre_post}'
    last_exc: Exception | None = None
    for host in ('query1.finance.yahoo.com', 'query2.finance.yahoo.com'):
        try:
            return fetch_json(
                f'https://{host}/v8/finance/chart/{enc}{qs}',
                timeout=timeout,
                cache_ttl=cache_ttl,
                max_retries=1,
            )
        except Exception as exc:
            last_exc = exc
    raise last_exc if last_exc is not None else RuntimeError('Yahoo 行情不可用')


def fetch_eastmoney_pingzhong(code: str, *, timeout: float = 8.0, cache_ttl: float = 60.0) -> str:
    digits = encode_symbol(code, safe='')
    return fetch_text(
        f'https://fund.eastmoney.com/pingzhongdata/{digits}.js',
        referer='https://fund.eastmoney.com/',
        timeout=timeout,
        cache_ttl=cache_ttl,
    )


def fetch_eastmoney_lsjz(code: str, *, page_index: int = 1, page_size: int = 20, timeout: float = 8.0, cache_ttl: float = 60.0) -> dict[str, Any]:
    digits = encode_symbol(code, safe='')
    url = f'https://api.fund.eastmoney.com/f10/lsjz?fundCode={digits}&pageIndex={int(page_index)}&pageSize={int(page_size)}'
    return fetch_json(url, referer='https://fundf10.eastmoney.com/', timeout=timeout, cache_ttl=cache_ttl)
