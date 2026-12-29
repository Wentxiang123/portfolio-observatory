"""H5 owner-isolated background research job queue, fenced consumer, and historical FX refresh handler.

Design guarantees:
- Independent from `db.Job` (import batches), `job_runs`, and `calendar_job.run_calendar_job`.
- Strict owner isolation (`owner_id`) and deduplication by `owner + kind + canonical_scope + input_version`.
- Short-transaction claim (`FOR UPDATE SKIP LOCKED`), DB connection released during network/compute
  with `request_owner` restored to the job owner, and short-transaction fenced commit locking both
  `research_jobs` and the owner's ledger `settings` row before re-checking `clock()`, `lease_token`,
  `lease_until`, `cancel_requested`, and `ledger_version` (including `None -> int` transitions).
- Per-day checkpointing with bounded lease renewal so large chunks never outlive leases, plus
  immediate stop/cancel short-circuiting so shutdown or cancellation never continues batch networking.
- Real `Retry-After` preservation on HTTP 429 (never truncated early), bounded backoff on timeouts,
  source halt on upstream format change (preserving prior valid data), and partial success.
- Old-DB startup guard: never runs DDL on import or startup; degrades cleanly when table 0007
  is not migrated yet.
- Exposed only via explicit user-triggered `local_access` endpoints; NEVER registered as model tools.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
import hashlib
import logging
import os
import re
from threading import Event as ThreadEvent
from typing import Any, Callable, Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import and_, or_, select
from sqlalchemy.exc import IntegrityError, ProgrammingError

from . import fx
from .db import ResearchJob, Session, Setting, now, request_owner, uid
from .local_mode import throttle
from .outbound_http import OutboundHttpError
from .research_profiles import require_active_owner

log = logging.getLogger('uvicorn.error')

KIND_FX_HISTORY_REFRESH = 'fx_history_refresh'
KIND_ANALYTICS_BACKFILL = 'analytics_backfill'
KIND_SEC_FILINGS_REFRESH = 'sec_filings_refresh'
SUPPORTED_JOB_KINDS: frozenset[str] = frozenset({
    KIND_FX_HISTORY_REFRESH,
    KIND_ANALYTICS_BACKFILL,
    KIND_SEC_FILINGS_REFRESH,
})

ACTIVE_STATUSES: frozenset[str] = frozenset({'queued', 'running'})
TERMINAL_STATUSES: frozenset[str] = frozenset({'succeeded', 'partial', 'failed', 'cancelled'})

STRICT_ISO_DATE_RE = re.compile(r'^\d{4}-\d{2}-\d{2}$')
_URL_RE = re.compile(r'https?://\S+', re.IGNORECASE)

DEFAULT_LEASE_SEC = 120
DEFAULT_MAX_ATTEMPTS = 3
DEFAULT_POLL_INTERVAL_SEC = 2.0
DEFAULT_MAX_JOBS_PER_CYCLE = 3
DEFAULT_BACKOFF_BASE_SEC = 2.0
MAX_BACKOFF_SEC = 300.0
MAX_FX_RANGE_DAYS = 366
DEFAULT_FX_CHUNK_DAYS = 7

_RESEARCH_WAKE_EVENT = ThreadEvent()
_PROC_HOLDER_ID = f'research-api-{os.getpid()}-{uid()[:8]}'
_MISSING_TABLE_WARNED = False

router = APIRouter(prefix='/api/research/jobs', tags=['research-jobs'])


def signal_research_job_ready() -> None:
    """Wake the single in-process research job consumer immediately."""
    _RESEARCH_WAKE_EVENT.set()


def _sanitize_error_message(msg: str | None) -> str | None:
    if not msg:
        return None
    cleaned = _URL_RE.sub('[url-redacted]', str(msg))
    cleaned = ''.join(ch if ord(ch) >= 32 else ' ' for ch in cleaned).strip()
    return cleaned[:300] if cleaned else None


def _is_undefined_table_error(exc: BaseException) -> bool:
    orig = getattr(exc, 'orig', None)
    if orig is not None and type(orig).__name__ == 'UndefinedTable':
        return True
    msg = str(exc).lower()
    return ('undefinedtable' in msg or 'does not exist' in msg) and 'research_jobs' in msg


def research_jobs_table_available() -> bool:
    """Read-only check whether `research_jobs` table exists (never runs DDL)."""
    owner_tok = request_owner.set(None)
    try:
        with Session() as s:
            s.execute(select(ResearchJob.id).limit(1))
        return True
    except ProgrammingError as exc:
        if _is_undefined_table_error(exc):
            return False
        raise
    finally:
        request_owner.reset(owner_tok)


def _ledger_setting_key_for_owner(owner_id: str) -> str:
    return 'ledger_version' if owner_id in {None, '', 'legacy'} else f'ledger:{owner_id}'


def _read_owner_ledger_version(session, owner_id: str, *, lock: bool = False) -> int | None:
    """Read owner's ledger version (optionally locking the existing Setting row; never inserts)."""
    stmt = select(Setting).where(Setting.key == _ledger_setting_key_for_owner(owner_id))
    if lock:
        stmt = stmt.with_for_update()
    row = session.scalar(stmt)
    if row is None or not isinstance(row.value, dict) or 'n' not in row.value:
        return None
    try:
        return int(row.value['n'])
    except (TypeError, ValueError):
        return None


def compute_dedup_key(owner_id: str, kind: str, scope_key: str, input_version: str) -> str:
    raw = f'{owner_id}|{kind}|{scope_key}|{input_version}'
    return hashlib.sha256(raw.encode('utf-8')).hexdigest()


def _parse_strict_iso_date(raw: Any) -> date:
    if not isinstance(raw, str) or not STRICT_ISO_DATE_RE.fullmatch(raw):
        raise ValueError('日期格式无效，请严格使用 YYYY-MM-DD。')
    try:
        return date.fromisoformat(raw)
    except ValueError:
        raise ValueError('日期无效，请使用合法的 YYYY-MM-DD 日期。') from None


def normalize_fx_history_scope(
    date_from: str,
    date_to: str,
    *,
    chunk_days: int = DEFAULT_FX_CHUNK_DAYS,
    force: bool = False,
    today_bj: date | None = None,
) -> tuple[str, dict[str, Any], dict[str, Any]]:
    """Validate and normalize historical FX refresh scope and build initial progress cursor."""
    start = _parse_strict_iso_date(date_from)
    end = _parse_strict_iso_date(date_to)

    if start > end:
        raise ValueError('起始日期不能晚于结束日期。')

    eff_today = today_bj or now().astimezone(fx.BJ_TZ).date()
    if end > eff_today:
        raise ValueError('历史汇率刷新不支持未来日期。')

    total_days = (end - start).days + 1
    if total_days > MAX_FX_RANGE_DAYS:
        raise ValueError(f'单次历史汇率刷新最多支持 {MAX_FX_RANGE_DAYS} 天。')

    c_days = int(chunk_days)
    if c_days < 1 or c_days > 31:
        raise ValueError('分片天数必须在 1 到 31 之间。')

    total_chunks = (total_days + c_days - 1) // c_days
    scope_key = f'{start.isoformat()}..{end.isoformat()}'
    scope_payload = {
        'from': start.isoformat(),
        'to': end.isoformat(),
        'chunk_days': c_days,
        'force': bool(force),
    }
    initial_cursor = {
        'next_date': start.isoformat(),
        'total_days': total_days,
        'completed_days': 0,
        'skipped_days': 0,
        'failed_days': 0,
        'chunks_done': 0,
        'total_chunks': total_chunks,
    }
    return scope_key, scope_payload, initial_cursor


def _serialize_job(job: ResearchJob, *, deduplicated: bool = False) -> dict[str, Any]:
    return {
        'id': job.id,
        'kind': job.kind,
        'status': job.status,
        'deduplicated': bool(deduplicated),
        'scope_key': job.scope_key,
        'scope': dict(job.scope_payload or {}),
        'input_version': job.input_version,
        'cursor': dict(job.cursor or {}),
        'result_summary': dict(job.result_summary or {}),
        'attempts': int(job.attempts),
        'max_attempts': int(job.max_attempts),
        'cancel_requested': bool(job.cancel_requested),
        'next_run_at': job.next_run_at.isoformat() if job.next_run_at else None,
        'error_code': job.error_code,
        'error_message': job.error_message,
        'created_at': job.created_at.isoformat() if job.created_at else None,
        'started_at': job.started_at.isoformat() if job.started_at else None,
        'finished_at': job.finished_at.isoformat() if job.finished_at else None,
        'updated_at': job.updated_at.isoformat() if job.updated_at else None,
    }


