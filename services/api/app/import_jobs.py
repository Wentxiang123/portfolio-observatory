"""Bounded PostgreSQL-leased import job executor, legacy quote takeover & safe uncommitted batch cleanup (A1).

Guarantees:
- Preserves PostgreSQL `FOR UPDATE SKIP LOCKED` job leases, fencing tokens, idempotency,
  expired-lease recovery, and max-attempt retry (up to 3 attempts).
- Consistent lock ordering (`Job` -> `Batch`) across claim, retry, and delete to prevent deadlocks.
- Fully compatible with standalone `worker.py` AND `worker.PRIVATE` monkeypatch injection in tests.
- Dedicated independent quote-engine lease loop (`run_legacy_quote_takeover_loop`) actually runs
  `market.discover()` / `market.run_quote_once()` + heartbeat ONLY when `quote_engine_lease` is
  exclusively owned by this process; standalone `worker.py` uses the exact same lease mutex.
- `CALENDAR_AUTO_REFRESH=false` only disables calendar/quote loops — bounded import consumer still
  starts independently unless `IMPORT_AUTO_WORKER=false` or running under pytest (`PYTEST_CURRENT_TEST`).
- Safe uncommitted batch deletion performs file `unlink()` strictly AFTER DB commit succeeds
  (never loses originals on rollback), checks references across ALL owners globally, and refuses
  symlinks / Windows junctions / directory escapes.
"""
from __future__ import annotations

from datetime import datetime, timedelta
import logging
import os
from pathlib import Path
import stat
from threading import Event as ThreadEvent
import time
from typing import Any

from sqlalchemy import and_, delete, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from .adapters import parse_file
from .config import PRIVATE
from .db import Account, Audit, Batch, Event, Job, Session, Setting, now, request_owner, uid
from .domain import validate

log = logging.getLogger('uvicorn.error')

LEASE_DURATION_MIN = 5
MAX_JOB_ATTEMPTS = 3
DEFAULT_MAX_JOBS_PER_CYCLE = 5
DEFAULT_POLL_INTERVAL_SEC = 2.0
QUOTE_ENGINE_LEASE_KEY = 'quote_engine_lease'
QUOTE_ENGINE_LEASE_SEC = 45

_WAKE_EVENT = ThreadEvent()
_PROC_HOLDER_ID = f'api-{os.getpid()}-{uid()[:8]}'


def signal_import_job_ready() -> None:
    """Wake the bounded in-process import job consumer immediately after enqueue/retry."""
    _WAKE_EVENT.set()


def _is_reparse_or_symlink(path: Path) -> bool:
    if path.is_symlink() or os.path.islink(path):
        return True
    try:
        st = os.lstat(path)
    except OSError:
        return False
    attrs = getattr(st, 'st_file_attributes', 0)
    reparse_flag = getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0)
    return bool(reparse_flag and (attrs & reparse_flag))


def _resolve_safe_upload_path(storage_key: str, base_dir: Path) -> Path | None:
    """Validate `storage_key` does not escape `base_dir` and is not a symlink/junction."""
    sk = str(storage_key or '').strip()
    if not sk:
        return None
    rel = Path(sk)
    if rel.is_absolute() or '..' in rel.parts:
        return None
    if not base_dir.exists() or _is_reparse_or_symlink(base_dir):
        return None
    base_res = base_dir.resolve()
    raw_target = base_dir / rel
    if _is_reparse_or_symlink(raw_target):
        return None
    try:
        target_res = raw_target.resolve()
        target_res.relative_to(base_res)
    except ValueError:
        return None
    # Check every intermediate component between base_dir and target for reparse points
    cur = base_dir
    for part in rel.parts:
        cur = cur / part
        if cur.exists() and _is_reparse_or_symlink(cur):
            return None
    return target_res


