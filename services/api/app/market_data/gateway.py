"""Shared public market-data HTTP gateway (A3).

Single pooled HTTP client, strict host allowlist, URL encoding, per-host rate limiting,
bounded retry/backoff on transient upstream errors, response size cap (8 MB), and TTL caching.
Never sends private holdings, balances, account IDs, or credentials to upstream hosts.
"""
from __future__ import annotations

import json
import threading
import time
from typing import Any
from urllib.parse import quote as urlquote, urlparse

import httpx

ALLOWED_HOSTS: frozenset[str] = frozenset({
    'query1.finance.yahoo.com',
    'query2.finance.yahoo.com',
    'www.okx.com',
    'fund.eastmoney.com',
    'api.fund.eastmoney.com',
    'fundf10.eastmoney.com',
})

MAX_RESPONSE_BYTES = 8 * 1024 * 1024
DEFAULT_TIMEOUT_SEC = 8.0
DEFAULT_CONNECT_TIMEOUT_SEC = 3.0
DEFAULT_MAX_RETRIES = 2
DEFAULT_HOST_MIN_INTERVAL_SEC = 0.08
RETRYABLE_STATUS_CODES: frozenset[int] = frozenset({429, 500, 502, 503, 504})

_CLIENT_LOCK = threading.Lock()
_SHARED_CLIENT: httpx.Client | None = None

_RATE_LOCK = threading.Lock()
_LAST_HOST_REQ_TS: dict[str, float] = {}

_CACHE_LOCK = threading.Lock()
_RAW_CACHE: dict[str, tuple[float, float, str]] = {}
_MAX_CACHE_ENTRIES = 512


def get_http_client() -> httpx.Client:
    """Return process-wide pooled httpx.Client for public market-data requests."""
    global _SHARED_CLIENT
    if _SHARED_CLIENT is None or _SHARED_CLIENT.is_closed:
        with _CLIENT_LOCK:
            if _SHARED_CLIENT is None or _SHARED_CLIENT.is_closed:
                _SHARED_CLIENT = httpx.Client(
                    timeout=httpx.Timeout(DEFAULT_TIMEOUT_SEC, connect=DEFAULT_CONNECT_TIMEOUT_SEC),
                    limits=httpx.Limits(max_connections=32, max_keepalive_connections=16),
                    follow_redirects=False,
                    trust_env=False,
                    headers={
                        'User-Agent': 'Mozilla/5.0 PortfolioObservatory/2.0',
                        'Accept': 'application/json,text/javascript,*/*',
                    },
                )
    return _SHARED_CLIENT


def reset_gateway_state() -> None:
    """Clear TTL cache & per-host rate limiter timestamps (useful in isolated tests)."""
    with _CACHE_LOCK:
        _RAW_CACHE.clear()
    with _RATE_LOCK:
        _LAST_HOST_REQ_TS.clear()


def encode_symbol(symbol: str, *, safe: str = '') -> str:
    return urlquote((symbol or '').strip(), safe=safe)


def validate_public_url(url: str) -> str:
    parsed = urlparse(url)
    if parsed.scheme != 'https':
        raise ValueError(f'行情网关仅允许 HTTPS 协议: {parsed.scheme!r}')
    host = (parsed.hostname or '').lower()
    if host not in ALLOWED_HOSTS:
        raise ValueError(f'行情网关拒绝未授权上游域名: {host!r}')
    return host


def _throttle_host(host: str, min_interval_sec: float = DEFAULT_HOST_MIN_INTERVAL_SEC) -> None:
    if min_interval_sec <= 0:
        return
    with _RATE_LOCK:
        now_m = time.monotonic()
        last = _LAST_HOST_REQ_TS.get(host, 0.0)
        wait_s = min_interval_sec - (now_m - last)
        if wait_s > 0:
            _LAST_HOST_REQ_TS[host] = now_m + wait_s
        else:
            _LAST_HOST_REQ_TS[host] = now_m
            wait_s = 0.0
    if wait_s > 0:
        time.sleep(min(wait_s, 10.0))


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
    """Fetch UTF-8 text from an allowlisted public market-data endpoint."""
    host = validate_public_url(url)
    if cache_ttl > 0:
        cached = _cache_get(url)
        if cached is not None:
            return cached

    headers: dict[str, str] = {}
    if referer:
        headers['Referer'] = referer

    eff_client = client if client is not None else get_http_client()
    eff_read = float(timeout)
    eff_connect = (
        min(float(connect_timeout), eff_read)
        if connect_timeout is not None
        else min(DEFAULT_CONNECT_TIMEOUT_SEC, eff_read)
    )
    req_timeout = httpx.Timeout(timeout=eff_read, connect=eff_connect, read=eff_read)
    last_exc: Exception | None = None
    for attempt in range(max(1, int(max_retries) + 1)):
        _throttle_host(host)
        try:
            resp = eff_client.get(url, headers=headers, timeout=req_timeout) if headers else eff_client.get(url, timeout=req_timeout)
            if resp.status_code in RETRYABLE_STATUS_CODES and attempt < max_retries:
                time.sleep(0.15 * (2 ** attempt))
                continue
            if hasattr(resp, 'raise_for_status'):
                resp.raise_for_status()
            payload = getattr(resp, 'content', None)
            if payload is None:
                if hasattr(resp, 'text') and isinstance(resp.text, str):
                    text = resp.text
                elif hasattr(resp, 'json'):
                    text = json.dumps(resp.json())
                else:
                    raise ValueError('行情响应缺少内容')
            else:
                if len(payload) > MAX_RESPONSE_BYTES:
                    raise ValueError('行情响应过大')
                text = payload.decode('utf-8-sig')
            if cache_ttl > 0:
                _cache_put(url, text, cache_ttl)
            return text
        except Exception as exc:
            last_exc = exc
            if isinstance(exc, ValueError):
                raise
            if attempt < max_retries:
                time.sleep(0.15 * (2 ** attempt))
                continue
    if allow_stale_on_error:
        stale = _cache_get(url, allow_stale=True)
        if stale is not None:
            return stale
    raise last_exc if last_exc is not None else RuntimeError('行情网关请求失败')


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
    raw = fetch_text(
        url,
        referer=referer,
        timeout=timeout,
        connect_timeout=connect_timeout,
        cache_ttl=cache_ttl,
        max_retries=max_retries,
        allow_stale_on_error=allow_stale_on_error,
        client=client,
    )
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError('行情响应不是 JSON 对象')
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
