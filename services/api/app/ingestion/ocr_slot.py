"""M2 dedicated single-concurrency OCR extraction slot (strictly separate from `research_jobs`).

Guarantees:
- Whole-machine concurrency = 1 across API instances via short-tx claim + lease + advisory lock.
- NEVER blocks `research_jobs` (SEC filings, FX refresh, analytics backfill).
- Releases DB connection while waiting on CPU OCR subprocess; explicitly sets & resets `request_owner`.
- Checks `(owner_id, source_id, generation, manifest_fingerprint, lease_token, not cancel_requested)`
  on EVERY page progress write AND final immutable `ImportParseVersion` publish.
- Separate extraction cancel returns source to `'draft'` (NOT `'cancelled'`).
- Disabled in pytest by default; shuts down cleanly when API stops.
"""
from __future__ import annotations

from datetime import datetime, timedelta
import hashlib
import json
import logging
import os
from pathlib import Path
from threading import Event as ThreadEvent
from typing import Any, Callable

from sqlalchemy import and_, or_, select, text

from ..config import PRIVATE
from ..db import Session, now, request_owner, uid
from .committer import CommitConflictError
from .models import (
    ImportExtractionJob,
    ImportParseVersion,
    ImportSource,
    ImportSourceAttachment,
    ImportSourceRow,
)
from .ocr_parser import parse_ocr_pages_to_candidates
from .ocr_runner import run_ocr_extraction_subprocess
from .packages import compute_ordered_package_fingerprint
from .security import resolve_safe_storage_path

log = logging.getLogger('uvicorn.error')

_OCR_WAKE_EVENT = ThreadEvent()
_OCR_HOLDER_ID = f'm2-ocr-{os.getpid()}-{uid()[:8]}'
DEFAULT_OCR_LEASE_SEC = 180
_ACTIVE_EXTRACTION_STATUSES = ('queued', 'running')


def signal_ocr_slot_ready() -> None:
    _OCR_WAKE_EVENT.set()