def unlink_file_if_safe(storage_key: str, *, uploads_dir: Path | None = None) -> bool:
    """Delete an unreferenced upload file strictly post-commit with symlink/escape guards."""
    base_dir = uploads_dir or (PRIVATE / 'uploads')
    target = _resolve_safe_upload_path(storage_key, base_dir)
    if target is None or not target.is_file():
        return False
    try:
        target.unlink()
        return True
    except OSError:
        log.warning('Failed post-commit unlink for upload key %r', storage_key)
        return False


def claim_or_check_quote_engine_lease(
    holder: str | None = None,
    *,
    kind: str = 'api_live_engine',
    lease_sec: int = QUOTE_ENGINE_LEASE_SEC,
) -> bool:
    """Acquire or renew the shared PG lease for quote polling (strict single-owner mutex).

    Returns True ONLY if `holder` now exclusively owns the lease; False on conflict or DB error
    (callers MUST NOT poll upstream quotes when this returns False!).
    """
    my_holder = holder or _PROC_HOLDER_ID
    cur_now = now()
    new_until = (cur_now + timedelta(seconds=max(15, int(lease_sec)))).isoformat()
    try:
        with Session.begin() as s:
            s.execute(
                pg_insert(Setting)
                .values(key=QUOTE_ENGINE_LEASE_KEY, value={})
                .on_conflict_do_nothing(index_elements=[Setting.key])
            )
            row = s.scalar(select(Setting).where(Setting.key == QUOTE_ENGINE_LEASE_KEY).with_for_update())
            val = dict(row.value) if row and isinstance(row.value, dict) else {}
            cur_holder = str(val.get('holder') or '')
            until_raw = val.get('lease_until')
            until_dt = None
            if isinstance(until_raw, str) and until_raw:
                try:
                    until_dt = datetime.fromisoformat(until_raw)
                except ValueError:
                    until_dt = None
            if cur_holder in {'', my_holder} or until_dt is None or until_dt < cur_now:
                row.value = {
                    'holder': my_holder,
                    'pid': os.getpid(),
                    'kind': kind,
                    'lease_until': new_until,
                    'heartbeat': cur_now.isoformat(),
                }
                return True
            return False
    except Exception:
        return False


def release_quote_engine_lease(holder: str | None = None) -> None:
    """Release the PG quote-engine lease gracefully on shutdown if owned by `holder`."""
    my_holder = holder or _PROC_HOLDER_ID
    try:
        with Session.begin() as s:
            row = s.scalar(select(Setting).where(Setting.key == QUOTE_ENGINE_LEASE_KEY).with_for_update())
            if row and isinstance(row.value, dict) and str(row.value.get('holder') or '') == my_holder:
                row.value = {'holder': '', 'lease_until': None, 'released_at': now().isoformat()}
    except Exception:
        pass


def is_quote_engine_lease_held_by_other(my_holder: str | None = None) -> bool:
    """Read-only check whether another active holder currently owns `quote_engine_lease`."""
    caller = my_holder or f'worker-{os.getpid()}'
    cur_now = now()
    try:
        with Session() as s:
            row = s.get(Setting, QUOTE_ENGINE_LEASE_KEY)
            if not row or not isinstance(row.value, dict):
                return False
            holder = str(row.value.get('holder') or '')
            until_raw = row.value.get('lease_until')
            if not holder or holder == caller or not isinstance(until_raw, str):
                return False
            until_dt = datetime.fromisoformat(until_raw)
            return until_dt >= cur_now
    except Exception:
        return True  # Fail-closed: avoid duplicate polling if lease state is unreadable


