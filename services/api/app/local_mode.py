"""Local single-user boundary, read-only ledger owner resolution, and in-memory throttling."""
import ipaddress
import os
import re
import threading
import time
from urllib.parse import urlsplit
from fastapi import HTTPException
from sqlalchemy import select, union
from starlette.concurrency import run_in_threadpool
from .db import (
    Account,
    Audit,
    Batch,
    Event,
    Instrument,
    Quote,
    SavedReport,
    Session,
    Setting,
    request_owner,
)

DEFAULT_ALLOWED_HOSTS = '127.0.0.1,localhost,testserver'
DEFAULT_ALLOWED_ORIGINS = (
    'http://127.0.0.1:5173,http://localhost:5173,'
    'http://127.0.0.1:4173,http://localhost:4173,'
    'http://127.0.0.1:8000,http://localhost:8000'
)
FORWARDED_HEADERS = ('forwarded', 'x-forwarded-for', 'x-real-ip', 'x-forwarded-host', 'x-forwarded-proto')
LOCAL_OWNER_PATTERN = re.compile(r'^[A-Za-z0-9._-]{1,36}$')
RESERVED_OWNERS = {'__anonymous__', '__no_owner__'}
OWNED_TABLES = (Account, Batch, Event, Quote, Instrument, SavedReport, Audit)


class LocalOwnerError(RuntimeError):
    """Raised when a unique local owner cannot be safely determined."""


def allowed_hosts() -> list[str]:
    return [h.strip() for h in os.environ.get('ALLOWED_HOSTS', DEFAULT_ALLOWED_HOSTS).split(',') if h.strip()]


def allowed_origins() -> set[str]:
    return {o.strip() for o in os.environ.get('ALLOWED_ORIGINS', DEFAULT_ALLOWED_ORIGINS).split(',') if o.strip()}


def local_request(request) -> bool:
    client = getattr(request, 'client', None)
    host = client.host if client else ''
    try:
        local = ipaddress.ip_address(host).is_loopback
    except ValueError:
        local = False
    return local and not any(h in request.headers for h in FORWARDED_HEADERS)


def origin_allowed(request) -> bool:
    sec_fetch_site = request.headers.get('sec-fetch-site')
    if sec_fetch_site and sec_fetch_site.strip().lower() not in {'same-origin', 'same-site', 'none'}:
        return False
    origins = allowed_origins()
    if 'origin' in request.headers:
        if request.headers['origin'].strip() not in origins:
            return False
    if request.method not in {'GET', 'HEAD', 'OPTIONS'} and 'referer' in request.headers:
        try:
            parts = urlsplit(request.headers['referer'].strip())
        except ValueError:
            return False
        ref_origin = f'{parts.scheme}://{parts.netloc}' if parts.scheme and parts.netloc else ''
        if ref_origin not in origins:
            return False
    return True


def configured_local_owner() -> str | None:
    raw = os.environ.get('LOCAL_OWNER', '').strip()
    if not raw:
        return None
    if raw in RESERVED_OWNERS or not LOCAL_OWNER_PATTERN.fullmatch(raw):
        raise LocalOwnerError('环境变量 LOCAL_OWNER 格式无效，请设置为有效的账本归属标识（例如 legacy 或对应的 UUID）。')
    return raw


def discover_ledger_owners() -> list[str]:
    """Read-only inspection of distinct owner_ids across owned ledger tables."""
    token = request_owner.set(None)
    try:
        with Session() as s:
            stmt = union(*(select(model.owner_id) for model in OWNED_TABLES))
            owners = sorted({row for row in s.scalars(stmt) if row})
            if owners:
                return owners
            keys = list(
                s.scalars(
                    select(Setting.key).where(
                        (Setting.key == 'ledger_version') | Setting.key.like('ledger:%')
                    )
                )
            )
            return sorted(
                {
                    'legacy' if k == 'ledger_version' else k[len('ledger:'):]
                    for k in keys
                    if k == 'ledger_version' or k[len('ledger:'):]
                }
            )
    finally:
        request_owner.reset(token)


def resolve_local_owner() -> str:
    explicit = configured_local_owner()
    if explicit is not None:
        return explicit
    owners = discover_ledger_owners()
    if not owners:
        return 'legacy'
    if len(owners) == 1:
        return owners[0]
    raise LocalOwnerError(
        f'检测到数据库存在 {len(owners)} 个独立的账本归属，无法自动判断默认账本。'
        '为保持数据隔离且不自动合并，请在 .env 中明确设置 LOCAL_OWNER=<对应owner_id> 后重启服务。'
    )


async def require_local_owner():
    try:
        owner = await run_in_threadpool(resolve_local_owner)
    except LocalOwnerError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    token = request_owner.set(owner)
    try:
        yield owner
    finally:
        request_owner.reset(token)


_throttle_lock = threading.Lock()
_throttle_buckets: dict[str, tuple[float, int]] = {}


def clock() -> float:
    return time.monotonic()


def throttle(key: str, limit: int, seconds: float) -> None:
    stamp = clock()
    with _throttle_lock:
        if len(_throttle_buckets) > 256:
            expired = [k for k, (started, _) in _throttle_buckets.items() if started + seconds <= stamp]
            for k in expired:
                _throttle_buckets.pop(k, None)
        started, count = _throttle_buckets.get(key, (0.0, 0))
        if not count or started + seconds <= stamp:
            _throttle_buckets[key] = (stamp, 1)
            return
        if count >= limit:
            raise HTTPException(429, '尝试次数较多，请稍后再试。')
        _throttle_buckets[key] = (started, count + 1)


def reset_throttles() -> None:
    with _throttle_lock:
        _throttle_buckets.clear()