def _write_frozen_manifest(
    source: ImportSource,
    active_atts: list[ImportSourceAttachment],
    private_dir: Path,
) -> tuple[str, str, int]:
    """Write server-generated ordered JSON manifest for this package version."""
    ing_dir = private_dir / 'ingestion'
    ing_dir.mkdir(parents=True, exist_ok=True)
    manifest_key = f'{source.id}_manifest_v{int(source.package_manifest_version)}.json'
    dest = resolve_safe_storage_path(ing_dir, manifest_key)
    if dest is None:
        raise ValueError('清单存储路径无效。')
    manifest_obj = {
        'schema': 'm2_package_manifest_v1',
        'source_id': source.id,
        'manifest_version': int(source.package_manifest_version),
        'package_fingerprint': source.package_fingerprint,
        'attachments': [
            {
                'attachment_id': a.id,
                'filename': a.filename,
                'suffix': a.suffix,
                'mime_type': a.mime_type,
                'byte_size': int(a.byte_size),
                'sha256': a.sha256,
                'storage_key': a.storage_key,
                'sort_order': int(a.sort_order),
                'page_count': a.page_count,
            }
            for a in active_atts
        ],
    }
    raw = json.dumps(manifest_obj, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode('utf-8')
    dest.write_bytes(raw)
    return manifest_key, hashlib.sha256(raw).hexdigest(), len(raw)


def enqueue_package_extraction(
    session,
    source_id: str,
    *,
    private_dir: Path = PRIVATE,
    clock: Callable[[], datetime] = now,
) -> dict[str, Any]:
    """Freeze package manifest & enqueue an OCR extraction generation (returns immediately for HTTP 202)."""
    owner = request_owner.get() or 'legacy'
    src = session.scalar(
        select(ImportSource)
        .where(ImportSource.id == source_id, ImportSource.owner_id == owner)
        .with_for_update()
    )
    if src is None:
        raise KeyError('未找到该导入包。')
    if src.source_kind != 'package':
        raise ValueError('仅图片/扫描包支持异步识别入口。')
    if src.status in {'committed', 'cancelled'}:
        raise CommitConflictError('已提交或已取消的包不能启动识别。')

    active_atts = list(
        session.scalars(
            select(ImportSourceAttachment)
            .where(
                ImportSourceAttachment.owner_id == owner,
                ImportSourceAttachment.source_id == source_id,
                ImportSourceAttachment.active_in_manifest.is_(True),
            )
            .order_by(ImportSourceAttachment.sort_order.asc(), ImportSourceAttachment.created_at.asc())
        )
    )
    if not active_atts:
        raise ValueError('导入包尚未上传任何有效附件，无法封包识别。')

    # Verify all attachment files are present on disk before queuing
    for a in active_atts:
        fp = resolve_safe_storage_path(private_dir / 'ingestion', a.storage_key)
        if fp is None or not fp.is_file():
            src.storage_available = False
            raise CommitConflictError(f'附件原件缺失（{a.filename}），禁止启动识别，请按指纹补传。')

    fp_hash = compute_ordered_package_fingerprint(active_atts)
    # Serialize concurrent extractions for the same owner & ordered fingerprint
    session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:lock_key, 0))"),
        {'lock_key': f'm2_pkg_fp:{owner}:{fp_hash}'},
    )

    # Prevent duplicate import of another active/committed package with the exact same ordered fingerprint
    # (cancelled, retracted, failed, or fully expired packages are allowed to be re-imported)
    other_same_fp = list(
        session.scalars(
            select(ImportSource)
            .where(
                ImportSource.owner_id == owner,
                ImportSource.source_kind == 'package',
                ImportSource.id != source_id,
                ImportSource.package_fingerprint == fp_hash,
                ImportSource.status.in_(('extracting', 'review', 'blocked', 'committed')),
            )
            .order_by(ImportSource.created_at.desc())
        )
    )
    for dup_src in other_same_fp:
        if dup_src.status == 'committed':
            raise CommitConflictError(
                f'检测到相同有序附件指纹的已有导入包（{dup_src.filename}，ID={dup_src.id}，状态=committed），请直接查看已有包避免重复导入。'
            )
        has_live_att = session.scalar(
            select(ImportSourceAttachment.id)
            .where(
                ImportSourceAttachment.owner_id == owner,
                ImportSourceAttachment.source_id == dup_src.id,
                ImportSourceAttachment.active_in_manifest.is_(True),
                ImportSourceAttachment.storage_status != 'expired',
            )
            .limit(1)
        )
        if has_live_att is not None:
            raise CommitConflictError(
                f'检测到相同有序附件指纹的已有导入包（{dup_src.filename}，ID={dup_src.id}，状态={dup_src.status}），请直接复用已有包避免重复导入。'
            )

    src.package_fingerprint = fp_hash
    mv = int(src.package_manifest_version or 0)

    # Deduplicate repeated clicks on the exact same frozen manifest while queued/running
    existing_active = session.scalar(
        select(ImportExtractionJob)
        .where(
            ImportExtractionJob.owner_id == owner,
            ImportExtractionJob.source_id == source_id,
            ImportExtractionJob.manifest_fingerprint == fp_hash,
            ImportExtractionJob.status.in_(_ACTIVE_EXTRACTION_STATUSES),
            ImportExtractionJob.cancel_requested.is_(False),
        )
        .order_by(ImportExtractionJob.generation.desc())
        .limit(1)
    )
    if existing_active is not None:
        return {
            'source_id': src.id,
            'job_id': existing_active.id,
            'generation': int(existing_active.generation),
            'manifest_version': int(existing_active.manifest_version),
            'status': existing_active.status,
            'deduplicated': True,
        }

    manifest_key, manifest_sha, manifest_size = _write_frozen_manifest(src, active_atts, private_dir)
    src.storage_key = manifest_key
    src.sha256 = manifest_sha
    src.byte_size = manifest_size

    next_gen = int(src.extract_generation or 0) + 1
    src.extract_generation = next_gen
    src.status = 'extracting'

    known_pages = [a.page_count for a in active_atts]
    total_pages: int | None = sum(int(p) for p in known_pages) if all(p is not None for p in known_pages) else None
    cur_now = clock()
    job = ImportExtractionJob(
        id=uid(),
        owner_id=owner,
        source_id=source_id,
        generation=next_gen,
        manifest_version=mv,
        manifest_fingerprint=fp_hash,
        status='queued',
        completed_pages=0,
        total_pages=total_pages,
        failed_pages=[],
        page_results=[],
        cancel_requested=False,
        created_at=cur_now,
        updated_at=cur_now,
    )
    session.add(job)
    session.flush()
    signal_ocr_slot_ready()
    return {
        'source_id': src.id,
        'job_id': job.id,
        'generation': next_gen,
        'manifest_version': mv,
        'status': job.status,
        'deduplicated': False,
    }