def run_legacy_quote_takeover_loop(
    stop: ThreadEvent,
    *,
    holder: str | None = None,
    poll_interval_sec: float = 2.0,
    discover_interval_sec: float = 60.0,
    lease_renew_interval_sec: float = 12.0,
    discover_fn=None,
    quote_once_fn=None,
) -> None:
    """Dedicated lifecycle thread that actually takes over legacy `market.discover()` &
    `market.run_quote_once()` + heartbeat ONLY while exclusively holding `quote_engine_lease`.
    """
    my_holder = holder or _PROC_HOLDER_ID
    last_discover = 0.0
    last_renew = 0.0
    owns_lease = False
    try:
        while not stop.is_set():
            now_m = time.monotonic()
            if (not owns_lease) or (now_m - last_renew >= lease_renew_interval_sec):
                owns_lease = claim_or_check_quote_engine_lease(my_holder, kind='api_live_engine')
                last_renew = now_m
            if not owns_lease:
                stop.wait(5.0)
                continue
            try:
                if discover_fn is None or quote_once_fn is None:
                    from . import market as mkt
                    eff_discover = discover_fn or mkt.discover
                    eff_quote_once = quote_once_fn or mkt.run_quote_once
                else:
                    eff_discover = discover_fn
                    eff_quote_once = quote_once_fn
                if now_m - last_discover >= discover_interval_sec:
                    eff_discover()
                    last_discover = time.monotonic()
                eff_quote_once()
                with Session.begin() as s:
                    hb_val = {'heartbeat': now().isoformat(), 'holder': my_holder, 'kind': 'api_live_engine'}
                    s.execute(
                        pg_insert(Setting)
                        .values(key='quote_worker', value=hb_val)
                        .on_conflict_do_update(index_elements=[Setting.key], set_={'value': hb_val})
                    )
            except Exception as exc:
                log.warning('Legacy quote takeover tick retry: %s', type(exc).__name__)
                stop.wait(5.0)
                continue
            stop.wait(max(0.5, float(poll_interval_sec)))
    finally:
        release_quote_engine_lease(my_holder)


def _run_claimed_import_job(
    *,
    job_id: str,
    batch_id: str,
    token: str,
    path: Path,
    currency: str,
    platform: str,
    effective_parse,
) -> bool:
    """Execute parse + row validation + fenced status writeback for an already-claimed import job."""
    try:
        try:
            payload = effective_parse(path, currency, platform=platform)
        except TypeError:
            payload = effective_parse(path, currency)
        from .statement_detector import infer_row_tz_state
        issues = list(payload.get('issues') or [])
        validated_rows = []
        explicit_count = 0
        naive_count = 0
        for i, r in enumerate(payload.get('rows') or []):
            orig_ev = dict(r.get('evidence')) if isinstance(r.get('evidence'), dict) else {}
            raw_oa, has_exp, raw_local = infer_row_tz_state(r, orig_ev)
            orig_ev['raw_occurred_at'] = raw_oa
            orig_ev['has_explicit_tz'] = has_exp
            if has_exp:
                orig_ev.pop('raw_local_dt', None)
                explicit_count += 1
            else:
                if raw_local:
                    orig_ev['raw_local_dt'] = raw_local
                naive_count += 1
            r_in = {**r, 'evidence': orig_ev}
            try:
                vrow = validate(r_in, currency)
                merged_ev = dict(vrow.get('evidence') or {})
                merged_ev['raw_occurred_at'] = raw_oa
                merged_ev['has_explicit_tz'] = has_exp
                if has_exp:
                    merged_ev.pop('raw_local_dt', None)
                elif raw_local:
                    merged_ev['raw_local_dt'] = raw_local
                vrow['evidence'] = merged_ev
                validated_rows.append(vrow)
            except (ValueError, TypeError) as e:
                issues.append({'row': i + 1, 'error': str(e)})
                validated_rows.append(r_in)
        payload = {**payload, 'rows': validated_rows, 'issues': issues}
        # Populate timezone detection metadata for generic CSV/XLSX files when not already provided by a dedicated parser
        ss = dict(payload.get('statement_summary')) if isinstance(payload.get('statement_summary'), dict) else {}
        if 'timezone_detection' not in ss and (explicit_count or naive_count):
            if naive_count == 0 and explicit_count > 0:
                ss['timezone_detection'] = {
                    'offset': None,
                    'iana': None,
                    'confidence': 'high',
                    'source': 'explicit_row_tz',
                    'auto_confirm': True,
                    'reasons': [f'全部 {explicit_count} 条记录已含显式时区（Z 或 ±HH:MM），绝不被默认偏移改写。'],
                    'dst_issues': [],
                }
                payload.setdefault('requires_timezone_confirm', False)
                payload.setdefault('timezone_confirmed', True)
            elif explicit_count > 0 and naive_count > 0:
                ss['timezone_detection'] = {
                    'offset': None,
                    'iana': None,
                    'confidence': 'unknown',
                    'source': 'mixed',
                    'auto_confirm': False,
                    'reasons': [f'{explicit_count} 条含显式时区（保持不变），{naive_count} 条缺少时区需人工指定 IANA 时区。'],
                    'dst_issues': [],
                }
                payload['requires_timezone_confirm'] = True
                payload['timezone_confirmed'] = False
            else:
                ss['timezone_detection'] = {
                    'offset': None,
                    'iana': None,
                    'confidence': 'unknown',
                    'source': 'none',
                    'auto_confirm': False,
                    'reasons': [f'{naive_count} 条记录缺少显式时区，禁止静默猜测，请主动指定 IANA 时区并确认。'],
                    'dst_issues': [],
                }
                payload['requires_timezone_confirm'] = True
                payload['timezone_confirmed'] = False
            payload['statement_summary'] = ss
        status = 'review'
    except Exception as e:
        payload = {
            'rows': [],
            'notes': [
                f'解析未完成：{type(e).__name__}: {e}'
                if isinstance(e, ValueError)
                else f'解析未完成：{type(e).__name__}。请检查文件内容，或使用标准模板。'
            ],
            'issues': [],
        }
        status = 'failed'

    with Session.begin() as s:
        job = s.scalar(select(Job).where(Job.id == job_id).with_for_update())
        if job and job.token == token:
            batch = s.scalar(select(Batch).where(Batch.id == batch_id).with_for_update())
            if batch is not None and batch.status != 'committed':
                batch.payload = payload
                batch.status = status
            job.status = 'done' if status == 'review' else 'failed'
            job.lease_until = None
            from . import v3_relational as _v3r
            err_sum = '' if status == 'review' else '；'.join(str(x) for x in (payload.get('notes') or []))[:500]
            _v3r.sync_job_run_v3(s, job, error_summary=err_sum)
    return True


