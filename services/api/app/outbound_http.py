"""Domain-separated secure streaming outbound HTTP client (H5).

Security and operational guarantees:
- Strict domain isolation (`market`, `fx`) with independent host allowlists,
  connection pools, per-domain/per-host rate limiters, timeouts, and byte caps.
- Disables automatic redirects (`follow_redirects=False`) and implicit
  environment proxies (`trust_env=False`).
- Accepts only fixed HTTPS services (port 443, no userinfo/credentials in URL,
  no control characters); never accepts user-supplied URLs.
- Enforces streaming decompressed response byte limits via `iter_bytes()`.
- Produces sanitized error classifications (`OutboundHttpError`) that never
  expose query strings, credentials, headers, or raw response bodies, and
  preserves `Retry-After` parsing for HTTP 429 responses.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import http.cookiejar as cookiejar
import json
import math
import os
import threading
import time
from typing import Any
from urllib.parse import urlparse

import httpx


class _RejectAllCookiesPolicy(cookiejar.DefaultCookiePolicy):
    """Ensure stateless outbound domain pools never persist or echo upstream cookies."""

    def set_ok(self, cookie, request) -> bool:  # type: ignore[override]
        return False

    def return_ok(self, cookie, request) -> bool:  # type: ignore[override]
        return False

REDIRECT_STATUS_CODES: frozenset[int] = frozenset({301, 302, 303, 307, 308})
RETRYABLE_5XX_STATUS_CODES: frozenset[int] = frozenset({500, 502, 503, 504})
DEFAULT_MAX_INLINE_RETRY_AFTER_WAIT_SEC = 2.0


@dataclass(frozen=True)
class OutboundDomainConfig:
    name: str
    allowed_hosts: frozenset[str]
    max_response_bytes: int
    timeout_sec: float
    connect_timeout_sec: float
    max_connections: int
    max_keepalive_connections: int
    min_interval_sec: float
    max_retries: int
    headers: tuple[tuple[str, str], ...]


MARKET_ALLOWED_HOSTS: frozenset[str] = frozenset({
    'query1.finance.yahoo.com',
    'query2.finance.yahoo.com',
    'www.okx.com',
    'fund.eastmoney.com',
    'api.fund.eastmoney.com',
    'fundf10.eastmoney.com',
})

FX_ALLOWED_HOSTS: frozenset[str] = frozenset({
    'open.er-api.com',
    'api.frankfurter.dev',
})

SEC_ALLOWED_HOSTS: frozenset[str] = frozenset({
    'data.sec.gov',
    'www.sec.gov',
})

DEFAULT_SEC_USER_AGENT = 'PortfolioObservatory/2.0 (research-contact@portfolio-observatory.local)'


def get_sec_user_agent() -> str:
    """Return SEC Fair-Access compliant User-Agent (configurable via env, validated)."""
    raw = (
        os.environ.get('PORTFOLIO_SEC_USER_AGENT')
        or os.environ.get('SEC_USER_AGENT')
        or DEFAULT_SEC_USER_AGENT
    ).strip()
    if (
        len(raw) < 8
        or len(raw) > 200
        or any(ord(ch) < 32 or ord(ch) == 127 for ch in raw)
        or ('@' not in raw and '.' not in raw)
    ):
        return DEFAULT_SEC_USER_AGENT
    return raw


DOMAIN_CONFIGS: dict[str, OutboundDomainConfig] = {
    'market': OutboundDomainConfig(
        name='market',
        allowed_hosts=MARKET_ALLOWED_HOSTS,
        max_response_bytes=8 * 1024 * 1024,
        timeout_sec=8.0,
        connect_timeout_sec=3.0,
        max_connections=32,
        max_keepalive_connections=16,
        min_interval_sec=0.08,
        max_retries=2,
        headers=(
            ('User-Agent', 'Mozilla/5.0 PortfolioObservatory/2.0'),
            ('Accept', 'application/json,text/javascript,*/*'),
        ),
    ),
    'fx': OutboundDomainConfig(
        name='fx',
        allowed_hosts=FX_ALLOWED_HOSTS,
        max_response_bytes=2 * 1024 * 1024,
        timeout_sec=6.0,
        connect_timeout_sec=3.0,
        max_connections=12,
        max_keepalive_connections=6,
        min_interval_sec=0.15,
        max_retries=1,
        headers=(
            ('User-Agent', 'PortfolioObservatory/2.0 FXClient'),
            ('Accept', 'application/json'),
        ),
    ),
    'sec': OutboundDomainConfig(
        name='sec',
        allowed_hosts=SEC_ALLOWED_HOSTS,
        max_response_bytes=12 * 1024 * 1024,
        timeout_sec=10.0,
        connect_timeout_sec=4.0,
        max_connections=4,
        max_keepalive_connections=2,
        min_interval_sec=0.5,
        max_retries=1,
        headers=(
            ('User-Agent', DEFAULT_SEC_USER_AGENT),
            ('Accept', 'application/json,text/html,text/plain;q=0.9'),
            ('Accept-Encoding', 'gzip, deflate'),
        ),
    ),
}


class OutboundHttpError(httpx.HTTPError):
    """Sanitized outbound HTTP error compatible with `httpx.HTTPError`."""

    def __init__(
        self,
        *,
        domain: str,
        kind: str,
        safe_message: str,
        status_code: int | None = None,
        retry_after_sec: float | None = None,
        retryable: bool = False,
    ) -> None:
        super().__init__(safe_message)
        self.domain = domain
        self.kind = kind
        self.safe_message = safe_message
        self.status_code = status_code
        self.retry_after_sec = retry_after_sec
        self.retryable = retryable


class OutboundValidationError(OutboundHttpError, ValueError):
    """Validation/size/format outbound error preserving `ValueError` compatibility."""


_CLIENT_LOCK = threading.Lock()
_DOMAIN_CLIENTS: dict[str, httpx.Client] = {}

_RATE_LOCK = threading.Lock()
_LAST_DOMAIN_HOST_TS: dict[tuple[str, str], float] = {}


def get_domain_config(domain: str) -> OutboundDomainConfig:
    cfg = DOMAIN_CONFIGS.get(domain)
    if cfg is None:
        raise OutboundValidationError(
            domain=str(domain),
            kind='invalid_url',
            safe_message=f'未配置的出站域: {domain}',
            retryable=False,
        )
    return cfg


def get_domain_client(domain: str) -> httpx.Client:
    """Return process-wide pooled `httpx.Client` isolated to `domain`."""
    cfg = get_domain_config(domain)
    existing = _DOMAIN_CLIENTS.get(cfg.name)
    if existing is not None and not existing.is_closed:
        return existing
    with _CLIENT_LOCK:
        existing = _DOMAIN_CLIENTS.get(cfg.name)
        if existing is None or existing.is_closed:
            existing = httpx.Client(
                timeout=httpx.Timeout(cfg.timeout_sec, connect=cfg.connect_timeout_sec),
                limits=httpx.Limits(
                    max_connections=cfg.max_connections,
                    max_keepalive_connections=cfg.max_keepalive_connections,
                ),
                cookies=cookiejar.CookieJar(policy=_RejectAllCookiesPolicy()),
                follow_redirects=False,
                trust_env=False,
                headers=dict(cfg.headers),
            )
            _DOMAIN_CLIENTS[cfg.name] = existing
        return existing


def close_domain_clients(domain: str | None = None) -> None:
    """Close pooled HTTP client(s) cleanly."""
    with _CLIENT_LOCK:
        targets = [domain] if domain is not None else list(_DOMAIN_CLIENTS.keys())
        for name in targets:
            client = _DOMAIN_CLIENTS.pop(name, None)
            if client is not None and not client.is_closed:
                client.close()


def reset_outbound_state(domain: str | None = None) -> None:
    """Clear per-domain/per-host rate limiter timestamps (useful in isolated tests)."""
    with _RATE_LOCK:
        if domain is None:
            _LAST_DOMAIN_HOST_TS.clear()
        else:
            for key in [k for k in _LAST_DOMAIN_HOST_TS if k[0] == domain]:
                _LAST_DOMAIN_HOST_TS.pop(key, None)


def validate_domain_url(domain: str, url: str) -> str:
    """Validate that `url` is a clean HTTPS endpoint on an allowlisted host for `domain`."""
    cfg = get_domain_config(domain)
    if not isinstance(url, str) or not url or any(ch.isspace() or ord(ch) < 32 or ch == '\\' for ch in url):
        raise OutboundValidationError(
            domain=cfg.name,
            kind='invalid_url',
            safe_message=f'{cfg.name} 出站请求地址格式无效',
            retryable=False,
        )
    parsed = urlparse(url)
    if parsed.scheme != 'https':
        raise OutboundValidationError(
            domain=cfg.name,
            kind='invalid_url',
            safe_message=f'{cfg.name} 出站网关仅允许 HTTPS 协议',
            retryable=False,
        )
    if parsed.username is not None or parsed.password is not None:
        raise OutboundValidationError(
            domain=cfg.name,
            kind='invalid_url',
            safe_message=f'{cfg.name} 出站网关禁止地址携带凭证',
            retryable=False,
        )
    try:
        port = parsed.port
    except ValueError:
        raise OutboundValidationError(
            domain=cfg.name,
            kind='invalid_url',
            safe_message=f'{cfg.name} 出站请求端口无效',
            retryable=False,
        ) from None
    if port not in (None, 443):
        raise OutboundValidationError(
            domain=cfg.name,
            kind='invalid_url',
            safe_message=f'{cfg.name} 出站网关仅允许标准 443 端口',
            retryable=False,
        )
    host = (parsed.hostname or '').rstrip('.').lower()
    if host not in cfg.allowed_hosts:
        raise OutboundValidationError(
            domain=cfg.name,
            kind='invalid_url',
            safe_message=f'{cfg.name} 出站网关拒绝未授权上游域名',
            retryable=False,
        )
    return host


def parse_retry_after(
    raw: str | None,
    *,
    now_dt: datetime | None = None,
) -> float | None:
    """Parse HTTP `Retry-After` header (delta-seconds or HTTP-date) without truncating real wait time."""
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    try:
        secs = float(text)
        if not math.isfinite(secs):
            return None
        return max(0.0, secs)
    except ValueError:
        pass
    try:
        dt = parsedate_to_datetime(text)
    except (TypeError, ValueError, IndexError, OverflowError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    base = now_dt or datetime.now(timezone.utc)
    if base.tzinfo is None:
        base = base.replace(tzinfo=timezone.utc)
    delta = (dt - base).total_seconds()
    if not math.isfinite(delta):
        return None
    return max(0.0, delta)


def _throttle_domain_host(domain: str, host: str, min_interval_sec: float) -> None:
    if min_interval_sec <= 0:
        return
    key = (domain, host)
    with _RATE_LOCK:
        now_m = time.monotonic()
        last = _LAST_DOMAIN_HOST_TS.get(key, 0.0)
        wait_s = min_interval_sec - (now_m - last)
        if wait_s > 0:
            _LAST_DOMAIN_HOST_TS[key] = now_m + wait_s
        else:
            _LAST_DOMAIN_HOST_TS[key] = now_m
            wait_s = 0.0
    if wait_s > 0:
        time.sleep(min(wait_s, 10.0))


def _get_header_ci(headers: Any, name: str) -> str | None:
    if headers is None:
        return None
    if hasattr(headers, 'get'):
        val = headers.get(name)
        if isinstance(val, str):
            return val
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            return str(val)
        lower_name = name.lower()
        if hasattr(headers, 'items'):
            try:
                items = headers.items()
            except Exception:
                return None
            for k, v in items:
                if isinstance(k, str) and k.lower() == lower_name:
                    if isinstance(v, str):
                        return v
                    if isinstance(v, (int, float)) and not isinstance(v, bool):
                        return str(v)
    return None


def _read_bounded_stream(resp: Any, max_bytes: int, *, domain: str) -> bytes:
    """Read response body in chunks, enforcing decompressed byte cap immediately."""
    cl_raw = _get_header_ci(getattr(resp, 'headers', None), 'Content-Length')
    if cl_raw is not None:
        try:
            cl_int = int(cl_raw.strip())
        except ValueError:
            cl_int = None
        if cl_int is not None and cl_int > max_bytes:
            raise OutboundValidationError(
                domain=domain,
                kind='response_too_large',
                safe_message=f'{domain} 上游响应过大（超过大小上限）',
                retryable=False,
            )
    buf = bytearray()
    chunk_sz = min(65536, max(256, int(max_bytes) // 4)) if max_bytes > 0 else 65536
    for chunk in resp.iter_bytes(chunk_size=chunk_sz):
        if not chunk:
            continue
        buf.extend(chunk)
        if len(buf) > max_bytes:
            raise OutboundValidationError(
                domain=domain,
                kind='response_too_large',
                safe_message=f'{domain} 上游解压后响应过大（超过大小上限）',
                retryable=False,
            )
    return bytes(buf)


def _classify_http_status(domain: str, status_code: int, headers: Any) -> OutboundHttpError | None:
    if 200 <= status_code < 300:
        return None
    if status_code in REDIRECT_STATUS_CODES:
        return OutboundHttpError(
            domain=domain,
            kind='redirect_blocked',
            safe_message=f'{domain} 上游返回重定向（HTTP {status_code}），已按安全策略拦截',
            status_code=status_code,
            retryable=False,
        )
    if status_code == 429:
        retry_after = parse_retry_after(_get_header_ci(headers, 'Retry-After'))
        return OutboundHttpError(
            domain=domain,
            kind='rate_limited',
            safe_message=f'{domain} 上游触发限流（HTTP 429）',
            status_code=429,
            retry_after_sec=retry_after,
            retryable=True,
        )
    if status_code in RETRYABLE_5XX_STATUS_CODES or status_code >= 500:
        return OutboundHttpError(
            domain=domain,
            kind='upstream_5xx',
            safe_message=f'{domain} 上游服务暂时异常（HTTP {status_code}）',
            status_code=status_code,
            retryable=status_code in RETRYABLE_5XX_STATUS_CODES,
        )
    return OutboundHttpError(
        domain=domain,
        kind='http_client_error',
        safe_message=f'{domain} 上游拒绝请求（HTTP {status_code}）',
        status_code=status_code,
        retryable=False,
    )


def _extract_non_streaming_payload(resp: Any, max_bytes: int, *, domain: str) -> str:
    payload = getattr(resp, 'content', None)
    if isinstance(payload, (bytes, bytearray)):
        if len(payload) > max_bytes:
            raise OutboundValidationError(
                domain=domain,
                kind='response_too_large',
                safe_message=f'{domain} 上游响应过大（超过大小上限）',
                retryable=False,
            )
        try:
            return bytes(payload).decode('utf-8-sig')
        except UnicodeDecodeError:
            raise OutboundValidationError(
                domain=domain,
                kind='format_changed',
                safe_message=f'{domain} 上游响应编码无法解析',
                retryable=False,
            ) from None
    text_attr = getattr(resp, 'text', None)
    if isinstance(text_attr, str):
        raw_bytes = text_attr.encode('utf-8')
        if len(raw_bytes) > max_bytes:
            raise OutboundValidationError(
                domain=domain,
                kind='response_too_large',
                safe_message=f'{domain} 上游响应过大（超过大小上限）',
                retryable=False,
            )
        return text_attr
    if hasattr(resp, 'json'):
        text = json.dumps(resp.json())
        if len(text.encode('utf-8')) > max_bytes:
            raise OutboundValidationError(
                domain=domain,
                kind='response_too_large',
                safe_message=f'{domain} 上游响应过大（超过大小上限）',
                retryable=False,
            )
        return text
    raise OutboundValidationError(
        domain=domain,
        kind='format_changed',
        safe_message=f'{domain} 上游响应缺少内容',
        retryable=False,
    )


def fetch_domain_text(
    domain: str,
    url: str,
    *,
    referer: str | None = None,
    extra_headers: dict[str, str] | None = None,
    timeout: float | None = None,
    connect_timeout: float | None = None,
    max_retries: int | None = None,
    max_response_bytes: int | None = None,
    max_inline_retry_after_wait: float = DEFAULT_MAX_INLINE_RETRY_AFTER_WAIT_SEC,
    client: Any = None,
) -> str:
    """Fetch UTF-8 text via a domain-isolated streaming HTTP client."""
    cfg = get_domain_config(domain)
    host = validate_domain_url(cfg.name, url)
    eff_max_bytes = cfg.max_response_bytes if max_response_bytes is None else int(max_response_bytes)

    headers: dict[str, str] = {}
    if cfg.name == 'sec':
        headers['User-Agent'] = get_sec_user_agent()
    if referer:
        headers['Referer'] = referer
    if extra_headers:
        for hk, hv in extra_headers.items():
            if hk and hv is not None:
                headers[str(hk)] = str(hv)

    eff_client = client if client is not None else get_domain_client(cfg.name)
    use_streaming = isinstance(eff_client, httpx.Client)
    eff_read = float(timeout) if timeout is not None else cfg.timeout_sec
    eff_connect = (
        min(float(connect_timeout), eff_read)
        if connect_timeout is not None
        else min(cfg.connect_timeout_sec, eff_read)
    )
    eff_retries = cfg.max_retries if max_retries is None else max(0, int(max_retries))
    req_timeout = httpx.Timeout(timeout=eff_read, connect=eff_connect, read=eff_read)

    last_err: OutboundHttpError | None = None
    for attempt in range(eff_retries + 1):
        _throttle_domain_host(cfg.name, host, cfg.min_interval_sec)
        try:
            if use_streaming:
                stream_kw: dict[str, Any] = {'timeout': req_timeout}
                if headers:
                    stream_kw['headers'] = headers
                with eff_client.stream('GET', url, **stream_kw) as resp:
                    status_err = _classify_http_status(cfg.name, int(resp.status_code), getattr(resp, 'headers', None))
                    if status_err is not None:
                        raise status_err
                    raw_bytes = _read_bounded_stream(resp, eff_max_bytes, domain=cfg.name)
                try:
                    return raw_bytes.decode('utf-8-sig')
                except UnicodeDecodeError:
                    raise OutboundValidationError(
                        domain=cfg.name,
                        kind='format_changed',
                        safe_message=f'{cfg.name} 上游响应编码无法解析',
                        retryable=False,
                    ) from None
            else:
                resp = eff_client.get(url, headers=headers, timeout=req_timeout) if headers else eff_client.get(url, timeout=req_timeout)
                raw_status = getattr(resp, 'status_code', None)
                status_err = (
                    _classify_http_status(cfg.name, raw_status, getattr(resp, 'headers', None))
                    if isinstance(raw_status, int) and not isinstance(raw_status, bool)
                    else None
                )
                if status_err is not None:
                    raise status_err
                if hasattr(resp, 'raise_for_status'):
                    resp.raise_for_status()
                return _extract_non_streaming_payload(resp, eff_max_bytes, domain=cfg.name)
        except OutboundHttpError as exc:
            last_err = exc
            if not exc.retryable or attempt >= eff_retries:
                raise
            if exc.kind == 'rate_limited':
                wait_s = exc.retry_after_sec if exc.retry_after_sec is not None else 0.15 * (2 ** attempt)
                if wait_s <= max_inline_retry_after_wait:
                    time.sleep(wait_s)
                    continue
                raise
            time.sleep(0.15 * (2 ** attempt))
        except (httpx.TimeoutException, TimeoutError):
            last_err = OutboundHttpError(
                domain=cfg.name,
                kind='timeout',
                safe_message=f'{cfg.name} 上游请求超时',
                retryable=True,
            )
            if attempt < eff_retries:
                time.sleep(0.15 * (2 ** attempt))
                continue
            raise last_err from None
        except (httpx.TransportError, OSError):
            last_err = OutboundHttpError(
                domain=cfg.name,
                kind='network_error',
                safe_message=f'{cfg.name} 上游网络连接失败',
                retryable=True,
            )
            if attempt < eff_retries:
                time.sleep(0.15 * (2 ** attempt))
                continue
            raise last_err from None
    raise last_err if last_err is not None else OutboundHttpError(
        domain=cfg.name,
        kind='network_error',
        safe_message=f'{cfg.name} 上游请求失败',
        retryable=True,
    )


def fetch_domain_json(
    domain: str,
    url: str,
    *,
    referer: str | None = None,
    extra_headers: dict[str, str] | None = None,
    timeout: float | None = None,
    connect_timeout: float | None = None,
    max_retries: int | None = None,
    max_inline_retry_after_wait: float = DEFAULT_MAX_INLINE_RETRY_AFTER_WAIT_SEC,
    client: Any = None,
) -> dict[str, Any]:
    """Fetch and parse a JSON object via a domain-isolated streaming HTTP client."""
    raw = fetch_domain_text(
        domain,
        url,
        referer=referer,
        extra_headers=extra_headers,
        timeout=timeout,
        connect_timeout=connect_timeout,
        max_retries=max_retries,
        max_inline_retry_after_wait=max_inline_retry_after_wait,
        client=client,
    )
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        raise OutboundValidationError(
            domain=domain,
            kind='format_changed',
            safe_message=f'{domain} 上游响应不是有效 JSON',
            retryable=False,
        ) from None
    if not isinstance(data, dict):
        raise OutboundValidationError(
            domain=domain,
            kind='format_changed',
            safe_message=f'{domain} 上游响应不是 JSON 对象',
            retryable=False,
        )
    return data