def get_extraction_progress(session, source_id: str) -> dict[str, Any]:
    """Query extraction progress without requiring an existing parse version."""
    owner = request_owner.get() or 'legacy'
    src = session.scalar(
        select(ImportSource).where(ImportSource.id == source_id, ImportSource.owner_id == owner)
    )
    if src is None:
        raise KeyError('未找到该导入来源。')
    job = session.scalar(
        select(ImportExtractionJob)
        .where(ImportExtractionJob.owner_id == owner, ImportExtractionJob.source_id == source_id)
        .order_by(ImportExtractionJob.generation.desc())
        .limit(1)
    )
    if job is None:
        return {
            'source_id': src.id,
            'source_status': src.status,
            'generation': int(src.extract_generation or 0),
            'manifest_version': int(src.package_manifest_version or 0),
            'status': 'idle',
            'completed_pages': 0,
            'total_pages': None,
            'failed_pages': [],
            'error_code': None,
            'error_message': None,
            'cancel_requested': False,
            'updated_at': src.updated_at.isoformat() if src.updated_at else None,
        }
    return {
        'source_id': src.id,
        'source_status': src.status,
        'job_id': job.id,
        'generation': int(job.generation),
        'manifest_version': int(job.manifest_version),
        'status': job.status,
        'completed_pages': int(job.completed_pages or 0),
        'total_pages': job.total_pages,
        'failed_pages': list(job.failed_pages or []),
        'error_code': job.error_code,
        'error_message': job.error_message,
        'cancel_requested': bool(job.cancel_requested),
        'updated_at': job.updated_at.isoformat() if job.updated_at else None,
    }


def cancel_package_extraction(
    session,
    source_id: str,
    *,
    clock: Callable[[], datetime] = now,
) -> dict[str, Any]:
    """Cancel active extraction and return source to `'draft'` (NOT `'cancelled'`)."""
    owner = request_owner.get() or 'legacy'
    src = session.scalar(
        select(ImportSource)
        .where(ImportSource.id == source_id, ImportSource.owner_id == owner)
        .with_for_update()
    )
    if src is None:
        raise KeyError('未找到该导入来源。')
    job = session.scalar(
        select(ImportExtractionJob)
        .where(
            ImportExtractionJob.owner_id == owner,
            ImportExtractionJob.source_id == source_id,
            ImportExtractionJob.status.in_(_ACTIVE_EXTRACTION_STATUSES),
        )
        .order_by(ImportExtractionJob.generation.desc())
        .with_for_update()
        .limit(1)
    )
    cur_now = clock()
    if job is not None:
        job.cancel_requested = True
        job.updated_at = cur_now
        if job.status == 'queued' or (job.lease_until is None or job.lease_until < cur_now):
            job.status = 'cancelled'
            job.lease_token = None
            job.lease_owner = None
            job.lease_until = None
            job.finished_at = cur_now
            job.error_code = 'cancelled'
            job.error_message = '识别任务已取消。'
    if src.status == 'extracting':
        src.status = 'draft'
    session.flush()
    return {
        'ok': True,
        'source_id': src.id,
        'source_status': src.status,
        'generation': int(job.generation) if job else int(src.extract_generation or 0),
        'job_status': job.status if job else 'idle',
    }