def _claim_import_job(
    *,
    batch_id_filter: str | None = None,
    private_dir: Path | None = None,
) -> tuple[bool, dict[str, Any] | None]:
    """Claim one queued/expired-lease job with strict `Job -> Batch` lock order.

    Returns `(handled_without_parse, claimed_ctx)`:
    - `(False, None)` if no claimable job exists.
    - `(True, None)` if job was already finalized (missing batch / committed / max attempts).
    - `(False, ctx)` if job is claimed and ready for `_run_claimed_import_job`.
    """
    base_private = private_dir if private_dir is not None else PRIVATE
    with Session.begin() as s:
        stmt = select(Job).where(
            or_(Job.status == 'queued', and_(Job.status == 'running', Job.lease_until < now()))
        )
        if batch_id_filter is not None:
            stmt = stmt.where(Job.batch_id == batch_id_filter)
        job = s.scalar(stmt.with_for_update(skip_locked=True).limit(1))
        if not job:
            return False, None
        batch = s.scalar(select(Batch).where(Batch.id == job.batch_id).with_for_update())
        if batch is None:
            job.status = 'failed'
            job.token = None
            job.lease_until = None
            from . import v3_relational as _v3r
            _v3r.sync_job_run_v3(s, job, error_summary='batch_missing')
            return True, None
        if batch.status == 'committed':
            job.status = 'done'
            job.token = None
            job.lease_until = None
            from . import v3_relational as _v3r
            _v3r.sync_job_run_v3(s, job)
            return True, None
        if job.attempts >= MAX_JOB_ATTEMPTS:
            job.status = 'failed'
            job.token = None
            job.lease_until = None
            batch.status = 'failed'
            batch.payload = {
                'rows': [],
                'notes': ['解析连续失败（已达最大重试次数 3 次），请重试或转换为标准CSV。'],
                'issues': [],
            }
            from . import v3_relational as _v3r
            _v3r.sync_job_run_v3(s, job, error_summary='max_attempts_exceeded')
            return True, None
        token = uid()
        job.token = token
        job.status = 'running'
        job.lease_until = now() + timedelta(minutes=LEASE_DURATION_MIN)
        job.attempts += 1
        batch.status = 'parsing'
        acct = s.get(Account, batch.account_id)
        ctx = {
            'job_id': job.id,
            'batch_id': batch.id,
            'token': token,
            'currency': acct.currency if acct else 'USD',
            'platform': acct.platform if acct else '',
            'path': base_private / 'uploads' / batch.storage_key,
        }
        return False, ctx