def enqueue_research_job(
    owner_id: str,
    kind: str,
    scope_key: str,
    scope_payload: dict[str, Any],
    *,
    input_version: str | None = None,
    force: bool = False,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    initial_cursor: dict[str, Any] | None = None,
    confirmed_input_version: str | None = None,
    confirmed_target_evidence_version: str | None = None,
    confirmation_token: str | None = None,
    clock: Callable[[], datetime] = now,
) -> tuple[ResearchJob, bool]:
    """Enqueue a research job with `owner + kind + canonical_scope + input_version` deduplication."""
    if kind not in SUPPORTED_JOB_KINDS:
        raise ValueError(f'不支持的研究任务类型：{kind}')
    eff_max_attempts = max(1, min(10, int(max_attempts)))
    cur_now = clock()

    owner_tok = request_owner.set(owner_id)
    try:
        with Session.begin() as s:
            eff_scope_key = scope_key
            eff_scope_payload = dict(scope_payload)
            eff_cursor = dict(initial_cursor or {})
            if kind == KIND_ANALYTICS_BACKFILL:
                from .analytics.backfill import (
                    acquire_owner_input_lock,
                    compute_owner_input_version,
                    compute_target_evidence_version,
                    verify_backfill_confirmation_token,
                )

                acquire_owner_input_lock(s, owner_id)
                cur_lv = _read_owner_ledger_version(s, owner_id)
                cur_iv, _bf_lv, _bf_mr = compute_owner_input_version(s, owner_id)
                allow_fine = bool(eff_scope_payload.get('allow_overwrite_invalidated_fine', False))
                fetch_prices = bool(eff_scope_payload.get('fetch_prices', True))
                eff_force = bool(eff_scope_payload.get('force', force))
                c_iv = str(confirmed_input_version or '').strip()
                c_tev = str(confirmed_target_evidence_version or '').strip()
                c_tok = str(confirmation_token or '').strip()
                has_any_confirm = bool(c_iv or c_tev or c_tok)
                has_all_confirm = bool(c_iv and c_tev and c_tok)

                if allow_fine and not has_all_confirm:
                    raise HTTPException(
                        status_code=422,
                        detail='允许覆盖失效精细日结时，必须携带用户确认试算的 confirmed_input_version、confirmed_target_evidence_version 与 confirmation_token。',
                    )
                if has_any_confirm and not has_all_confirm:
                    raise HTTPException(
                        status_code=422,
                        detail='确认凭据不完整，请同时提供 confirmed_input_version、confirmed_target_evidence_version 与 confirmation_token。',
                    )
                if has_all_confirm:
                    b_cur = str(eff_scope_payload['currency']).strip().upper()
                    b_from = date.fromisoformat(str(eff_scope_payload['from']))
                    b_to = date.fromisoformat(str(eff_scope_payload['to']))
                    if not verify_backfill_confirmation_token(
                        c_tok,
                        owner=owner_id,
                        currency=b_cur,
                        date_from=b_from,
                        date_to=b_to,
                        input_version=c_iv,
                        target_evidence_version=c_tev,
                        force=eff_force,
                        allow_overwrite_invalidated_fine=allow_fine,
                        fetch_prices=fetch_prices,
                    ):
                        raise HTTPException(
                            status_code=409,
                            detail='试算确认凭据无效或与当前币种、起止日期、强制重跑、覆盖策略或联网选项不匹配（若服务已重启请重新试算）。',
                        )
                    if c_iv != cur_iv:
                        raise HTTPException(
                            status_code=409,
                            detail='账本、手填持仓或计算版本已变更，试算结果已过期，请重新试算后再确认。',
                        )
                    cur_tev = compute_target_evidence_version(s, owner_id, b_cur, b_from, b_to)
                    if c_tev != cur_tev:
                        raise HTTPException(
                            status_code=409,
                            detail='目标日结记录、标的映射、重算标记或历史价格证据已变更，试算结果已过期，请重新试算后再确认。',
                        )
                    eff_scope_payload['expected_target_evidence_version'] = c_tev
                    eff_scope_payload['confirmation_token'] = c_tok
                    eff_cursor['expected_target_evidence_version'] = c_tev
                    eff_scope_key = f'{eff_scope_key}|force={1 if eff_force else 0}|tev={c_tev}'
                # Step 08.1: bind scope mapping_digest on every backfill job for reclaim & pre-write verification
                from .analytics.backfill import compute_scope_mapping_digest_for_range as _calc_map_dig
                b_cur_m = str(eff_scope_payload['currency']).strip().upper()
                b_from_m = date.fromisoformat(str(eff_scope_payload['from']))
                b_to_m = date.fromisoformat(str(eff_scope_payload['to']))
                cur_map_dig = _calc_map_dig(s, owner_id, b_cur_m, b_to_m, date_from=b_from_m)
                eff_scope_payload['expected_mapping_digest'] = cur_map_dig
                eff_scope_key = f'{eff_scope_key}|map={cur_map_dig}'
                if input_version is not None and str(input_version).strip():
                    eff_input_version = str(input_version).strip()
                else:
                    eff_input_version = cur_iv
            else:
                cur_lv = _read_owner_ledger_version(s, owner_id)
                if input_version is not None and str(input_version).strip():
                    eff_input_version = str(input_version).strip()
                else:
                    eff_input_version = f'ledger:{cur_lv}' if cur_lv is not None else 'ledger:none'
            if len(eff_input_version) > 80:
                raise ValueError('输入版本标识长度不能超过 80。')
            dedup_key = compute_dedup_key(owner_id, kind, eff_scope_key, eff_input_version)

            active_job = s.scalar(
                select(ResearchJob)
                .where(
                    ResearchJob.owner_id == owner_id,
                    ResearchJob.dedup_key == dedup_key,
                    ResearchJob.status.in_(tuple(ACTIVE_STATUSES)),
                )
                .order_by(ResearchJob.created_at.desc())
                .limit(1)
            )
            if active_job is not None:
                return active_job, True

            if not force:
                if kind == KIND_ANALYTICS_BACKFILL and has_all_confirm:
                    # For confirmed backfill jobs, deduplicate succeeded jobs strictly by their
                    # post-completion `cursor.expected_target_evidence_version` (never initial dedup_key)
                    # with exact SQL filtering on owner, input_version, scope+policy prefix, and final tev.
                    scope_policy_prefix = f'{scope_key}|force={1 if eff_force else 0}|tev='
                    done_job = s.scalar(
                        select(ResearchJob)
                        .where(
                            ResearchJob.owner_id == owner_id,
                            ResearchJob.kind == KIND_ANALYTICS_BACKFILL,
                            ResearchJob.input_version == eff_input_version,
                            ResearchJob.status == 'succeeded',
                            ResearchJob.scope_key.startswith(scope_policy_prefix, autoescape=True),
                            ResearchJob.cursor['expected_target_evidence_version'].as_string() == c_tev,
                        )
                        .order_by(ResearchJob.created_at.desc())
                        .limit(1)
                    )
                    if done_job is not None:
                        return done_job, True
                else:
                    done_job = s.scalar(
                        select(ResearchJob)
                        .where(
                            ResearchJob.owner_id == owner_id,
                            ResearchJob.dedup_key == dedup_key,
                            ResearchJob.status == 'succeeded',
                        )
                        .order_by(ResearchJob.created_at.desc())
                        .limit(1)
                    )
                    if done_job is not None:
                        return done_job, True

            new_job = ResearchJob(
                owner_id=owner_id,
                kind=kind,
                scope_key=eff_scope_key,
                scope_payload=eff_scope_payload,
                input_version=eff_input_version,
                dedup_key=dedup_key,
                status='queued',
                cursor=eff_cursor,
                result_summary={},
                lease_token=None,
                lease_owner=None,
                lease_until=None,
                next_run_at=cur_now,
                attempts=0,
                max_attempts=eff_max_attempts,
                ledger_version=cur_lv,
                cancel_requested=False,
                error_code=None,
                error_message=None,
                created_at=cur_now,
                started_at=None,
                finished_at=None,
                updated_at=cur_now,
            )
            try:
                with s.begin_nested():
                    s.add(new_job)
                    s.flush()
            except IntegrityError:
                winner = s.scalar(
                    select(ResearchJob)
                    .where(
                        ResearchJob.owner_id == owner_id,
                        ResearchJob.dedup_key == dedup_key,
                        ResearchJob.status.in_(tuple(ACTIVE_STATUSES)),
                    )
                    .order_by(ResearchJob.created_at.desc())
                    .limit(1)
                )
                if winner is not None:
                    return winner, True
                raise
            return new_job, False
    finally:
        request_owner.reset(owner_tok)


def normalize_analytics_backfill_scope(
    currency: str,
    date_from: str,
    date_to: str,
    *,
    chunk_days: int = 31,
    force: bool = False,
    allow_overwrite_invalidated_fine: bool = False,
    fetch_prices: bool = True,
    today_bj: date | None = None,
) -> tuple[str, dict[str, Any], dict[str, Any]]:
    """Validate and normalize A2 daily-close historical backfill scope."""
    cur = str(currency or '').strip().upper()
    if not re.fullmatch(r'^[A-Z]{2,10}$', cur):
        raise ValueError('币种格式无效，仅允许 2–10 位大写字母（如 USD、CNY）。')
    start = _parse_strict_iso_date(date_from)
    end = _parse_strict_iso_date(date_to)
    if start > end:
        raise ValueError('起始日期不能晚于结束日期。')
    eff_today = today_bj or now().astimezone(fx.BJ_TZ).date()
    if end > eff_today:
        raise ValueError('历史日线回填不支持未来日期。')
    total_days = (end - start).days + 1
    if total_days > MAX_FX_RANGE_DAYS:
        raise ValueError(f'单次历史日线回填最多支持 {MAX_FX_RANGE_DAYS} 天。')
    c_days = int(chunk_days)
    if c_days < 1 or c_days > 31:
        raise ValueError('分片天数必须在 1 到 31 之间。')
    total_chunks = (total_days + c_days - 1) // c_days
    scope_parts = [f'{cur}:{start.isoformat()}..{end.isoformat()}']
    if allow_overwrite_invalidated_fine:
        scope_parts.append('overwrite_fine=1')
    scope_parts.append(f'fetch_prices={1 if fetch_prices else 0}')
    scope_key = '|'.join(scope_parts)
    scope_payload = {
        'currency': cur,
        'from': start.isoformat(),
        'to': end.isoformat(),
        'chunk_days': c_days,
        'force': bool(force),
        'allow_overwrite_invalidated_fine': bool(allow_overwrite_invalidated_fine),
        'fetch_prices': bool(fetch_prices),
    }
    initial_cursor = {
        'next_date': start.isoformat(),
        'total_days': total_days,
        'completed_days': 0,
        'skipped_days': 0,
        'protected_fine_days': 0,
        'failed_days': 0,
        'chunks_done': 0,
        'total_chunks': total_chunks,
    }
    return scope_key, scope_payload, initial_cursor


def enqueue_analytics_backfill_job(
    owner_id: str,
    *,
    currency: str,
    date_from: str,
    date_to: str,
    chunk_days: int = 31,
    force: bool = False,
    allow_overwrite_invalidated_fine: bool = False,
    fetch_prices: bool = True,
    input_version: str | None = None,
    confirmed_input_version: str | None = None,
    confirmed_target_evidence_version: str | None = None,
    confirmation_token: str | None = None,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    today_bj: date | None = None,
    clock: Callable[[], datetime] = now,
) -> tuple[ResearchJob, bool]:
    """Validate and enqueue/deduplicate an A2 `analytics_backfill` job."""
    scope_key, scope_payload, initial_cursor = normalize_analytics_backfill_scope(
        currency,
        date_from,
        date_to,
        chunk_days=chunk_days,
        force=force,
        allow_overwrite_invalidated_fine=allow_overwrite_invalidated_fine,
        fetch_prices=fetch_prices,
        today_bj=today_bj,
    )
    job, deduplicated = enqueue_research_job(
        owner_id,
        KIND_ANALYTICS_BACKFILL,
        scope_key,
        scope_payload,
        input_version=input_version,
        force=force,
        max_attempts=max_attempts,
        initial_cursor=initial_cursor,
        confirmed_input_version=confirmed_input_version,
        confirmed_target_evidence_version=confirmed_target_evidence_version,
        confirmation_token=confirmation_token,
        clock=clock,
    )
    if not deduplicated:
        signal_research_job_ready()
    return job, deduplicated


def normalize_sec_filings_scope(
    profile_id: str,
    cik: str,
    *,
    entity_kind: str = 'issuer',
    entity_name: str = '',
    lookback_days: int = 90,
    overlap_days: int = 7,
    force: bool = True,
    binding_version: int | None = None,
) -> tuple[str, dict[str, Any], dict[str, Any]]:
    """Validate and normalize N2 SEC EDGAR filings refresh scope."""
    from .sec_client import MAX_SEC_LOOKBACK_DAYS, normalize_cik

    pid = str(profile_id or '').strip()
    if not pid:
        raise ValueError('缺少研究档案编号。')
    cik10 = normalize_cik(cik)
    lb = int(lookback_days)
    if lb < 1 or lb > MAX_SEC_LOOKBACK_DAYS:
        raise ValueError(f'SEC 回溯天数必须在 1 到 {MAX_SEC_LOOKBACK_DAYS} 之间。')
    ov = int(overlap_days)
    if ov < 0 or ov > 30:
        raise ValueError('重叠回扫天数必须在 0 到 30 之间。')
    bv_suffix = f':bv{int(binding_version)}' if binding_version is not None else ''
    scope_key = f'sec:{pid}:{cik10}{bv_suffix}:lb{lb}:ov{ov}'
    scope_payload: dict[str, Any] = {
        'profile_id': pid,
        'cik': cik10,
        'entity_kind': str(entity_kind or 'issuer'),
        'entity_name': str(entity_name or '')[:160],
        'lookback_days': lb,
        'overlap_days': ov,
        'force': bool(force),
    }
    if binding_version is not None:
        scope_payload['binding_version'] = int(binding_version)
    initial_cursor = {
        'total_days': lb,
        'completed_days': 0,
        'skipped_days': 0,
        'failed_days': 0,
        'chunks_done': 0,
        'total_chunks': 1,
    }
    return scope_key, scope_payload, initial_cursor