def _claim_one_extraction_job(
    *,
    holder: str = _OCR_HOLDER_ID,
    lease_sec: int = DEFAULT_OCR_LEASE_SEC,
    source_id_filter: str | None = None,
    clock: Callable[[], datetime] = now,
) -> dict[str, Any] | None:
    """Short-tx atomic claim enforcing machine-wide OCR concurrency = 1."""
    tok = request_owner.set(None)
    try:
        with Session.begin() as s:
            got_lock = s.scalar(
                text("SELECT pg_try_advisory_xact_lock(hashtextextended('m2_ocr_slot_lock', 0))")
            )
            if not got_lock:
                return None

            cur_now = clock()
            # Enforce whole-machine concurrency = 1: if any job holds an active unexpired lease, wait.
            busy = s.scalar(
                select(ImportExtractionJob.id)
                .where(
                    ImportExtractionJob.status == 'running',
                    ImportExtractionJob.lease_until.is_not(None),
                    ImportExtractionJob.lease_until >= cur_now,
                )
                .limit(1)
            )
            if busy is not None:
                return None

            stmt = select(ImportExtractionJob).where(
                or_(
                    ImportExtractionJob.status == 'queued',
                    and_(
                        ImportExtractionJob.status == 'running',
                        or_(
                            ImportExtractionJob.lease_until.is_(None),
                            ImportExtractionJob.lease_until < cur_now,
                        ),
                    ),
                )
            )
            if source_id_filter:
                stmt = stmt.where(ImportExtractionJob.source_id == source_id_filter)
            job = s.scalar(
                stmt.order_by(ImportExtractionJob.created_at.asc())
                .with_for_update(skip_locked=True)
                .limit(1)
            )
            if job is None:
                return None

            src = s.scalar(
                select(ImportSource)
                .where(ImportSource.id == job.source_id, ImportSource.owner_id == job.owner_id)
                .with_for_update()
            )
            if src is None or job.cancel_requested or src.status != 'extracting' or int(src.extract_generation) != int(job.generation):
                job.status = 'cancelled'
                job.lease_token = None
                job.lease_owner = None
                job.lease_until = None
                job.finished_at = cur_now
                job.updated_at = cur_now
                job.error_code = 'cancelled_or_superseded'
                return None

            atts = list(
                s.scalars(
                    select(ImportSourceAttachment)
                    .where(
                        ImportSourceAttachment.owner_id == job.owner_id,
                        ImportSourceAttachment.source_id == job.source_id,
                        ImportSourceAttachment.active_in_manifest.is_(True),
                    )
                    .order_by(ImportSourceAttachment.sort_order.asc(), ImportSourceAttachment.created_at.asc())
                )
            )
            lease_token = uid()
            # On lease-expired re-claim, reset prior partial page results so retries never duplicate pages
            job.page_results = []
            job.failed_pages = []
            job.completed_pages = 0
            job.status = 'running'
            job.lease_token = lease_token
            job.lease_owner = holder
            job.lease_until = cur_now + timedelta(seconds=max(30, int(lease_sec)))
            if job.started_at is None:
                job.started_at = cur_now
            job.updated_at = cur_now
            return {
                'job_id': job.id,
                'owner_id': job.owner_id,
                'source_id': job.source_id,
                'generation': int(job.generation),
                'manifest_version': int(job.manifest_version),
                'manifest_fingerprint': job.manifest_fingerprint,
                'lease_token': lease_token,
                'currency_hint': src.currency_hint,
                'attachments': [
                    {
                        'attachment_id': a.id,
                        'storage_key': a.storage_key,
                        'filename': a.filename,
                        'suffix': a.suffix,
                    }
                    for a in atts
                ],
            }
    finally:
        request_owner.reset(tok)


def _is_extraction_fenced_cancelled(job_id: str, owner_id: str, lease_token: str) -> bool:
    tok = request_owner.set(owner_id)
    try:
        with Session() as s:
            job = s.scalar(
                select(ImportExtractionJob).where(
                    ImportExtractionJob.id == job_id,
                    ImportExtractionJob.owner_id == owner_id,
                )
            )
            if job is None:
                return True
            return bool(job.cancel_requested) or job.lease_token != lease_token or job.status != 'running'
    finally:
        request_owner.reset(tok)