def run_import_job_once(*, parser_fn=None, private_dir: Path | None = None) -> bool:
    """Claim and process a single queued or lease-expired import job.

    Lock order: `Job` (FOR UPDATE SKIP LOCKED) -> `Batch`.
    """
    effective_parse = parser_fn or parse_file
    handled, ctx = _claim_import_job(private_dir=private_dir)
    if handled:
        return True
    if ctx is None:
        return False
    return _run_claimed_import_job(effective_parse=effective_parse, **ctx)


def run_import_job_for_batch(
    batch_id: str,
    *,
    parser_fn=None,
    private_dir: Path | None = None,
) -> bool:
    """Synchronously claim and process the queued import job for a specific `batch_id`.

    Uses the exact same `Job -> Batch` lease & fencing-token contract as `run_import_job_once`,
    so it stays 100% race-safe with the background consumer thread.
    """
    effective_parse = parser_fn or parse_file
    handled, ctx = _claim_import_job(batch_id_filter=batch_id, private_dir=private_dir)
    if handled:
        return True
    if ctx is None:
        return False
    return _run_claimed_import_job(effective_parse=effective_parse, **ctx)


def run_import_jobs_bounded(
    *,
    max_jobs: int = DEFAULT_MAX_JOBS_PER_CYCLE,
    parser_fn=None,
    private_dir: Path | None = None,
) -> int:
    """Process at most `max_jobs` pending/expired jobs in one bounded pass."""
    processed = 0
    limit = max(1, int(max_jobs))
    while processed < limit:
        did = run_import_job_once(parser_fn=parser_fn, private_dir=private_dir)
        if not did:
            break
        processed += 1
    return processed


def run_import_loop(
    stop: ThreadEvent,
    *,
    poll_interval_sec: float = DEFAULT_POLL_INTERVAL_SEC,
    max_jobs_per_cycle: int = DEFAULT_MAX_JOBS_PER_CYCLE,
) -> None:
    """Dedicated bounded import job consumer loop (decoupled from quote lease renewal!)."""
    while not stop.is_set():
        try:
            count = run_import_jobs_bounded(max_jobs=max_jobs_per_cycle)
            if count >= max_jobs_per_cycle:
                stop.wait(0.05)
                continue
        except Exception:
            log.exception('Bounded import job consumer failed; backing off briefly.')
            stop.wait(5.0)
            continue
        _WAKE_EVENT.wait(timeout=max(0.2, float(poll_interval_sec)))
        _WAKE_EVENT.clear()


def _lock_jobs_then_batch(session, batch_id: str) -> tuple[list[Job], Batch | None]:
    """Consistent lock order (`Job` -> `Batch`) matching `run_import_job_once` to prevent deadlocks."""
    jobs = list(
        session.scalars(
            select(Job).where(Job.batch_id == batch_id).order_by(Job.id).with_for_update()
        )
    )
    batch = session.scalar(select(Batch).where(Batch.id == batch_id).with_for_update())
    return jobs, batch