def _verify_sec_binding_current(
    session,
    owner_id: str,
    profile_id: str,
    expected_cik: str,
    expected_binding_version: int | None,
    *,
    lock: bool = False,
) -> tuple[bool, Any]:
    """Fence check verifying that profile still owns the exact confirmed SEC CIK and binding_version."""
    from .db import ResearchProfile
    from .research_profiles import get_profile_sec_binding, get_profile_sec_binding_version

    stmt = select(ResearchProfile).where(
        ResearchProfile.id == profile_id,
        ResearchProfile.owner_id == owner_id,
    )
    if lock:
        stmt = stmt.with_for_update()
    prof_row = session.scalar(stmt)
    if prof_row is None:
        return False, None
    sec_b = get_profile_sec_binding(prof_row)
    if not sec_b or not sec_b.get('confirmed') or str(sec_b.get('cik')) != expected_cik:
        return False, prof_row
    if expected_binding_version is not None:
        cur_bv = get_profile_sec_binding_version(prof_row)
        if cur_bv != int(expected_binding_version):
            return False, prof_row
    return True, prof_row


def enqueue_sec_filings_refresh_job(
    owner_id: str,
    *,
    profile_id: str,
    lookback_days: int = 90,
    overlap_days: int = 7,
    force: bool = True,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    clock: Callable[[], datetime] = now,
) -> tuple[ResearchJob, bool]:
    """Validate that `profile_id` belongs to `owner_id` with a confirmed SEC CIK and enqueue refresh job."""
    from .db import ResearchProfile
    from .research_profiles import get_profile_sec_binding, get_profile_sec_binding_version

    owner_tok = request_owner.set(owner_id)
    try:
        with Session() as s:
            profile = s.scalar(
                select(ResearchProfile).where(
                    ResearchProfile.id == profile_id,
                    ResearchProfile.owner_id == owner_id,
                )
            )
            if profile is None:
                raise HTTPException(404, '研究档案不存在。')
            sec_b = get_profile_sec_binding(profile)
            if not sec_b or not sec_b.get('confirmed') or not sec_b.get('cik'):
                raise ValueError('该研究档案尚未完成 SEC 主体（CIK）预览与人工确认，禁止按 ticker 自动猜测抓取。')
            cik10 = str(sec_b['cik'])
            entity_kind = str(sec_b.get('entity_kind') or 'issuer')
            # Never fall back to owner-private `profile.display_name` for public SEC entity name!
            entity_name = str(sec_b.get('entity_name') or f'SEC CIK {cik10}')
            sec_bv = get_profile_sec_binding_version(profile)
    finally:
        request_owner.reset(owner_tok)

    scope_key, scope_payload, initial_cursor = normalize_sec_filings_scope(
        profile_id,
        cik10,
        entity_kind=entity_kind,
        entity_name=entity_name,
        lookback_days=lookback_days,
        overlap_days=overlap_days,
        force=force,
        binding_version=sec_bv,
    )
    job, deduplicated = enqueue_research_job(
        owner_id,
        KIND_SEC_FILINGS_REFRESH,
        scope_key,
        scope_payload,
        input_version=f'sec:{cik10}:bv{sec_bv}',
        force=force,
        max_attempts=max_attempts,
        initial_cursor=initial_cursor,
        clock=clock,
    )
    if not deduplicated:
        signal_research_job_ready()
    return job, deduplicated


def enqueue_fx_history_refresh_job(
    owner_id: str,
    *,
    date_from: str,
    date_to: str,
    chunk_days: int = DEFAULT_FX_CHUNK_DAYS,
    force: bool = False,
    input_version: str | None = None,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    today_bj: date | None = None,
    clock: Callable[[], datetime] = now,
) -> tuple[ResearchJob, bool]:
    """Validate historical FX date range and enqueue/deduplicate a `fx_history_refresh` job."""
    scope_key, scope_payload, initial_cursor = normalize_fx_history_scope(
        date_from,
        date_to,
        chunk_days=chunk_days,
        force=force,
        today_bj=today_bj,
    )
    job, deduplicated = enqueue_research_job(
        owner_id,
        KIND_FX_HISTORY_REFRESH,
        scope_key,
        scope_payload,
        input_version=input_version,
        force=force,
        max_attempts=max_attempts,
        initial_cursor=initial_cursor,
        clock=clock,
    )
    if not deduplicated:
        signal_research_job_ready()
    return job, deduplicated


def get_research_job(owner_id: str, job_id: str) -> ResearchJob | None:
    """Owner-isolated read of a research job."""
    owner_tok = request_owner.set(owner_id)
    try:
        with Session() as s:
            return s.scalar(
                select(ResearchJob).where(
                    ResearchJob.id == job_id,
                    ResearchJob.owner_id == owner_id,
                )
            )
    finally:
        request_owner.reset(owner_tok)


def cancel_research_job(
    owner_id: str,
    job_id: str,
    *,
    clock: Callable[[], datetime] = now,
) -> ResearchJob | None:
    """Owner-isolated cooperative cancellation of a queued or running research job."""
    owner_tok = request_owner.set(owner_id)
    try:
        with Session.begin() as s:
            job = s.scalar(
                select(ResearchJob)
                .where(ResearchJob.id == job_id, ResearchJob.owner_id == owner_id)
                .with_for_update()
            )
            if job is None:
                return None
            if job.status in TERMINAL_STATUSES:
                return job
            cur_now = clock()
            job.cancel_requested = True
            job.updated_at = cur_now
            if job.status == 'queued' or (
                job.status == 'running' and (job.lease_until is None or job.lease_until < cur_now)
            ):
                job.status = 'cancelled'
                job.lease_token = None
                job.lease_owner = None
                job.lease_until = None
                job.finished_at = cur_now
                job.error_code = 'cancelled'
                job.error_message = '任务已由用户取消。'
            return job
    finally:
        request_owner.reset(owner_tok)


def _is_job_cancelled_readonly(job_id: str) -> bool:
    """Short read-only check whether cancellation has been requested for `job_id`."""
    owner_tok = request_owner.set(None)
    try:
        with Session() as s:
            row = s.execute(
                select(ResearchJob.status, ResearchJob.cancel_requested).where(ResearchJob.id == job_id)
            ).first()
            if row is None:
                return True
            status, cancel_req = row
            return bool(cancel_req) or status == 'cancelled'
    finally:
        request_owner.reset(owner_tok)


@dataclass(frozen=True)
class ClaimedResearchJob:
    job_id: str
    owner_id: str
    kind: str
    scope_key: str
    scope_payload: dict[str, Any]
    input_version: str
    cursor: dict[str, Any]
    result_summary: dict[str, Any]
    lease_token: str
    lease_owner: str
    lease_until: datetime
    attempts: int
    max_attempts: int
    ledger_version: int | None


@dataclass
class ChunkOutcome:
    next_cursor: dict[str, Any]
    result_summary: dict[str, Any]
    done: bool
    fx_writes: list[tuple[date, dict[str, Any]]] = field(default_factory=list)
    price_bar_writes: list[Any] = field(default_factory=list)
    backfill_commit: tuple[str, dict[str, dict[str, Any]], bool, bool] | None = None
    sec_commit: dict[str, Any] | None = None
    sec_failure: dict[str, Any] | None = None
    chunk_completed: bool = False
    stopped_early: bool = False
    cancelled_early: bool = False
    retryable_error: bool = False
    stop_source: bool = False
    retry_after_sec: float | None = None
    error_code: str | None = None
    error_message: str | None = None


def claim_research_job(
    *,
    holder: str | None = None,
    lease_sec: int = DEFAULT_LEASE_SEC,
    job_id_filter: str | None = None,
    clock: Callable[[], datetime] = now,
) -> tuple[bool, ClaimedResearchJob | None]:
    """Claim one queued or lease-expired research job in a short transaction.

    Returns `(handled_without_exec, claimed_job)`.
    """
    eff_holder = holder or _PROC_HOLDER_ID
    probe_now = clock()
    owner_tok = request_owner.set(None)
    try:
        with Session.begin() as s:
            stmt = select(ResearchJob).where(
                or_(
                    and_(ResearchJob.status == 'queued', ResearchJob.next_run_at <= probe_now),
                    and_(
                        ResearchJob.status == 'running',
                        ResearchJob.lease_until.is_not(None),
                        ResearchJob.lease_until < probe_now,
                    ),
                )
            )
            if job_id_filter is not None:
                stmt = stmt.where(ResearchJob.id == job_id_filter)
            job = s.scalar(
                stmt.order_by(ResearchJob.next_run_at.asc(), ResearchJob.created_at.asc())
                .with_for_update(skip_locked=True)
                .limit(1)
            )
            if job is None:
                return False, None

            cur_lv = _read_owner_ledger_version(s, job.owner_id, lock=True)
            cur_now = clock()

            if job.cancel_requested:
                job.status = 'cancelled'
                job.lease_token = None
                job.lease_owner = None
                job.lease_until = None
                job.finished_at = cur_now
                job.updated_at = cur_now
                job.error_code = 'cancelled'
                job.error_message = '任务已由用户取消。'
                return True, None

            if job.attempts >= job.max_attempts:
                cursor_d = dict(job.cursor or {})
                done_days = int(cursor_d.get('completed_days', 0)) + int(cursor_d.get('skipped_days', 0))
                job.status = 'partial' if done_days > 0 else 'failed'
                job.lease_token = None
                job.lease_owner = None
                job.lease_until = None
                job.finished_at = cur_now
                job.updated_at = cur_now
                job.error_code = job.error_code or 'max_attempts_exceeded'
                job.error_message = _sanitize_error_message(job.error_message) or '任务重试次数已达上限。'
                return True, None

            # Both `None -> int` and `int -> different int / None` must block stale execution
            # for ledger-dependent jobs (`fx_history_refresh`, `analytics_backfill`).
            if job.kind != KIND_SEC_FILINGS_REFRESH and cur_lv != job.ledger_version:
                job.status = 'failed'
                job.lease_token = None
                job.lease_owner = None
                job.lease_until = None
                job.finished_at = cur_now
                job.updated_at = cur_now
                job.error_code = 'ledger_version_changed'
                job.error_message = '账本版本已变更（可能发生导入或撤销），已中止旧任务。'
                return True, None

            if job.kind == KIND_ANALYTICS_BACKFILL:
                from .analytics.backfill import (
                    acquire_owner_input_lock,
                    compute_owner_input_version,
                    compute_scope_mapping_digest_for_range,
                    compute_target_evidence_version,
                )

                acquire_owner_input_lock(s, job.owner_id)
                cur_iv, _bf_lv, _bf_mr = compute_owner_input_version(s, job.owner_id)
                if cur_iv != job.input_version:
                    job.status = 'failed'
                    job.lease_token = None
                    job.lease_owner = None
                    job.lease_until = None
                    job.finished_at = cur_now
                    job.updated_at = cur_now
                    job.error_code = 'input_version_changed'
                    job.error_message = '账本或手填持仓版本已变更，已中止旧回填任务。'
                    return True, None
                sp_bf = dict(job.scope_payload or {})
                cur_cursor_bf = dict(job.cursor or {})
                exp_map_dig = str(sp_bf.get('expected_mapping_digest') or '').strip()
                if exp_map_dig and sp_bf.get('currency') and sp_bf.get('to'):
                    live_map_dig = compute_scope_mapping_digest_for_range(
                        s,
                        job.owner_id,
                        str(sp_bf['currency']).strip().upper(),
                        date.fromisoformat(str(sp_bf['to'])),
                        date_from=date.fromisoformat(str(sp_bf['from'])) if sp_bf.get('from') else None,
                    )
                    if live_map_dig != exp_map_dig:
                        job.status = 'failed'
                        job.lease_token = None
                        job.lease_owner = None
                        job.lease_until = None
                        job.finished_at = cur_now
                        job.updated_at = cur_now
                        job.error_code = 'mapping_changed'
                        job.error_message = '标的映射已变更，原回填任务已失效，请重新试算后再提交。'
                        return True, None
                exp_tev = str(
                    cur_cursor_bf.get('expected_target_evidence_version')
                    or sp_bf.get('expected_target_evidence_version')
                    or ''
                ).strip()
                if bool(sp_bf.get('allow_overwrite_invalidated_fine')) and not exp_tev:
                    job.status = 'failed'
                    job.lease_token = None
                    job.lease_owner = None
                    job.lease_until = None
                    job.finished_at = cur_now
                    job.updated_at = cur_now
                    job.error_code = 'missing_confirmation_credentials'
                    job.error_message = '旧排队任务允许覆盖失效精细日结但缺少试算确认凭据，已拒绝执行，请重新试算确认。'
                    return True, None
                if exp_tev:
                    cur_tev = compute_target_evidence_version(
                        s,
                        job.owner_id,
                        str(sp_bf['currency']).strip().upper(),
                        date.fromisoformat(str(sp_bf['from'])),
                        date.fromisoformat(str(sp_bf['to'])),
                    )
                    if cur_tev != exp_tev:
                        job.status = 'failed'
                        job.lease_token = None
                        job.lease_owner = None
                        job.lease_until = None
                        job.finished_at = cur_now
                        job.updated_at = cur_now
                        job.error_code = 'target_evidence_changed'
                        job.error_message = '目标日结记录、重算标记或历史价格证据已变更，已中止旧回填任务。'
                        return True, None

            if job.kind == KIND_SEC_FILINGS_REFRESH:
                sp = dict(job.scope_payload or {})
                exp_pid = str(sp.get('profile_id') or '')
                exp_cik = str(sp.get('cik') or '')
                exp_bv = int(sp['binding_version']) if sp.get('binding_version') is not None else None
                ok_sec, _prof = _verify_sec_binding_current(
                    s, job.owner_id, exp_pid, exp_cik, exp_bv, lock=True
                )
                if not ok_sec:
                    job.status = 'failed'
                    job.lease_token = None
                    job.lease_owner = None
                    job.lease_until = None
                    job.finished_at = cur_now
                    job.updated_at = cur_now
                    job.error_code = 'sec_binding_changed'
                    job.error_message = '研究档案的 SEC 主体绑定已变更或解除，已中止旧刷新任务。'
                    return True, None

            if job.kind == KIND_ANALYTICS_BACKFILL:
                from .analytics.backfill import acquire_owner_input_lock, compute_owner_input_version

                acquire_owner_input_lock(s, job.owner_id)
                cur_iv, _bf_lv, _bf_mr = compute_owner_input_version(s, job.owner_id)
                if cur_iv != job.input_version:
                    job.status = 'failed'
                    job.lease_token = None
                    job.lease_owner = None
                    job.lease_until = None
                    job.finished_at = cur_now
                    job.updated_at = cur_now
                    job.error_code = 'input_version_changed'
                    job.error_message = '账本或手填持仓版本已变更，已中止旧回填任务。'
                    return True, None

            token = uid()
            lease_until = cur_now + timedelta(seconds=max(5, int(lease_sec)))
            job.lease_token = token
            job.lease_owner = eff_holder
            job.lease_until = lease_until
            job.status = 'running'
            job.attempts += 1
            if job.started_at is None:
                job.started_at = cur_now
            job.updated_at = cur_now

            claimed = ClaimedResearchJob(
                job_id=job.id,
                owner_id=job.owner_id,
                kind=job.kind,
                scope_key=job.scope_key,
                scope_payload=dict(job.scope_payload or {}),
                input_version=job.input_version,
                cursor=dict(job.cursor or {}),
                result_summary=dict(job.result_summary or {}),
                lease_token=token,
                lease_owner=eff_holder,
                lease_until=lease_until,
                attempts=int(job.attempts),
                max_attempts=int(job.max_attempts),
                ledger_version=job.ledger_version,
            )
            return False, claimed
    finally:
        request_owner.reset(owner_tok)