def _record_page_progress_fenced(
    claimed: dict[str, Any],
    page_evt: dict[str, Any],
    *,
    lease_sec: int = DEFAULT_OCR_LEASE_SEC,
    clock: Callable[[], datetime] = now,
) -> bool:
    """Persist one page result only if (owner, source, generation, manifest_version, fingerprint, active unexpired lease, not cancelled) still match."""
    tok = request_owner.set(claimed['owner_id'])
    try:
        with Session.begin() as s:
            job = s.scalar(
                select(ImportExtractionJob)
                .where(
                    ImportExtractionJob.id == claimed['job_id'],
                    ImportExtractionJob.owner_id == claimed['owner_id'],
                )
                .with_for_update()
            )
            src = s.scalar(
                select(ImportSource)
                .where(
                    ImportSource.id == claimed['source_id'],
                    ImportSource.owner_id == claimed['owner_id'],
                )
                .with_for_update()
            )
            cur_now = clock()
            if (
                job is None
                or src is None
                or job.status != 'running'
                or job.cancel_requested
                or job.lease_token != claimed['lease_token']
                or job.lease_until is None
                or job.lease_until < cur_now
                or int(src.extract_generation) != int(claimed['generation'])
                or int(src.package_manifest_version or 0) != int(claimed['manifest_version'])
                or src.package_fingerprint != claimed['manifest_fingerprint']
            ):
                return False
            res_list = list(job.page_results or [])
            res_list.append(page_evt)
            job.page_results = res_list
            if page_evt.get('status') == 'failed':
                f_list = list(job.failed_pages or [])
                f_list.append({
                    'attachment_id': page_evt.get('attachment_id'),
                    'page_no': page_evt.get('page_no'),
                    'error_code': page_evt.get('error_code'),
                    'error_message': page_evt.get('error_message'),
                })
                job.failed_pages = f_list
            else:
                job.completed_pages = int(job.completed_pages or 0) + 1
            job.lease_until = cur_now + timedelta(seconds=max(30, int(lease_sec)))
            job.updated_at = cur_now
            return True
    finally:
        request_owner.reset(tok)


def _renew_lease_fenced(
    claimed: dict[str, Any],
    *,
    lease_sec: int = DEFAULT_OCR_LEASE_SEC,
    clock: Callable[[], datetime] = now,
) -> bool:
    tok = request_owner.set(claimed['owner_id'])
    try:
        with Session.begin() as s:
            job = s.scalar(
                select(ImportExtractionJob)
                .where(
                    ImportExtractionJob.id == claimed['job_id'],
                    ImportExtractionJob.owner_id == claimed['owner_id'],
                )
                .with_for_update()
            )
            cur_now = clock()
            if (
                job is None
                or job.status != 'running'
                or job.cancel_requested
                or job.lease_token != claimed['lease_token']
                or job.lease_until is None
                or job.lease_until < cur_now
            ):
                return False
            job.lease_until = cur_now + timedelta(seconds=max(30, int(lease_sec)))
            job.updated_at = cur_now
            return True
    finally:
        request_owner.reset(tok)