def retry_failed_batch(session, batch_or_id: Batch | str) -> Job:
    """Reset a failed/stale batch back to `queued` and enqueue a fresh PostgreSQL Job idempotently."""
    bid = batch_or_id.id if isinstance(batch_or_id, Batch) else str(batch_or_id)
    jobs, batch = _lock_jobs_then_batch(session, bid)
    if batch is None:
        raise ValueError('批次不存在。')
    if batch.status == 'committed':
        raise ValueError('已入账批次禁止重新解析。')
    if batch.status == 'retracted':
        raise ValueError('已撤销批次禁止重新解析。')
    cur_now = now()
    for j in jobs:
        if j.status == 'queued' or (j.status == 'running' and j.lease_until is not None and j.lease_until >= cur_now):
            return j
    batch.status = 'queued'
    batch.payload = {}
    job = Job(batch_id=batch.id, status='queued', attempts=0, token=None, lease_until=None)
    session.add(job)
    session.add(Audit(action='retry_batch', target=batch.id, details={'status': 'queued'}))
    return job


def safe_delete_uncommitted_batch(
    session,
    batch_or_id: Batch | str,
    *,
    uploads_dir: Path | None = None,
) -> dict[str, Any]:
    """Prepare safe DB deletion of an uncommitted batch WITHOUT unlinking files before commit!

    Caller MUST invoke `finalize_deleted_batch_file(result, uploads_dir=...)` strictly AFTER
    the database transaction commits successfully (so any rollback preserves original files!).
    Lock order: `Job` -> `Batch` (consistent with `run_import_job_once` and `retry_failed_batch`).
    Cross-owner dedup check temporarily resets `request_owner` ContextVar so shared `storage_key`
    references owned by ANY user prevent premature deletion.
    """
    bid = batch_or_id.id if isinstance(batch_or_id, Batch) else str(batch_or_id)
    jobs, batch = _lock_jobs_then_batch(session, bid)
    if batch is None:
        raise ValueError('批次不存在。')
    if batch.status in {'committed', 'retracted'}:
        raise ValueError(f'仅允许清理未入账批次（当前状态: {batch.status}），已入账或已撤销批次不可删除。')

    # Cross-owner check for Events referencing this batch
    owner_tok = request_owner.set(None)
    try:
        has_events = session.scalar(select(Event.id).where(Event.batch_id == bid).limit(1))
    finally:
        request_owner.reset(owner_tok)
    if has_events is not None:
        raise ValueError('该批次已关联交易事件记录，为保障账本审计完整性，禁止删除。')

    cur_now = now()
    for j in jobs:
        if j.status == 'running' and j.lease_until is not None and j.lease_until >= cur_now:
            raise ValueError('该批次正在解析中（租约有效），请等待完成或租约超时后再清理。')

    storage_key = str(batch.storage_key or '').strip()
    filename = batch.filename
    prev_status = batch.status
    session.execute(delete(Job).where(Job.batch_id == bid))
    session.delete(batch)
    session.flush()

    # Check global cross-owner references for `storage_key` AFTER deleting this batch
    unlink_candidate: str | None = None
    if storage_key:
        owner_tok = request_owner.set(None)
        try:
            other_ref = session.scalar(
                select(Batch.id).where(Batch.storage_key == storage_key, Batch.id != bid).limit(1)
            )
        finally:
            request_owner.reset(owner_tok)
        if other_ref is None:
            base_dir = uploads_dir or (PRIVATE / 'uploads')
            if _resolve_safe_upload_path(storage_key, base_dir) is not None:
                unlink_candidate = storage_key

    session.add(Audit(
        action='delete_batch',
        target=bid,
        details={
            'filename': filename,
            'previous_status': prev_status,
            'storage_key_pending_unlink': unlink_candidate is not None,
        },
    ))
    return {
        'ok': True,
        'deleted_batch_id': bid,
        'pending_unlink_storage_key': unlink_candidate,
        'removed_file': False,
    }


def finalize_deleted_batch_file(result: dict[str, Any], *, uploads_dir: Path | None = None) -> dict[str, Any]:
    """Perform physical file deletion STRICTLY after DB commit has succeeded."""
    sk = result.pop('pending_unlink_storage_key', None)
    if sk:
        result['removed_file'] = unlink_file_if_safe(str(sk), uploads_dir=uploads_dir)
    else:
        result['removed_file'] = False
    return result