def _lookup_existing_fx_days(day_strs: list[str]) -> set[str]:
    """Short read-only lookup of already-cached `fx_hist:*` dates before network fetch."""
    if not day_strs:
        return set()
    keys = [f'{fx.FX_HIST_PREFIX}{d}' for d in day_strs]
    owner_tok = request_owner.set(None)
    try:
        with Session() as s:
            rows = s.scalars(select(Setting).where(Setting.key.in_(keys))).all()
            found: set[str] = set()
            for row in rows:
                if isinstance(row.value, dict) and isinstance(row.value.get('rates'), dict) and row.value['rates']:
                    found.add(row.key[len(fx.FX_HIST_PREFIX):])
            return found
    finally:
        request_owner.reset(owner_tok)


def execute_fx_history_chunk(
    claimed: ClaimedResearchJob,
    *,
    fetch_day_fn: Callable[[date], dict[str, Any]] | None = None,
    existing_days: set[str] | None = None,
    stop: ThreadEvent | None = None,
    cancel_check_fn: Callable[[], bool] | None = None,
    max_days_this_step: int | None = None,
) -> ChunkOutcome:
    """Execute a date-range step/chunk of `fx_history_refresh` strictly outside DB transactions.

    Restores `request_owner` to `claimed.owner_id` during network fetches while holding zero DB
    connections. Checks `stop` and `cancel_check_fn` before every network call so shutdown or
    cancellation halts immediately instead of continuing an entire batch.
    """
    scope = claimed.scope_payload
    start_all = date.fromisoformat(str(scope['from']))
    end_all = date.fromisoformat(str(scope['to']))
    chunk_days = max(1, min(31, int(scope.get('chunk_days') or DEFAULT_FX_CHUNK_DAYS)))
    force = bool(scope.get('force', False))

    cursor = dict(claimed.cursor or {})
    summary = dict(claimed.result_summary or {})
    next_date_str = str(cursor.get('next_date') or start_all.isoformat())
    cur_date = date.fromisoformat(next_date_str)

    total_days = int(cursor.get('total_days') or ((end_all - start_all).days + 1))
    completed_days = int(cursor.get('completed_days') or 0)
    skipped_days = int(cursor.get('skipped_days') or 0)
    failed_days = int(cursor.get('failed_days') or 0)
    chunks_done = int(cursor.get('chunks_done') or 0)
    total_chunks = int(cursor.get('total_chunks') or ((total_days + chunk_days - 1) // chunk_days))

    if cur_date > end_all:
        return ChunkOutcome(
            next_cursor=cursor,
            result_summary=summary,
            done=True,
            chunk_completed=True,
        )

    day_offset = max(0, (cur_date - start_all).days)
    chunk_idx = day_offset // chunk_days
    chunk_end = min(end_all, start_all + timedelta(days=(chunk_idx + 1) * chunk_days - 1))

    chunk_dates: list[date] = []
    d = cur_date
    while d <= chunk_end:
        chunk_dates.append(d)
        d += timedelta(days=1)

    cached_set: set[str]
    if force:
        cached_set = set()
    elif existing_days is not None:
        cached_set = set(existing_days)
    else:
        cached_set = _lookup_existing_fx_days([x.isoformat() for x in chunk_dates])

    effective_fetch = fetch_day_fn or fx.fetch_historical_fx_day
    fx_writes: list[tuple[date, dict[str, Any]]] = []
    failed_dates: list[str] = list(summary.get('failed_dates') or [])
    disabled_sources: list[str] = list(summary.get('disabled_sources') or [])
    sources_used: list[str] = list(summary.get('sources_used') or [])
    last_completed_date: str | None = summary.get('last_completed_date')

    retryable_error = False
    stop_source = False
    stopped_early = False
    cancelled_early = False
    retry_after_sec: float | None = None
    error_code: str | None = None
    error_message: str | None = None

    next_cursor_date = cur_date
    fetched_this_step = 0
    step_limit = max(1, int(max_days_this_step)) if max_days_this_step is not None else None

    owner_tok = request_owner.set(claimed.owner_id)
    try:
        for target_day in chunk_dates:
            if stop is not None and stop.is_set():
                stopped_early = True
                break
            if cancel_check_fn is not None and cancel_check_fn():
                cancelled_early = True
                break

            day_str = target_day.isoformat()
            if not force and day_str in cached_set:
                skipped_days += 1
                next_cursor_date = target_day + timedelta(days=1)
                continue

            if step_limit is not None and fetched_this_step >= step_limit:
                break

            try:
                snap = effective_fetch(target_day)
                if not isinstance(snap, dict) or not isinstance(snap.get('rates'), dict) or not snap['rates']:
                    raise OutboundHttpError(
                        domain='fx',
                        kind='format_changed',
                        safe_message='历史汇率返回格式异常，已暂停该来源并保留已有有效结果。',
                        retryable=False,
                    )
                fx_writes.append((target_day, snap))
                completed_days += 1
                fetched_this_step += 1
                last_completed_date = day_str
                src = str(snap.get('source') or '').strip()
                if src and src not in sources_used:
                    sources_used.append(src)
                next_cursor_date = target_day + timedelta(days=1)
            except OutboundHttpError as exc:
                if exc.kind == 'rate_limited':
                    retryable_error = True
                    retry_after_sec = exc.retry_after_sec if exc.retry_after_sec is not None else 30.0
                    error_code = 'rate_limited'
                    error_message = '上游汇率接口触发限流（HTTP 429），已按 Retry-After 延迟重试。'
                    break
                if exc.kind == 'format_changed':
                    stop_source = True
                    error_code = 'format_changed'
                    error_message = '上游汇率响应格式变化，已暂停该来源并保留已有有效结果。'
                    if 'fx:frankfurter' not in disabled_sources:
                        disabled_sources.append('fx:frankfurter')
                    break
                if exc.kind in {'timeout', 'network_error', 'upstream_5xx'}:
                    retryable_error = True
                    error_code = exc.kind
                    error_message = _sanitize_error_message(exc.safe_message)
                    break
                # Non-retryable per-day client/redirect/size error: record failure and advance cursor
                failed_days += 1
                fetched_this_step += 1
                if len(failed_dates) < 50 and day_str not in failed_dates:
                    failed_dates.append(day_str)
                error_code = exc.kind
                error_message = _sanitize_error_message(exc.safe_message)
                next_cursor_date = target_day + timedelta(days=1)
            except ValueError:
                stop_source = True
                error_code = 'format_changed'
                error_message = '上游汇率响应格式变化，已暂停该来源并保留已有有效结果。'
                if 'fx:frankfurter' not in disabled_sources:
                    disabled_sources.append('fx:frankfurter')
                break
            except Exception as exc:
                retryable_error = True
                error_code = 'unexpected_error'
                error_message = f'历史汇率分片执行异常（{type(exc).__name__}）。'
                break
    finally:
        request_owner.reset(owner_tok)

    chunk_completed = (
        not retryable_error
        and not stop_source
        and not stopped_early
        and not cancelled_early
        and next_cursor_date > chunk_end
    )
    if chunk_completed:
        chunks_done += 1

    next_cursor = {
        'next_date': next_cursor_date.isoformat(),
        'total_days': total_days,
        'completed_days': completed_days,
        'skipped_days': skipped_days,
        'failed_days': failed_days,
        'chunks_done': chunks_done,
        'total_chunks': total_chunks,
    }
    next_summary = {
        'completed_days': completed_days,
        'skipped_days': skipped_days,
        'failed_days': failed_days,
        'failed_dates': failed_dates,
        'last_completed_date': last_completed_date,
        'sources_used': sources_used,
        'disabled_sources': disabled_sources,
    }
    done = (
        not retryable_error
        and not stop_source
        and not stopped_early
        and not cancelled_early
        and next_cursor_date > end_all
    )
    return ChunkOutcome(
        next_cursor=next_cursor,
        result_summary=next_summary,
        done=done,
        fx_writes=fx_writes,
        chunk_completed=chunk_completed,
        stopped_early=stopped_early,
        cancelled_early=cancelled_early,
        retryable_error=retryable_error,
        stop_source=stop_source,
        retry_after_sec=retry_after_sec,
        error_code=error_code,
        error_message=error_message,
    )


def commit_research_job_chunk(
    claimed: ClaimedResearchJob,
    outcome: ChunkOutcome,
    *,
    lease_sec: int = DEFAULT_LEASE_SEC,
    backoff_base_sec: float = DEFAULT_BACKOFF_BASE_SEC,
    clock: Callable[[], datetime] = now,
) -> tuple[str, ClaimedResearchJob | None]:
    """Commit one checkpoint/chunk in a short fenced transaction.

    Locks `research_jobs` AND the owner's ledger `settings` row, then re-checks `clock()` against
    `lease_until`, `lease_token`, `cancel_requested`, and `ledger_version` (`None -> int` included)
    before persisting any writes.
    """
    owner_tok = request_owner.set(None)
    try:
        with Session.begin() as s:
            row = s.scalar(
                select(ResearchJob)
                .where(ResearchJob.id == claimed.job_id)
                .with_for_update()
            )
            if row is None or row.status != 'running':
                return 'lost_lease', None

            cur_lv = _read_owner_ledger_version(s, row.owner_id, lock=True)
            commit_now = clock()

            if row.lease_token != claimed.lease_token:
                return 'lost_lease', None
            if row.lease_until is None or row.lease_until < commit_now:
                return 'lost_lease', None

            if row.cancel_requested or outcome.cancelled_early:
                row.cancel_requested = True
                row.status = 'cancelled'
                row.lease_token = None
                row.lease_owner = None
                row.lease_until = None
                row.finished_at = commit_now
                row.updated_at = commit_now
                row.error_code = 'cancelled'
                row.error_message = '任务已由用户取消。'
                return 'cancelled', None

            # Both `None -> int` and `int -> different int / None` must block commit for ledger-dependent jobs!
            if row.kind != KIND_SEC_FILINGS_REFRESH and cur_lv != row.ledger_version:
                row.status = 'failed'
                row.lease_token = None
                row.lease_owner = None
                row.lease_until = None
                row.finished_at = commit_now
                row.updated_at = commit_now
                row.error_code = 'ledger_version_changed'
                row.error_message = '账本版本已变更（可能发生导入或撤销），已放弃本次写入。'
                return 'ledger_changed', None

            if row.kind == KIND_ANALYTICS_BACKFILL:
                from .analytics.backfill import (
                    acquire_owner_input_lock,
                    compute_owner_input_version,
                    compute_scope_mapping_digest_for_range,
                )

                acquire_owner_input_lock(s, row.owner_id)
                cur_iv, _bf_lv, _bf_mr = compute_owner_input_version(s, row.owner_id)
                if cur_iv != row.input_version:
                    row.status = 'failed'
                    row.lease_token = None
                    row.lease_owner = None
                    row.lease_until = None
                    row.finished_at = commit_now
                    row.updated_at = commit_now
                    row.error_code = 'input_version_changed'
                    row.error_message = '账本或手填持仓版本已变更，已放弃本片写入（含价格缓存）。'
                    return 'input_version_changed', None
                sp_map = dict(row.scope_payload or {})
                exp_map_dig = str(sp_map.get('expected_mapping_digest') or '').strip()
                if exp_map_dig and sp_map.get('currency') and sp_map.get('to'):
                    live_map_dig = compute_scope_mapping_digest_for_range(
                        s,
                        row.owner_id,
                        str(sp_map['currency']).strip().upper(),
                        date.fromisoformat(str(sp_map['to'])),
                        date_from=date.fromisoformat(str(sp_map['from'])) if sp_map.get('from') else None,
                    )
                    if live_map_dig != exp_map_dig:
                        row.status = 'failed'
                        row.lease_token = None
                        row.lease_owner = None
                        row.lease_until = None
                        row.finished_at = commit_now
                        row.updated_at = commit_now
                        row.error_code = 'mapping_changed'
                        row.error_message = '拉价或执行期间标的映射已变更，已放弃本片写入（含价格缓存与旧日结），请重新试算。'
                        return 'mapping_changed', None

            # All fencing & version checks passed: persist checkpoint outputs atomically.
            for target_day, snap in outcome.fx_writes:
                fx.save_historical_fx_day(s, target_day, snap)

            next_cursor = dict(outcome.next_cursor)
            next_summary = dict(outcome.result_summary)

            if outcome.backfill_commit is not None:
                from .analytics.backfill import commit_backfill_shard

                bf_cur, bf_docs, bf_force, bf_allow_fine = outcome.backfill_commit
                sp_bf = dict(row.scope_payload or {})
                row_cursor_bf = dict(row.cursor or {})
                exp_tev = (
                    str(
                        row_cursor_bf.get('expected_target_evidence_version')
                        or sp_bf.get('expected_target_evidence_version')
                        or ''
                    ).strip()
                    or None
                )
                if bf_allow_fine and not exp_tev:
                    row.status = 'failed'
                    row.lease_token = None
                    row.lease_owner = None
                    row.lease_until = None
                    row.finished_at = commit_now
                    row.updated_at = commit_now
                    row.error_code = 'missing_confirmation_credentials'
                    row.error_message = '旧排队任务允许覆盖失效精细日结但缺少试算确认凭据，已拒绝写入。'
                    return 'missing_confirmation_credentials', None
                ev_from = date.fromisoformat(str(sp_bf['from'])) if (exp_tev and sp_bf.get('from')) else None
                ev_to = date.fromisoformat(str(sp_bf['to'])) if (exp_tev and sp_bf.get('to')) else None
                bf_res = commit_backfill_shard(
                    s,
                    row.owner_id,
                    bf_cur,
                    bf_docs,
                    force=bf_force,
                    allow_overwrite_invalidated_fine=bf_allow_fine,
                    expected_input_version=row.input_version,
                    expected_target_evidence_version=exp_tev,
                    evidence_date_from=ev_from,
                    evidence_date_to=ev_to,
                    price_bar_writes=outcome.price_bar_writes,
                )
                if bf_res.get('input_version_changed'):
                    row.status = 'failed'
                    row.lease_token = None
                    row.lease_owner = None
                    row.lease_until = None
                    row.finished_at = commit_now
                    row.updated_at = commit_now
                    row.error_code = 'input_version_changed'
                    row.error_message = '账本或手填持仓版本已变更，已放弃本片写入（含价格缓存）。'
                    return 'input_version_changed', None
                if bf_res.get('target_evidence_changed'):
                    row.status = 'failed'
                    row.lease_token = None
                    row.lease_owner = None
                    row.lease_until = None
                    row.finished_at = commit_now
                    row.updated_at = commit_now
                    row.error_code = 'target_evidence_changed'
                    row.error_message = '目标日结记录、重算标记或历史价格证据已变更，已放弃本片写入（含价格缓存）。'
                    return 'target_evidence_changed', None
                if bf_res.get('lock_conflict'):
                    # Shared advisory lock busy (e.g. concurrent refresh_calendar_range): back off cleanly
                    row.status = 'queued'
                    row.lease_token = None
                    row.lease_owner = None
                    row.lease_until = None
                    row.attempts = max(0, int(row.attempts) - 1)
                    row.next_run_at = commit_now + timedelta(seconds=5)
                    row.updated_at = commit_now
                    row.error_code = 'advisory_lock_busy'
                    row.error_message = '日历正在更新，回填分片已自动退避稍后重试。'
                    return 'requeued', None
                if bf_res.get('next_target_evidence_version'):
                    next_cursor['expected_target_evidence_version'] = bf_res['next_target_evidence_version']
                written_clean = int(bf_res.get('written_clean') or 0)
                written_conflict = int(bf_res.get('written_conflict') or 0)
                written_incomplete = int(bf_res.get('written_incomplete') or 0)
                next_cursor['completed_days'] = int(next_cursor.get('completed_days') or 0) + written_clean
                next_cursor['skipped_days'] = int(next_cursor.get('skipped_days') or 0) + int(bf_res.get('skipped_same_input') or 0)
                next_cursor['protected_fine_days'] = int(next_cursor.get('protected_fine_days') or 0) + int(bf_res.get('skipped_fine_protected') or 0)
                next_cursor['failed_days'] = int(next_cursor.get('failed_days') or 0) + written_conflict + written_incomplete
                next_summary['written_days'] = int(next_summary.get('written_days') or 0) + int(bf_res.get('written') or 0)
                next_summary['written_clean_days'] = int(next_summary.get('written_clean_days') or 0) + written_clean
                next_summary['conflict_days'] = int(next_summary.get('conflict_days') or 0) + written_conflict
                next_summary['missing_price_days'] = int(next_summary.get('missing_price_days') or 0) + written_incomplete
                next_summary['skipped_same_input'] = int(next_summary.get('skipped_same_input') or 0) + int(bf_res.get('skipped_same_input') or 0)
                next_summary['protected_fine_days'] = int(next_summary.get('protected_fine_days') or 0) + int(bf_res.get('skipped_fine_protected') or 0)
                next_summary['needs_explicit_recalc'] = int(next_summary.get('needs_explicit_recalc') or 0) + int(bf_res.get('skipped_needs_explicit_recalc') or 0)
            elif outcome.price_bar_writes:
                from .analytics.price_evidence import persist_price_bars

                persist_price_bars(s, outcome.price_bar_writes)

            if outcome.sec_commit is not None:
                from .news_events import (
                    ingest_sec_filings_batch,
                    recompute_owner_event_matches,
                    record_profile_refresh_state,
                )
                from .sec_client import SEC_SOURCE

                sc = outcome.sec_commit
                sec_pid = str(sc['profile_id'])
                sec_cik = str(sc['cik'])
                sec_bv = int(sc['binding_version']) if sc.get('binding_version') is not None else None
                ok_sec, _prof_row = _verify_sec_binding_current(
                    s, row.owner_id, sec_pid, sec_cik, sec_bv, lock=True
                )
                if not ok_sec:
                    row.status = 'failed'
                    row.lease_token = None
                    row.lease_owner = None
                    row.lease_until = None
                    row.finished_at = commit_now
                    row.updated_at = commit_now
                    row.error_code = 'sec_binding_changed'
                    row.error_message = '研究档案的 SEC 主体绑定或绑定版本已变更，已放弃旧任务写入。'
                    return 'sec_binding_changed', None

                batch_stats = ingest_sec_filings_batch(
                    s,
                    cik=sec_cik,
                    entity_name=str(sc.get('entity_name') or ''),
                    filings=list(sc.get('filings') or []),
                    fetched_at=commit_now,
                )
                refresh_status = 'ok_with_events' if batch_stats['total_seen'] > 0 else 'ok_no_new'
                record_profile_refresh_state(
                    s,
                    row.owner_id,
                    sec_pid,
                    source=SEC_SOURCE,
                    status=refresh_status,
                    last_success_at=commit_now,
                    last_attempt_at=commit_now,
                    coverage_from=sc.get('coverage_from'),
                    coverage_to=sc.get('coverage_to'),
                    watermark_payload={
                        'cik': sec_cik,
                        'binding_version': sec_bv,
                        'entity_name': batch_stats['entity_name'],
                        'window_from': sc.get('window_from'),
                        'window_to': sc.get('window_to'),
                        'overlap_days': sc.get('overlap_days'),
                        'latest_accession': batch_stats.get('latest_accession'),
                        'latest_filing_date': batch_stats.get('latest_filing_date'),
                        'ingested_items': batch_stats['ingested_items'],
                        'deduplicated_items': batch_stats['deduplicated_items'],
                    },
                )
                recompute_owner_event_matches(s, row.owner_id)
                next_cursor['completed_days'] = int(next_cursor.get('total_days') or 1)
                next_cursor['chunks_done'] = 1
                next_summary.update({
                    'cik': sec_cik,
                    'binding_version': sec_bv,
                    'entity_name': batch_stats['entity_name'],
                    'profile_id': sec_pid,
                    'window_from': sc.get('window_from'),
                    'window_to': sc.get('window_to'),
                    'overlap_days': sc.get('overlap_days'),
                    'total_seen': batch_stats['total_seen'],
                    'ingested_items': batch_stats['ingested_items'],
                    'deduplicated_items': batch_stats['deduplicated_items'],
                    'created_events': batch_stats['created_events'],
                    'updated_events': batch_stats['updated_events'],
                    'amendments_count': batch_stats['amendments_count'],
                    'retractions_count': batch_stats['retractions_count'],
                    'latest_accession': batch_stats.get('latest_accession'),
                    'latest_filing_date': batch_stats.get('latest_filing_date'),
                    'refresh_status': refresh_status,
                })
            elif outcome.sec_failure is not None:
                from .news_events import record_profile_refresh_state
                from .sec_client import SEC_SOURCE

                sf = outcome.sec_failure
                sec_pid = str(sf.get('profile_id') or '')
                sec_cik = str(sf.get('cik') or '')
                sec_bv = int(sf['binding_version']) if sf.get('binding_version') is not None else None
                if sec_pid:
                    ok_sec, _prof_row = _verify_sec_binding_current(
                        s, row.owner_id, sec_pid, sec_cik, sec_bv, lock=True
                    )
                    if not ok_sec:
                        # Fence stale failure write so an old job after rebind/unbind NEVER pollutes the new binding!
                        row.status = 'failed'
                        row.lease_token = None
                        row.lease_owner = None
                        row.lease_until = None
                        row.finished_at = commit_now
                        row.updated_at = commit_now
                        row.error_code = 'sec_binding_changed'
                        row.error_message = '研究档案的 SEC 主体绑定或绑定版本已变更，已放弃旧任务失败写入。'
                        return 'sec_binding_changed', None
                    record_profile_refresh_state(
                        s,
                        row.owner_id,
                        sec_pid,
                        source=SEC_SOURCE,
                        status='failed',
                        last_attempt_at=commit_now,
                        failure_reason=_sanitize_error_message(outcome.error_message) or 'SEC 申报刷新失败',
                    )

            row.cursor = next_cursor
            row.result_summary = next_summary
            row.updated_at = commit_now

            completed_or_skipped = (
                int(row.cursor.get('completed_days', 0))
                + int(row.cursor.get('skipped_days', 0))
                + int(row.cursor.get('protected_fine_days', 0))
            )
            failed_days = int(row.cursor.get('failed_days', 0))

            if outcome.stop_source:
                row.status = 'partial' if completed_or_skipped > 0 else 'failed'
                row.lease_token = None
                row.lease_owner = None
                row.lease_until = None
                row.finished_at = commit_now
                row.error_code = outcome.error_code or 'format_changed'
                row.error_message = _sanitize_error_message(outcome.error_message) or '上游格式变化，已暂停该来源。'
                return row.status, None

            if outcome.retryable_error:
                if row.attempts < row.max_attempts:
                    if outcome.retry_after_sec is not None:
                        # Respect real upstream Retry-After without truncating early!
                        delay = max(0.0, float(outcome.retry_after_sec))
                    else:
                        delay = min(MAX_BACKOFF_SEC, float(backoff_base_sec) * (2 ** max(0, row.attempts - 1)))
                    row.status = 'queued'
                    row.lease_token = None
                    row.lease_owner = None
                    row.lease_until = None
                    row.next_run_at = commit_now + timedelta(seconds=delay)
                    row.error_code = outcome.error_code
                    row.error_message = _sanitize_error_message(outcome.error_message)
                    return 'requeued', None
                row.status = 'partial' if completed_or_skipped > 0 else 'failed'
                row.lease_token = None
                row.lease_owner = None
                row.lease_until = None
                row.finished_at = commit_now
                row.error_code = outcome.error_code or 'max_attempts_exceeded'
                row.error_message = _sanitize_error_message(outcome.error_message) or '任务重试次数已达上限。'
                return row.status, None

            if outcome.done:
                if row.kind == KIND_ANALYTICS_BACKFILL:
                    unrec_days = int(row.result_summary.get('unrecoverable_days') or 0)
                    conflict_days = int(row.result_summary.get('conflict_days') or 0)
                    needs_recalc_days = int(row.result_summary.get('needs_explicit_recalc') or 0)
                    incomplete_days = int(row.result_summary.get('missing_price_days') or 0)
                    issues: list[tuple[str, str]] = []
                    if unrec_days > 0:
                        issues.append(('unrecoverable_opening', f'缺少可验证期初 {unrec_days} 天'))
                    if conflict_days > 0:
                        issues.append(('cash_conflict', f'存在现金或结算冲突 {conflict_days} 天'))
                    if needs_recalc_days > 0:
                        issues.append(('needs_explicit_recalc', f'跳过未授权覆盖的失效精细日结 {needs_recalc_days} 天'))
                    if incomplete_days > 0:
                        issues.append(('missing_price_or_partial', f'缺价或未完整成单 {incomplete_days} 天'))
                    if issues:
                        row.status = 'partial' if completed_or_skipped > 0 else 'failed'
                        row.error_code = issues[0][0]
                        row.error_message = _sanitize_error_message(
                            '日线回填未完整成功：' + '；'.join(msg for _, msg in issues) + '。'
                        )
                    else:
                        row.status = 'succeeded'
                        row.error_code = None
                        row.error_message = None
                elif failed_days > 0:
                    row.status = 'partial' if completed_or_skipped > 0 else 'failed'
                    row.error_code = outcome.error_code or 'partial_failure'
                    row.error_message = _sanitize_error_message(
                        outcome.error_message
                        or f'部分日期刷新失败（完成 {completed_or_skipped} 天，失败 {failed_days} 天）。'
                    )
                else:
                    row.status = 'succeeded'
                    row.error_code = None
                    row.error_message = None
                row.lease_token = None
                row.lease_owner = None
                row.lease_until = None
                row.finished_at = commit_now
                return row.status, None

            # More work remains: renew lease bounded by `lease_sec` and continue
            new_lease_until = commit_now + timedelta(seconds=max(5, int(lease_sec)))
            row.lease_until = new_lease_until
            next_claimed = ClaimedResearchJob(
                job_id=row.id,
                owner_id=row.owner_id,
                kind=row.kind,
                scope_key=row.scope_key,
                scope_payload=dict(row.scope_payload or {}),
                input_version=row.input_version,
                cursor=dict(row.cursor or {}),
                result_summary=dict(row.result_summary or {}),
                lease_token=claimed.lease_token,
                lease_owner=claimed.lease_owner,
                lease_until=new_lease_until,
                attempts=int(row.attempts),
                max_attempts=int(row.max_attempts),
                ledger_version=row.ledger_version,
            )
            return 'continue', next_claimed
    finally:
        request_owner.reset(owner_tok)


def release_research_job_for_shutdown(
    claimed: ClaimedResearchJob,
    *,
    clock: Callable[[], datetime] = now,
) -> bool:
    """Gracefully release a running job back to `queued` on worker shutdown without losing cursor."""
    owner_tok = request_owner.set(None)
    try:
        with Session.begin() as s:
            row = s.scalar(
                select(ResearchJob)
                .where(ResearchJob.id == claimed.job_id)
                .with_for_update()
            )
            if row is None or row.status != 'running' or row.lease_token != claimed.lease_token:
                return False
            cur_now = clock()
            if row.cancel_requested:
                row.status = 'cancelled'
                row.finished_at = cur_now
                row.error_code = 'cancelled'
                row.error_message = '任务已由用户取消。'
            else:
                row.status = 'queued'
                row.next_run_at = cur_now
                row.attempts = max(0, int(row.attempts) - 1)
            row.lease_token = None
            row.lease_owner = None
            row.lease_until = None
            row.updated_at = cur_now
            return True
    finally:
        request_owner.reset(owner_tok)


def execute_analytics_backfill_chunk(
    claimed: ClaimedResearchJob,
    *,
    fetch_bars_fn: Callable[..., list[Any]] | None = None,
    stop: ThreadEvent | None = None,
    cancel_check_fn: Callable[[], bool] | None = None,
) -> ChunkOutcome:
    """Execute one chunk of `analytics_backfill` with DB connection released during price fetches."""
    from .analytics import backfill as bf
    from .analytics.snapshot import run_readonly_analytics_session

    scope = claimed.scope_payload
    cur = str(scope['currency']).strip().upper()
    start_all = date.fromisoformat(str(scope['from']))
    end_all = date.fromisoformat(str(scope['to']))
    chunk_days = max(1, min(31, int(scope.get('chunk_days') or 31)))
    force = bool(scope.get('force', False))
    allow_fine = bool(scope.get('allow_overwrite_invalidated_fine', False))
    fetch_prices = bool(scope.get('fetch_prices', True))

    cursor = dict(claimed.cursor or {})
    summary = dict(claimed.result_summary or {})
    cur_date = date.fromisoformat(str(cursor.get('next_date') or start_all.isoformat()))
    total_days = int(cursor.get('total_days') or ((end_all - start_all).days + 1))
    total_chunks = int(cursor.get('total_chunks') or ((total_days + chunk_days - 1) // chunk_days))

    if cur_date > end_all:
        return ChunkOutcome(next_cursor=cursor, result_summary=summary, done=True, chunk_completed=True)

    if stop is not None and stop.is_set():
        return ChunkOutcome(next_cursor=cursor, result_summary=summary, done=False, stopped_early=True)
    if cancel_check_fn is not None and cancel_check_fn():
        return ChunkOutcome(next_cursor=cursor, result_summary=summary, done=False, cancelled_early=True)

    chunk_end = min(end_all, cur_date + timedelta(days=chunk_days - 1))

    # 1. Short read-only lookup of owner assets (filtered to active/opening in [start_all, end_all])
    #    & mapping digest check (covers job reclaim too!)
    def _load_specs_and_check_mapping(s):
        sp_all, evs, acts, ms_rows, _rmaps, lk = bf._discover_owner_currency_assets_detailed(
            s, claimed.owner_id, cur, end_all
        )
        sp_active = bf.filter_specs_for_range(sp_all, evs, acts, ms_rows, lk, cur, start_all, end_all)
        return sp_active, bf.compute_scope_mapping_digest_for_range(s, claimed.owner_id, cur, end_all, date_from=start_all)

    specs, live_map_digest = run_readonly_analytics_session(
        claimed.owner_id,
        _load_specs_and_check_mapping,
    )
    expected_map_digest = str(scope.get('expected_mapping_digest') or '').strip()
    if expected_map_digest and live_map_digest != expected_map_digest:
        return ChunkOutcome(
            next_cursor=cursor,
            result_summary=summary,
            done=False,
            stop_source=True,
            error_code='mapping_changed',
            error_message='标的映射已变更，原回填任务已失效，请重新试算并确认后再提交。',
        )

    # 2. Fetch missing daily price evidence per symbol strictly outside DB transactions
    fetched_bars: list[Any] = []
    fetch_warnings: list[str] = []
    chunk_symbol_reports: list[dict[str, Any]] = []
    if fetch_prices and specs:
        owner_tok = request_owner.set(claimed.owner_id)
        try:
            fetched_bars, fetch_warnings, chunk_symbol_reports = bf.ensure_price_evidence_with_reports(
                specs, cur_date, chunk_end, fetch_bars_fn=fetch_bars_fn
            )
        except Exception as exc:
            return ChunkOutcome(
                next_cursor=cursor,
                result_summary=summary,
                done=False,
                retryable_error=True,
                error_code='unexpected_error',
                error_message=f'历史日线回填执行异常（{type(exc).__name__}）。',
            )
        finally:
            request_owner.reset(owner_tok)

    if stop is not None and stop.is_set():
        return ChunkOutcome(next_cursor=cursor, result_summary=summary, done=False, stopped_early=True)
    if cancel_check_fn is not None and cancel_check_fn():
        return ChunkOutcome(next_cursor=cursor, result_summary=summary, done=False, cancelled_early=True)

    # 3. Short read-only timeline replay in memory using persisted + newly fetched bars
    replay = run_readonly_analytics_session(
        claimed.owner_id,
        lambda s: bf.replay_daily_close_range(
            s,
            claimed.owner_id,
            cur,
            cur_date,
            chunk_end,
            input_version=claimed.input_version,
            ledger_version=claimed.ledger_version,
            extra_bars=fetched_bars,
        ),
    )
    docs_by_day = replay['docs_by_day']
    # When fetch_prices=False (or to cross-check replay missing days), build/augment symbol_reports
    # so missing_price & missing_mapping are ALWAYS preserved even without network fetching!
    missing_akeys_in_chunk: set[str] = set()
    for _d_iso, _doc in docs_by_day.items():
        if not isinstance(_doc, dict):
            continue
        for _a in (_doc.get('assets') or []):
            if isinstance(_a, dict) and _a.get('status') == 'missing' and _a.get('asset_key'):
                missing_akeys_in_chunk.add(str(_a['asset_key']))

    if not chunk_symbol_reports and specs:
        for _akey, _sp in sorted(specs.items()):
            _raw_disp = sorted(_sp.raw_symbols)[0] if _sp.raw_symbols else _sp.symbol
            if _sp.mapping_status in {'ambiguous', 'missing'} or not _sp.market_symbol:
                _st = 'missing_mapping'
                _err = '存在未确认或冲突的行情代码映射，未自动改写。'
            elif _akey in missing_akeys_in_chunk:
                _st = 'missing_price'
                _err = '本地缺少区间收盘价缓存（未联网拉取）。'
            else:
                _st = 'ok'
                _err = ''
            chunk_symbol_reports.append({
                'symbol': _raw_disp,
                'market': _sp.market,
                'provider_symbol': _sp.market_symbol or None,
                'mapping_status': _sp.mapping_status,
                'status': _st,
                'bars_fetched': 0,
                'error': _err,
            })
    elif chunk_symbol_reports and missing_akeys_in_chunk:
        # Downgrade 'ok' fetch report to 'missing_price' if replay still had missing valuation days in this chunk
        missing_provider_keys = {
            (specs[ak].market, specs[ak].market_symbol)
            for ak in missing_akeys_in_chunk
            if ak in specs and specs[ak].market_symbol
        }
        for sr in chunk_symbol_reports:
            if sr.get('status') == 'ok' and (sr.get('market'), sr.get('provider_symbol')) in missing_provider_keys:
                sr['status'] = 'missing_price'
                sr['error'] = sr.get('error') or '部分交易日仍缺少收盘价证据。'

    chunk_span = (chunk_end - cur_date).days + 1
    unrecoverable_days = max(0, chunk_span - len(docs_by_day))

    next_date = chunk_end + timedelta(days=1)
    chunks_done = int(cursor.get('chunks_done') or 0) + 1
    next_cursor = {
        **cursor,
        'next_date': next_date.isoformat(),
        'total_days': total_days,
        'unrecoverable_days': int(cursor.get('unrecoverable_days') or 0) + unrecoverable_days,
        'chunks_done': chunks_done,
        'total_chunks': total_chunks,
    }
    prev_warnings = list(summary.get('warnings') or [])
    for w in fetch_warnings + replay.get('fx_warnings', []):
        if w not in prev_warnings and len(prev_warnings) < 30:
            prev_warnings.append(w)
    prev_unrec = list(summary.get('unrecoverable_openings') or [])
    for item in replay.get('unrecoverable_openings') or []:
        if item not in prev_unrec and len(prev_unrec) < 20:
            prev_unrec.append(item)
    # Merge symbol_reports across chunks strictly by severity rank so earlier `missing_price` /
    # `upstream_failed` / `missing_mapping` is NEVER overwritten by a later chunk's `ok`!
    _sr_sev = {
        'ok': 0,
        'missing_price': 1,
        'missing_mapping': 2,
        'upstream_failed': 3,
    }
    prev_sym_reports: dict[str, dict[str, Any]] = {
        f"{r.get('market')}:{r.get('symbol')}:{r.get('provider_symbol') or ''}": dict(r)
        for r in (summary.get('symbol_reports') or [])
        if isinstance(r, dict)
    }
    for sr in chunk_symbol_reports:
        k = f"{sr.get('market')}:{sr.get('symbol')}:{sr.get('provider_symbol') or ''}"
        prev = prev_sym_reports.get(k)
        if prev is None:
            prev_sym_reports[k] = dict(sr)
        else:
            prev['bars_fetched'] = int(prev.get('bars_fetched') or 0) + int(sr.get('bars_fetched') or 0)
            old_rank = _sr_sev.get(str(prev.get('status') or 'ok'), 0)
            new_rank = _sr_sev.get(str(sr.get('status') or 'ok'), 0)
            if new_rank > old_rank:
                prev['status'] = sr['status']
                prev['error'] = sr.get('error') or prev.get('error') or ''
            elif new_rank == old_rank and sr.get('error') and not prev.get('error'):
                prev['error'] = sr['error']

    next_summary = {
        **summary,
        'currency': cur,
        'mapping_digest': live_map_digest,
        'first_verifiable_date': replay.get('first_verifiable_date'),
        'last_completed_date': chunk_end.isoformat(),
        'unrecoverable_days': int(summary.get('unrecoverable_days') or 0) + unrecoverable_days,
        'unrecoverable_openings': prev_unrec,
        'symbol_reports': list(prev_sym_reports.values()),
        'warnings': prev_warnings,
    }
    return ChunkOutcome(
        next_cursor=next_cursor,
        result_summary=next_summary,
        done=next_date > end_all,
        price_bar_writes=fetched_bars,
        backfill_commit=(cur, docs_by_day, force, allow_fine),
        chunk_completed=True,
    )


def execute_sec_filings_chunk(
    claimed: ClaimedResearchJob,
    *,
    fetch_submissions_fn: Callable[[str], dict[str, Any]] | None = None,
    stop: ThreadEvent | None = None,
    cancel_check_fn: Callable[[], bool] | None = None,
    clock: Callable[[], datetime] = now,
) -> ChunkOutcome:
    """Execute one `sec_filings_refresh` run strictly outside DB transactions.

    Uses 90-day initial window and `overlap_days` rescan from prior `ProfileRefreshState.coverage_to`.
    On 429 / format_changed / network failure, returns structured failure without advancing success watermark.
    """
    from datetime import timezone as _tz
    from .db import ProfileRefreshState
    from .sec_client import (
        DEFAULT_SEC_LOOKBACK_DAYS,
        DEFAULT_SEC_OVERLAP_DAYS,
        SEC_SOURCE,
        fetch_sec_submissions_raw,
        parse_sec_submissions_filings,
    )

    scope = claimed.scope_payload
    profile_id = str(scope['profile_id'])
    cik10 = str(scope['cik'])
    expected_bv = int(scope['binding_version']) if scope.get('binding_version') is not None else None
    lookback_days = int(scope.get('lookback_days') or DEFAULT_SEC_LOOKBACK_DAYS)
    overlap_days = int(scope.get('overlap_days') if scope.get('overlap_days') is not None else DEFAULT_SEC_OVERLAP_DAYS)

    cursor = dict(claimed.cursor or {})
    summary = dict(claimed.result_summary or {})

    if stop is not None and stop.is_set():
        return ChunkOutcome(next_cursor=cursor, result_summary=summary, done=False, stopped_early=True)
    if cancel_check_fn is not None and cancel_check_fn():
        return ChunkOutcome(next_cursor=cursor, result_summary=summary, done=False, cancelled_early=True)

    # 1. Short read-only lookup of prior SEC refresh watermark (ONLY reuse if CIK AND binding_version match!)
    prior_cov_from: datetime | None = None
    prior_cov_to: datetime | None = None
    owner_tok = request_owner.set(claimed.owner_id)
    try:
        with Session() as s:
            st = s.scalar(
                select(ProfileRefreshState).where(
                    ProfileRefreshState.owner_id == claimed.owner_id,
                    ProfileRefreshState.profile_id == profile_id,
                    ProfileRefreshState.source == SEC_SOURCE,
                )
            )
            if st is not None and st.status != 'never_refreshed' and st.last_success_at is not None:
                wm = st.watermark_payload if isinstance(st.watermark_payload, dict) else {}
                wm_cik = str(wm.get('cik') or '').strip()
                wm_bv = wm.get('binding_version')
                cik_ok = (not wm_cik) or (wm_cik == cik10)
                bv_ok = (expected_bv is None) or (wm_bv is not None and int(wm_bv) == expected_bv)
                if cik_ok and bv_ok:
                    prior_cov_from = st.coverage_from
                    prior_cov_to = st.coverage_to
    finally:
        request_owner.reset(owner_tok)

    cur_utc = clock()
    if cur_utc.tzinfo is None:
        cur_utc = cur_utc.replace(tzinfo=_tz.utc)
    else:
        cur_utc = cur_utc.astimezone(_tz.utc)
    window_to_d = cur_utc.date()
    default_from_d = window_to_d - timedelta(days=lookback_days)

    if prior_cov_to is not None:
        p_to_d = prior_cov_to.astimezone(_tz.utc).date() if prior_cov_to.tzinfo else prior_cov_to.date()
        p_from_d = (
            (prior_cov_from.astimezone(_tz.utc).date() if prior_cov_from.tzinfo else prior_cov_from.date())
            if prior_cov_from is not None
            else p_to_d
        )
        if p_from_d <= default_from_d:
            overlap_from_d = p_to_d - timedelta(days=overlap_days)
            window_from_d = max(default_from_d, min(window_to_d, overlap_from_d))
        else:
            window_from_d = default_from_d
    else:
        window_from_d = default_from_d

    eff_cov_from_d = window_from_d
    if prior_cov_from is not None:
        p_from_d = prior_cov_from.astimezone(_tz.utc).date() if prior_cov_from.tzinfo else prior_cov_from.date()
        eff_cov_from_d = min(eff_cov_from_d, p_from_d)
    eff_cov_from_dt = datetime(eff_cov_from_d.year, eff_cov_from_d.month, eff_cov_from_d.day, 0, 0, 0, tzinfo=_tz.utc)

    # 2. Fetch & parse official SEC submissions strictly outside DB transactions
    eff_fetch = fetch_submissions_fn or fetch_sec_submissions_raw
    owner_tok = request_owner.set(claimed.owner_id)
    try:
        raw_payload = eff_fetch(cik10)
        meta, filings = parse_sec_submissions_filings(
            cik10,
            raw_payload,
            window_from=window_from_d,
            window_to=window_to_d,
        )
    except OutboundHttpError as exc:
        if exc.kind == 'rate_limited':
            return ChunkOutcome(
                next_cursor=cursor,
                result_summary=summary,
                done=False,
                sec_failure={'profile_id': profile_id, 'cik': cik10, 'binding_version': expected_bv},
                retryable_error=True,
                retry_after_sec=exc.retry_after_sec if exc.retry_after_sec is not None else 30.0,
                error_code='rate_limited',
                error_message='SEC EDGAR 触发限流（HTTP 429），已按 Retry-After 延迟重试并保留旧成功水位。',
            )
        if exc.kind == 'format_changed':
            return ChunkOutcome(
                next_cursor=cursor,
                result_summary=summary,
                done=False,
                sec_failure={'profile_id': profile_id, 'cik': cik10, 'binding_version': expected_bv},
                stop_source=True,
                error_code='format_changed',
                error_message=_sanitize_error_message(exc.safe_message) or 'SEC 申报响应格式变化，已暂停该来源并保留已有结果。',
            )
        if exc.kind in {'timeout', 'network_error', 'upstream_5xx'}:
            return ChunkOutcome(
                next_cursor=cursor,
                result_summary=summary,
                done=False,
                sec_failure={'profile_id': profile_id, 'cik': cik10, 'binding_version': expected_bv},
                retryable_error=True,
                error_code=exc.kind,
                error_message=_sanitize_error_message(exc.safe_message),
            )
        return ChunkOutcome(
            next_cursor=cursor,
            result_summary=summary,
            done=False,
            sec_failure={'profile_id': profile_id, 'cik': cik10, 'binding_version': expected_bv},
            stop_source=True,
            error_code=exc.kind,
            error_message=_sanitize_error_message(exc.safe_message) or 'SEC 申报请求被拒绝。',
        )
    except ValueError as exc:
        return ChunkOutcome(
            next_cursor=cursor,
            result_summary=summary,
            done=False,
            sec_failure={'profile_id': profile_id, 'cik': cik10, 'binding_version': expected_bv},
            stop_source=True,
            error_code='format_changed',
            error_message=_sanitize_error_message(str(exc)) or 'SEC 申报数据解析失败，已保留旧水位。',
        )
    except Exception as exc:
        return ChunkOutcome(
            next_cursor=cursor,
            result_summary=summary,
            done=False,
            sec_failure={'profile_id': profile_id, 'cik': cik10, 'binding_version': expected_bv},
            retryable_error=True,
            error_code='unexpected_error',
            error_message=f'SEC 申报刷新执行异常（{type(exc).__name__}）。',
        )
    finally:
        request_owner.reset(owner_tok)

    if stop is not None and stop.is_set():
        return ChunkOutcome(next_cursor=cursor, result_summary=summary, done=False, stopped_early=True)
    if cancel_check_fn is not None and cancel_check_fn():
        return ChunkOutcome(next_cursor=cursor, result_summary=summary, done=False, cancelled_early=True)

    return ChunkOutcome(
        next_cursor=cursor,
        result_summary=summary,
        done=True,
        sec_commit={
            'profile_id': profile_id,
            'cik': cik10,
            'binding_version': expected_bv,
            'entity_name': meta.get('entity_name') or scope.get('entity_name') or '',
            'filings': filings,
            'window_from': window_from_d.isoformat(),
            'window_to': window_to_d.isoformat(),
            'overlap_days': overlap_days,
            'coverage_from': eff_cov_from_dt,
            'coverage_to': cur_utc,
        },
        chunk_completed=True,
    )


def _execute_claimed_step(
    claimed: ClaimedResearchJob,
    *,
    fetch_day_fn: Callable[[date], dict[str, Any]] | None = None,
    fetch_bars_fn: Callable[..., list[Any]] | None = None,
    fetch_sec_fn: Callable[[str], dict[str, Any]] | None = None,
    stop: ThreadEvent | None = None,
    cancel_check_fn: Callable[[], bool] | None = None,
    max_days_this_step: int | None = 1,
    clock: Callable[[], datetime] = now,
) -> ChunkOutcome:
    if claimed.kind == KIND_FX_HISTORY_REFRESH:
        return execute_fx_history_chunk(
            claimed,
            fetch_day_fn=fetch_day_fn,
            stop=stop,
            cancel_check_fn=cancel_check_fn,
            max_days_this_step=max_days_this_step,
        )
    if claimed.kind == KIND_ANALYTICS_BACKFILL:
        return execute_analytics_backfill_chunk(
            claimed,
            fetch_bars_fn=fetch_bars_fn,
            stop=stop,
            cancel_check_fn=cancel_check_fn,
        )
    if claimed.kind == KIND_SEC_FILINGS_REFRESH:
        return execute_sec_filings_chunk(
            claimed,
            fetch_submissions_fn=fetch_sec_fn,
            stop=stop,
            cancel_check_fn=cancel_check_fn,
            clock=clock,
        )
    return ChunkOutcome(
        next_cursor=dict(claimed.cursor),
        result_summary=dict(claimed.result_summary),
        done=True,
        stop_source=True,
        error_code='unsupported_kind',
        error_message=f'不支持的研究任务类型：{claimed.kind}',
    )


def run_research_job_once(
    *,
    stop: ThreadEvent | None = None,
    holder: str | None = None,
    lease_sec: int = DEFAULT_LEASE_SEC,
    job_id_filter: str | None = None,
    max_chunks_per_run: int | None = None,
    fetch_day_fn: Callable[[date], dict[str, Any]] | None = None,
    fetch_bars_fn: Callable[..., list[Any]] | None = None,
    fetch_sec_fn: Callable[[str], dict[str, Any]] | None = None,
    backoff_base_sec: float = DEFAULT_BACKOFF_BASE_SEC,
    clock: Callable[[], datetime] = now,
) -> bool:
    """Claim and run one research job using per-day/per-chunk fenced checkpoints and bounded lease renewal."""
    handled, claimed = claim_research_job(
        holder=holder,
        lease_sec=lease_sec,
        job_id_filter=job_id_filter,
        clock=clock,
    )
    if handled:
        return True
    if claimed is None:
        return False

    chunks_executed = 0
    current = claimed
    while True:
        outcome = _execute_claimed_step(
            current,
            fetch_day_fn=fetch_day_fn,
            fetch_bars_fn=fetch_bars_fn,
            fetch_sec_fn=fetch_sec_fn,
            stop=stop,
            cancel_check_fn=lambda jid=current.job_id: _is_job_cancelled_readonly(jid),
            max_days_this_step=1,
            clock=clock,
        )
        status, next_claimed = commit_research_job_chunk(
            current,
            outcome,
            lease_sec=lease_sec,
            backoff_base_sec=backoff_base_sec,
            clock=clock,
        )
        if status != 'continue' or next_claimed is None:
            return True
        if outcome.chunk_completed:
            chunks_executed += 1
        if outcome.stopped_early or (stop is not None and stop.is_set()):
            release_research_job_for_shutdown(next_claimed, clock=clock)
            return True
        if max_chunks_per_run is not None and chunks_executed >= max(1, int(max_chunks_per_run)):
            release_research_job_for_shutdown(next_claimed, clock=clock)
            return True
        current = next_claimed


def run_research_jobs_bounded(
    *,
    stop: ThreadEvent | None = None,
    max_jobs: int = DEFAULT_MAX_JOBS_PER_CYCLE,
    holder: str | None = None,
    lease_sec: int = DEFAULT_LEASE_SEC,
    fetch_day_fn: Callable[[date], dict[str, Any]] | None = None,
    clock: Callable[[], datetime] = now,
) -> int:
    """Process at most `max_jobs` pending/expired research jobs in one bounded pass."""
    processed = 0
    limit = max(1, int(max_jobs))
    while processed < limit:
        if stop is not None and stop.is_set():
            break
        did = run_research_job_once(
            stop=stop,
            holder=holder,
            lease_sec=lease_sec,
            fetch_day_fn=fetch_day_fn,
            clock=clock,
        )
        if not did:
            break
        processed += 1
    return processed


def run_research_job_loop(
    stop: ThreadEvent,
    *,
    poll_interval_sec: float = DEFAULT_POLL_INTERVAL_SEC,
    max_jobs_per_cycle: int = DEFAULT_MAX_JOBS_PER_CYCLE,
    holder: str | None = None,
) -> None:
    """Single low-concurrency research job consumer loop for API lifespan."""
    global _MISSING_TABLE_WARNED
    while not stop.is_set():
        _RESEARCH_WAKE_EVENT.clear()
        try:
            count = run_research_jobs_bounded(
                stop=stop,
                max_jobs=max_jobs_per_cycle,
                holder=holder,
            )
            _MISSING_TABLE_WARNED = False
            if count >= max_jobs_per_cycle:
                stop.wait(0.05)
                continue
        except ProgrammingError as exc:
            if _is_undefined_table_error(exc):
                if not _MISSING_TABLE_WARNED:
                    log.warning(
                        'research_jobs table not found (old DB schema); research job consumer paused until migration 0007.'
                    )
                    _MISSING_TABLE_WARNED = True
                stop.wait(30.0)
                continue
            log.warning('Research job consumer DB error (%s); backing off briefly.', type(exc).__name__)
            stop.wait(5.0)
            continue
        except Exception as exc:
            log.warning('Research job consumer error (%s); backing off briefly.', type(exc).__name__)
            stop.wait(5.0)
            continue
        if stop.is_set():
            break
        _RESEARCH_WAKE_EVENT.wait(timeout=max(0.2, float(poll_interval_sec)))


# ---------------------------------------------------------------------------
# FastAPI Schemas & Routes (explicit user-triggered, local_access only)
# ---------------------------------------------------------------------------

class FxHistoryRefreshRequest(BaseModel):
    model_config = ConfigDict(extra='forbid', populate_by_name=True)

    date_from: str = Field(..., alias='from', pattern=r'^\d{4}-\d{2}-\d{2}$', description='起始日期（北京时间 YYYY-MM-DD）')
    date_to: str = Field(..., alias='to', pattern=r'^\d{4}-\d{2}-\d{2}$', description='结束日期（北京时间 YYYY-MM-DD）')
    chunk_days: int = Field(default=DEFAULT_FX_CHUNK_DAYS, ge=1, le=31)
    force: bool = Field(default=False)


class ResearchJobResponse(BaseModel):
    model_config = ConfigDict(extra='forbid')

    id: str
    kind: str
    status: Literal['queued', 'running', 'succeeded', 'partial', 'failed', 'cancelled']
    deduplicated: bool = False
    scope_key: str
    scope: dict[str, Any]
    input_version: str
    cursor: dict[str, Any]
    result_summary: dict[str, Any]
    attempts: int
    max_attempts: int
    cancel_requested: bool
    next_run_at: str | None = None
    error_code: str | None = None
    error_message: str | None = None
    created_at: str | None = None
    started_at: str | None = None
    finished_at: str | None = None
    updated_at: str | None = None


def _raise_if_missing_table(exc: ProgrammingError) -> None:
    if _is_undefined_table_error(exc):
        raise HTTPException(
            503,
            '研究任务表尚未初始化，请先运行数据库升级（迁移 0007）后重试。',
        ) from None
    raise exc


@router.post('/fx-history', status_code=202, response_model=ResearchJobResponse)
def create_fx_history_refresh_job(body: FxHistoryRefreshRequest):
    owner = require_active_owner()
    throttle('research-fx-history:' + owner, 10, 60)
    try:
        job, deduplicated = enqueue_fx_history_refresh_job(
            owner,
            date_from=body.date_from,
            date_to=body.date_to,
            chunk_days=body.chunk_days,
            force=body.force,
        )
    except ProgrammingError as exc:
        _raise_if_missing_table(exc)
    return _serialize_job(job, deduplicated=deduplicated)


@router.get('/{job_id}', response_model=ResearchJobResponse)
def read_research_job(job_id: str):
    owner = require_active_owner()
    try:
        job = get_research_job(owner, job_id)
    except ProgrammingError as exc:
        _raise_if_missing_table(exc)
    if job is None:
        raise HTTPException(404, '研究任务不存在。')
    return _serialize_job(job, deduplicated=False)


@router.post('/{job_id}/cancel', response_model=ResearchJobResponse)
def cancel_research_job_endpoint(job_id: str):
    owner = require_active_owner()
    try:
        job = cancel_research_job(owner, job_id)
    except ProgrammingError as exc:
        _raise_if_missing_table(exc)
    if job is None:
        raise HTTPException(404, '研究任务不存在。')
    return _serialize_job(job, deduplicated=False)