def run_one_extraction_job(
    *,
    private_dir: Path = PRIVATE,
    source_id_filter: str | None = None,
    ocr_exec_fn: Callable[..., dict[str, Any]] | None = None,
    stop: ThreadEvent | None = None,
    clock: Callable[[], datetime] = now,
) -> bool:
    """Claim and run at most one OCR extraction job (DB released during subprocess execution)."""
    claimed = _claim_one_extraction_job(source_id_filter=source_id_filter, clock=clock)
    if claimed is None:
        return False

    # Resolve server-side attachment paths outside DB transaction
    att_specs: list[dict[str, Any]] = []
    for a in claimed['attachments']:
        fp = resolve_safe_storage_path(private_dir / 'ingestion', a['storage_key'])
        att_specs.append({
            'attachment_id': a['attachment_id'],
            'path': str(fp) if fp else '',
        })

    def _on_page(evt: dict[str, Any]) -> None:
        _record_page_progress_fenced(claimed, evt, clock=clock)

    def _cancel_chk() -> bool:
        if stop is not None and stop.is_set():
            return True
        return _is_extraction_fenced_cancelled(claimed['job_id'], claimed['owner_id'], claimed['lease_token'])

    def _on_hb() -> None:
        _renew_lease_fenced(claimed, clock=clock)

    # Execute OCR subprocess strictly outside any DB transaction!
    outcome = run_ocr_extraction_subprocess(
        att_specs,
        on_page_result=_on_page,
        on_heartbeat=_on_hb,
        cancel_check=_cancel_chk,
        ocr_exec_fn=ocr_exec_fn,
    )

    # Short-tx fenced final publish (verifies owner, generation, manifest, active unexpired lease!)
    tok = request_owner.set(claimed['owner_id'])
    try:
        with Session.begin() as s:
            job = s.scalar(
                select(ImportExtractionJob)
                .where(
                    ImportExtractionJob.id == claimed['job_id'],
                    ImportExtractionJob.owner_id == claimed['owner_id'],
                )
                .with_for_update()
            )
            src = s.scalar(
                select(ImportSource)
                .where(
                    ImportSource.id == claimed['source_id'],
                    ImportSource.owner_id == claimed['owner_id'],
                )
                .with_for_update()
            )
            if job is None or src is None:
                return True
            cur_now = clock()
            # If lease was lost/expired or superseded by a newer generation/manifest, DO NOT touch job or src!
            lease_lost = (
                job.status != 'running'
                or job.lease_token != claimed['lease_token']
                or job.lease_until is None
                or job.lease_until < cur_now
                or int(src.extract_generation) != int(claimed['generation'])
                or int(src.package_manifest_version or 0) != int(claimed['manifest_version'])
                or src.package_fingerprint != claimed['manifest_fingerprint']
            )
            if lease_lost:
                return True

            if job.cancel_requested or outcome.get('cancelled'):
                job.status = 'cancelled'
                job.lease_token = None
                job.lease_owner = None
                job.lease_until = None
                job.finished_at = cur_now
                job.updated_at = cur_now
                job.error_code = 'cancelled'
                if src.status == 'extracting' and int(src.extract_generation) == int(claimed['generation']):
                    src.status = 'draft'
                return True

            pages = list(outcome.get('pages') or [])
            failed_pages = list(outcome.get('failed_pages') or [])
            if not outcome.get('ok') or (pages and len(failed_pages) == len(pages)):
                job.status = 'failed'
                job.lease_token = None
                job.lease_owner = None
                job.lease_until = None
                job.finished_at = cur_now
                job.updated_at = cur_now
                job.error_code = outcome.get('error_code') or 'ocr_failed'
                job.error_message = str(outcome.get('error_message') or '识别失败，请重试或人工核对。')[:300]
                src.status = 'failed'
                return True

            parsed = parse_ocr_pages_to_candidates(pages, default_currency=claimed.get('currency_hint'))
            next_vno = int(src.latest_version_no or 0) + 1
            verdict = 'blocked' if parsed['hard_blocks'] else 'review'

            pv_id = uid()
            cov = {'trade': 0, 'verification': 0, 'excluded': 0, 'unresolved': 0}
            for r in parsed['rows']:
                rk = str(r.get('role') or 'unresolved')
                cov[rk] = cov.get(rk, 0) + 1

            pv = ImportParseVersion(
                id=pv_id,
                owner_id=claimed['owner_id'],
                source_id=src.id,
                version_no=next_vno,
                extractor_layer='L2',
                extractor_name='m2_ocr_package',
                rule_version='m2.1',
                verdict=verdict,
                l1_certified=False,
                preview_digest='',
                coverage_counts=cov,
                sections=[],
                notes=['OCR 识别结果必须经人工对照原图核对确认后再提交。'],
                hard_blocks=parsed['hard_blocks'],
                warnings=parsed['warnings'],
                account_candidates=[],
                balance_checks={},
                manual_edits=[],
                metadata_summary={
                    'manifest_version': claimed['manifest_version'],
                    'manifest_fingerprint': claimed['manifest_fingerprint'],
                    'extract_generation': claimed['generation'],
                    'statement_kind': parsed['statement_kind'],
                    'currencies_found': parsed['currencies_found'],
                    'overlap_candidates': parsed['overlap_candidates'],
                    'extractor_hard_blocks': [
                        b for b in (parsed['hard_blocks'] or [])
                        if isinstance(b, dict) and b.get('code') != 'unresolved_image_overlap'
                    ],
                    'weights_available': bool(outcome.get('weights_available')),
                    'failed_pages': failed_pages,
                    'attachments_frozen': [a['attachment_id'] for a in claimed['attachments']],
                },
            )
            s.add(pv)
            s.flush()

            for r in parsed['rows']:
                s.add(
                    ImportSourceRow(
                        id=uid(),
                        owner_id=claimed['owner_id'],
                        source_id=src.id,
                        parse_version_id=pv_id,
                        row_index=int(r['row_index']),
                        section_name=str(r.get('section_name') or 'ocr'),
                        locator=dict(r.get('locator') or {}),
                        raw_text=str(r.get('raw_text') or ''),
                        raw_data=dict(r.get('raw_data') or {}),
                        role=str(r.get('role') or 'unresolved'),
                        role_reason=str(r.get('role_reason') or ''),
                        included=bool(r.get('included')),
                        external_ref=str(r.get('external_ref') or ''),
                        kind=str(r.get('kind') or ''),
                        symbol=str(r.get('symbol') or ''),
                        trade_currency=str(r.get('trade_currency') or ''),
                        settle_currency=str(r.get('settle_currency') or ''),
                        quantity=r.get('quantity'),
                        price=r.get('price'),
                        gross_amount=r.get('gross_amount'),
                        net_amount=r.get('net_amount'),
                        fee=r.get('fee'),
                        fee_currency=str(r.get('fee_currency') or ''),
                        fee_missing=bool(r.get('fee_missing')),
                        fee_source=str(r.get('fee_source') or 'missing'),
                        raw_occurred_at=str(r.get('raw_occurred_at') or ''),
                        has_explicit_tz=bool(r.get('has_explicit_tz')),
                        raw_local_dt=str(r.get('raw_local_dt') or ''),
                        time_precision=str(r.get('time_precision') or 'unknown'),
                        occurred_at_utc=r.get('occurred_at_utc'),
                        issues=list(r.get('issues') or []),
                        warnings=list(r.get('warnings') or []),
                    )
                )

            src.latest_version_no = next_vno
            src.status = 'blocked' if verdict == 'blocked' else 'review'
            all_degraded = bool(pages) and all(p.get('status') == 'degraded_manual_review' for p in pages)
            if all_degraded:
                job.status = 'failed'
                job.error_code = 'ocr_weights_missing'
                job.error_message = '缺少本地离线 OCR 权重或初始化失败，请检查权重后重试或对照原图人工补录。'
            elif failed_pages:
                job.status = 'partial'
                job.error_code = 'ocr_partial_pages_failed'
                job.error_message = f'有 {len(failed_pages)} 页识别失败，请重试失败页或人工核对。'
            elif not parsed['rows']:
                job.status = 'failed'
                job.error_code = 'ocr_zero_rows_extracted'
                job.error_message = '整包未识别出任何候选行，请检查原图或对照原图人工补录。'
            else:
                job.status = 'succeeded'
                job.error_code = None
                job.error_message = None
            job.lease_token = None
            job.lease_owner = None
            job.lease_until = None
            job.finished_at = cur_now
            job.updated_at = cur_now
            return True
    finally:
        request_owner.reset(tok)


def run_ocr_slot_loop(stop: ThreadEvent) -> None:
    """On-demand single-concurrency M2 OCR extraction consumer loop."""
    while not stop.is_set():
        try:
            did_work = run_one_extraction_job(stop=stop)
            if did_work:
                continue
        except Exception:
            log.exception('M2 OCR extraction slot iteration failed; retrying after backoff.')
            stop.wait(3.0)
            continue
        _OCR_WAKE_EVENT.wait(timeout=2.0)
        _OCR_WAKE_EVENT.clear()
