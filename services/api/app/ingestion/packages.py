"""M2 multi-attachment package management, safe original attachment serving,
derived snapshot drafts, and post-commit/cancel orphan cleanup.

Strict invariants:
- Single `ImportSource` is the package draft root (`source_kind='package'`).
- Package dedup uses ordered content fingerprint `(sha256, suffix)` ONLY (no random IDs/timestamps).
- Enforces package budgets (10 attachments, 50 MiB total, 40 pages total); rejects SVG & forged MIME.
- Original attachment endpoint verifies owner, source/derived-parent lineage, manifest membership,
  actual magic bytes; serves ONLY PNG/JPEG/WebP inline (`X-Content-Type-Options: nosniff`); PDF download-only.
- Atomic temp-file write -> verify byte_size & sha256 -> no-overwrite rename; cleanup verifies zero references.
"""
from __future__ import annotations

from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
from typing import Any

from sqlalchemy import select

from ..config import PRIVATE
from ..db import Audit, now, request_owner, uid
from .committer import CommitConflictError
from .models import (
    ImportCommitGroup,
    ImportExtractionJob,
    ImportParseVersion,
    ImportSource,
    ImportSourceAttachment,
    ImportSourceRow,
)
from .platforms import resolve_platform_hint
from .security import (
    INLINE_IMAGE_MIME_BY_SUFFIX,
    L0Error,
    MAX_PACKAGE_ATTACHMENTS,
    MAX_PACKAGE_BYTES,
    MAX_PACKAGE_PAGES,
    detect_verified_media_mime,
    resolve_safe_storage_path,
    validate_and_inspect_upload,
)


def compute_ordered_package_fingerprint(attachments: list[ImportSourceAttachment]) -> str:
    """Deterministic ordered content fingerprint (excludes random IDs and timestamps)."""
    active = sorted(
        [a for a in attachments if a.active_in_manifest],
        key=lambda a: (int(a.sort_order), a.created_at.isoformat() if a.created_at else '', a.id),
    )
    parts = [f'{a.sha256}:{a.suffix.lower()}:{int(a.byte_size)}' for a in active]
    return hashlib.sha256('|'.join(parts).encode('utf-8')).hexdigest()


def _write_verified_file_atomic(target_dir: Path, storage_key: str, blob: bytes, expected_sha256: str) -> Path:
    """Write temp file in same dir -> verify byte_size & sha256 -> exclusive os.link no-overwrite placement."""
    target_dir.mkdir(parents=True, exist_ok=True)
    dest = resolve_safe_storage_path(target_dir, storage_key)
    if dest is None:
        raise L0Error('附件存储路径无效。', code='l0_bad_storage_path')
    dest.parent.mkdir(parents=True, exist_ok=True)

    tmp_path = dest.parent / f'.t_{uid().replace("-", "")[:12]}.tmp'
    try:
        with tmp_path.open('wb') as f:
            f.write(blob)
            f.flush()
        if tmp_path.stat().st_size != len(blob):
            raise L0Error('写入临时文件字节数核验失败。', code='l0_write_verify_failed')
        if hashlib.sha256(tmp_path.read_bytes()).hexdigest() != expected_sha256:
            raise L0Error('写入临时文件指纹核验失败。', code='l0_write_verify_failed')
        try:
            os.link(tmp_path, dest)
        except FileExistsError:
            if (
                dest.is_file()
                and dest.stat().st_size == len(blob)
                and hashlib.sha256(dest.read_bytes()).hexdigest() == expected_sha256
            ):
                return dest
            raise CommitConflictError('目标存储文件已存在且内容不一致。') from None
        return dest
    finally:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass


def _serialize_attachment(att: ImportSourceAttachment) -> dict[str, Any]:
    return {
        'id': att.id,
        'source_id': att.source_id,
        'filename': att.filename,
        'suffix': att.suffix,
        'mime_type': att.mime_type,
        'byte_size': int(att.byte_size),
        'sha256': att.sha256,
        'storage_status': att.storage_status,
        'page_count': att.page_count,
        'width': att.width,
        'height': att.height,
        'sort_order': int(att.sort_order),
        'active_in_manifest': bool(att.active_in_manifest),
        'created_at': att.created_at.isoformat() if att.created_at else None,
    }


def list_source_attachments(session, source_id: str) -> list[dict[str, Any]]:
    owner = request_owner.get() or 'legacy'
    src = session.scalar(
        select(ImportSource).where(ImportSource.id == source_id, ImportSource.owner_id == owner)
    )
    if src is None:
        raise KeyError('未找到该导入来源。')
    if src.source_kind == 'derived_snapshot' and src.parent_source_id:
        # Derived snapshot references frozen parent attachments read-only!
        atts = list(
            session.scalars(
                select(ImportSourceAttachment)
                .where(
                    ImportSourceAttachment.owner_id == owner,
                    ImportSourceAttachment.source_id == src.parent_source_id,
                )
                .order_by(ImportSourceAttachment.sort_order.asc(), ImportSourceAttachment.created_at.asc())
            )
        )
        return [_serialize_attachment(a) for a in atts]
    atts = list(
        session.scalars(
            select(ImportSourceAttachment)
            .where(
                ImportSourceAttachment.owner_id == owner,
                ImportSourceAttachment.source_id == source_id,
            )
            .order_by(ImportSourceAttachment.sort_order.asc(), ImportSourceAttachment.created_at.asc())
        )
    )
    return [_serialize_attachment(a) for a in atts]


def create_package_source(
    session,
    *,
    title: str | None = None,
    platform_hint: str | None = None,
    currency_hint: str | None = None,
) -> dict[str, Any]:
    """Create an empty multi-attachment package source draft (ZERO financial Accounts created)."""
    owner = request_owner.get() or 'legacy'
    plat = resolve_platform_hint(platform_hint)
    cur = str(currency_hint or '').strip().upper() or None
    src_id = uid()
    pkg_name = str(title or '').strip()[:120] or f'账单图片包_{now().strftime("%Y%m%d_%H%M%S")}'
    src = ImportSource(
        id=src_id,
        owner_id=owner,
        source_kind='package',
        filename=pkg_name,
        suffix='.pkg',
        mime_hint='application/vnd.portfolio.package+json',
        sha256=hashlib.sha256(f'empty:{src_id}'.encode('utf-8')).hexdigest(),
        byte_size=0,
        storage_key=f'{src_id}_manifest_v0.json',
        storage_available=True,
        package_manifest_version=0,
        package_fingerprint=None,
        extract_generation=0,
        platform_hint_display=plat['display_name'],
        platform_id=plat['platform_id'],
        platform_display=plat['display_name'],
        currency_hint=cur,
        status='draft',
        latest_version_no=0,
        selected_mode='record_only',
    )
    session.add(src)
    session.flush()
    session.add(Audit(owner_id=owner, action='ingestion_package_create', target=src.id, details={'filename': pkg_name}))
    return {
        'id': src.id,
        'source_kind': src.source_kind,
        'filename': src.filename,
        'status': src.status,
        'package_manifest_version': src.package_manifest_version,
        'platform_display': src.platform_display,
        'currency_hint': src.currency_hint,
        'attachments': [],
    }


def add_package_attachment(
    session,
    source_id: str,
    *,
    filename: str,
    blob: bytes,
    private_dir: Path = PRIVATE,
) -> dict[str, Any]:
    """Upload one verified image/PDF attachment into a package source draft."""
    owner = request_owner.get() or 'legacy'
    src = session.scalar(
        select(ImportSource)
        .where(ImportSource.id == source_id, ImportSource.owner_id == owner)
        .with_for_update()
    )
    if src is None:
        raise KeyError('未找到该导入包草稿。')
    if src.source_kind != 'package':
        raise ValueError('仅支持向图片/扫描包来源添加附件。')
    if src.status == 'extracting':
        raise CommitConflictError('当前包正在识别中，请先取消识别后再补图或调整附件。')
    if src.status in {'committed', 'cancelled'}:
        raise CommitConflictError('已提交或已取消的包不能修改附件。')

    info = validate_and_inspect_upload(filename, blob)
    mime_type = detect_verified_media_mime(info['suffix'], blob)

    existing_atts = list(
        session.scalars(
            select(ImportSourceAttachment)
            .where(
                ImportSourceAttachment.owner_id == owner,
                ImportSourceAttachment.source_id == source_id,
            )
            .order_by(ImportSourceAttachment.sort_order.asc())
        )
    )
    active_atts = [a for a in existing_atts if a.active_in_manifest]
    if len(active_atts) + 1 > MAX_PACKAGE_ATTACHMENTS:
        raise L0Error(f'单个导入包最多支持 {MAX_PACKAGE_ATTACHMENTS} 个附件，请拆包上传。', code='l0_package_max_files')

    new_total_bytes = sum(int(a.byte_size) for a in active_atts) + int(info['byte_size'])
    if new_total_bytes > MAX_PACKAGE_BYTES:
        raise L0Error('单个导入包总大小超过 50 MiB 上限，请拆包上传。', code='l0_package_max_bytes')

    att_pages = int(info.get('page_count') or 1)
    new_total_pages = sum(int(a.page_count or 1) for a in active_atts) + att_pages
    if new_total_pages > MAX_PACKAGE_PAGES:
        raise L0Error(f'单个导入包总页数超过 {MAX_PACKAGE_PAGES} 页上限，请拆包上传。', code='l0_package_max_pages')

    att_id = uid()
    storage_key = f'{source_id}_{att_id}{info["suffix"]}'
    _write_verified_file_atomic(private_dir / 'ingestion', storage_key, blob, info['sha256'])

    next_order = (max((int(a.sort_order) for a in active_atts), default=-1) + 1)
    att = ImportSourceAttachment(
        id=att_id,
        owner_id=owner,
        source_id=source_id,
        filename=info['filename'],
        suffix=info['suffix'],
        mime_type=mime_type,
        byte_size=int(info['byte_size']),
        sha256=info['sha256'],
        storage_key=storage_key,
        storage_status='active',
        page_count=att_pages,
        width=info.get('width'),
        height=info.get('height'),
        sort_order=next_order,
        active_in_manifest=True,
    )
    session.add(att)
    existing_atts.append(att)

    src.package_manifest_version = int(src.package_manifest_version or 0) + 1
    src.package_fingerprint = compute_ordered_package_fingerprint(existing_atts)
    src.byte_size = new_total_bytes
    if src.status in {'review', 'blocked', 'failed'}:
        src.status = 'draft'
    session.flush()
    return {
        'attachment': _serialize_attachment(att),
        'package_manifest_version': src.package_manifest_version,
        'package_fingerprint': src.package_fingerprint,
        'total_attachments': len(active_atts) + 1,
        'total_bytes': new_total_bytes,
        'total_pages': new_total_pages,
    }


def remove_package_attachment(session, source_id: str, attachment_id: str) -> dict[str, Any]:
    owner = request_owner.get() or 'legacy'
    src = session.scalar(
        select(ImportSource)
        .where(ImportSource.id == source_id, ImportSource.owner_id == owner)
        .with_for_update()
    )
    if src is None:
        raise KeyError('未找到该导入包草稿。')
    if src.status == 'extracting':
        raise CommitConflictError('当前包正在识别中，请先取消识别后再删除附件。')
    if src.status in {'committed', 'cancelled'}:
        raise CommitConflictError('已提交或已取消的包不能修改附件。')

    att = session.scalar(
        select(ImportSourceAttachment).where(
            ImportSourceAttachment.id == attachment_id,
            ImportSourceAttachment.source_id == source_id,
            ImportSourceAttachment.owner_id == owner,
        )
    )
    if att is None:
        raise KeyError('未找到该附件。')
    att.active_in_manifest = False

    all_atts = list(
        session.scalars(
            select(ImportSourceAttachment).where(
                ImportSourceAttachment.owner_id == owner,
                ImportSourceAttachment.source_id == source_id,
            )
        )
    )
    src.package_manifest_version = int(src.package_manifest_version or 0) + 1
    src.package_fingerprint = compute_ordered_package_fingerprint(all_atts)
    src.byte_size = sum(int(a.byte_size) for a in all_atts if a.active_in_manifest)
    if src.status in {'review', 'blocked', 'failed'}:
        src.status = 'draft'
    session.flush()
    return {
        'ok': True,
        'attachment_id': attachment_id,
        'package_manifest_version': src.package_manifest_version,
        'package_fingerprint': src.package_fingerprint,
    }


def reorder_package_attachments(session, source_id: str, ordered_ids: list[str]) -> dict[str, Any]:
    owner = request_owner.get() or 'legacy'
    src = session.scalar(
        select(ImportSource)
        .where(ImportSource.id == source_id, ImportSource.owner_id == owner)
        .with_for_update()
    )
    if src is None:
        raise KeyError('未找到该导入包草稿。')
    if src.status == 'extracting':
        raise CommitConflictError('当前包正在识别中，请先取消识别后再调整顺序。')
    if src.status in {'committed', 'cancelled'}:
        raise CommitConflictError('已提交或已取消的包不能调整顺序。')

    all_atts = list(
        session.scalars(
            select(ImportSourceAttachment).where(
                ImportSourceAttachment.owner_id == owner,
                ImportSourceAttachment.source_id == source_id,
            )
        )
    )
    active_by_id = {a.id: a for a in all_atts if a.active_in_manifest}
    if set(ordered_ids) != set(active_by_id.keys()) or len(ordered_ids) != len(active_by_id):
        raise ValueError('调序列表必须与当前有效附件集合完全一致。')
    for idx, aid in enumerate(ordered_ids):
        active_by_id[aid].sort_order = idx

    src.package_manifest_version = int(src.package_manifest_version or 0) + 1
    src.package_fingerprint = compute_ordered_package_fingerprint(all_atts)
    if src.status in {'review', 'blocked', 'failed'}:
        src.status = 'draft'
    session.flush()
    return {
        'ok': True,
        'package_manifest_version': src.package_manifest_version,
        'package_fingerprint': src.package_fingerprint,
        'ordered_ids': ordered_ids,
    }


def resolve_attachment_original(
    session,
    source_id: str,
    attachment_id: str,
    *,
    private_dir: Path = PRIVATE,
) -> dict[str, Any]:
    """Resolve & verify an attachment original file strictly by owner + source/derived-parent lineage."""
    owner = request_owner.get() or 'legacy'
    src = session.scalar(
        select(ImportSource).where(ImportSource.id == source_id, ImportSource.owner_id == owner)
    )
    if src is None:
        raise KeyError('未找到该导入来源。')

    lookup_source_id = src.id
    allowed_att_ids: set[str] | None = None
    if src.source_kind == 'derived_snapshot':
        if not src.parent_source_id or not src.parent_commit_group_id:
            raise PermissionError('派生草稿缺少父提交组绑定，拒绝访问附件。')
        parent_grp = session.scalar(
            select(ImportCommitGroup).where(
                ImportCommitGroup.id == src.parent_commit_group_id,
                ImportCommitGroup.owner_id == owner,
                ImportCommitGroup.source_id == src.parent_source_id,
            )
        )
        if parent_grp is None:
            raise PermissionError('派生草稿绑定的父提交组不存在或无权访问。')
        archived_list = parent_grp.archived_attachments or []
        allowed_att_ids = {str(item.get('attachment_id') or '') for item in archived_list if isinstance(item, dict)}
        if attachment_id not in allowed_att_ids:
            raise PermissionError('派生草稿仅可只读访问父提交组冻结版本所引用的附件。')
        lookup_source_id = src.parent_source_id

    att = session.scalar(
        select(ImportSourceAttachment).where(
            ImportSourceAttachment.id == attachment_id,
            ImportSourceAttachment.source_id == lookup_source_id,
            ImportSourceAttachment.owner_id == owner,
        )
    )
    if att is None:
        raise KeyError('未找到该附件或无权访问。')
    if att.storage_status == 'expired':
        raise FileNotFoundError('该历史草稿附件原件已过期清理（仅保留指纹记录）。')

    # Prefer archived uploads copy if archived, else active ingestion draft copy
    fp: Path | None = None
    if att.archived_storage_key:
        cand = resolve_safe_storage_path(private_dir / 'uploads', att.archived_storage_key)
        if cand and cand.is_file():
            fp = cand
    if fp is None:
        cand = resolve_safe_storage_path(private_dir / 'ingestion', att.storage_key)
        if cand and cand.is_file():
            fp = cand
    if fp is None:
        raise FileNotFoundError('附件原件缺失，无法打开，请按指纹补传或核对恢复档案。')

    blob = fp.read_bytes()
    if len(blob) != int(att.byte_size) or hashlib.sha256(blob).hexdigest() != att.sha256:
        raise CommitConflictError('附件原件大小或内容指纹已变化，已拒绝打开。')

    verified_mime = detect_verified_media_mime(att.suffix, blob)
    inline = verified_mime in set(INLINE_IMAGE_MIME_BY_SUFFIX.values())
    return {
        'path': fp,
        'filename': att.filename,
        'mime_type': verified_mime,
        'inline': inline,
        'sha256': att.sha256,
    }


def cleanup_expired_draft_attachments(
    session,
    source_id: str,
    *,
    private_dir: Path = PRIVATE,
) -> dict[str, Any]:
    """Clean up unreferenced draft-only attachments after commit or cancel while preserving shared ones."""
    owner = request_owner.get() or 'legacy'
    src = session.scalar(
        select(ImportSource).where(ImportSource.id == source_id, ImportSource.owner_id == owner)
    )
    if src is None or src.status not in {'committed', 'cancelled'}:
        return {'cleaned': 0, 'preserved': 0}

    atts = list(
        session.scalars(
            select(ImportSourceAttachment).where(
                ImportSourceAttachment.owner_id == owner,
                ImportSourceAttachment.source_id == source_id,
            )
        )
    )
    # Build referenced storage_key set across ALL commit groups, other active drafts, derived refs, and running extractions
    referenced_keys: set[str] = set()
    for grp in session.scalars(select(ImportCommitGroup).where(ImportCommitGroup.owner_id == owner)):
        for item in (grp.archived_attachments or []):
            if isinstance(item, dict) and item.get('storage_key'):
                referenced_keys.add(str(item['storage_key']))
    for other_att in session.scalars(
        select(ImportSourceAttachment)
        .join(ImportSource, (ImportSource.id == ImportSourceAttachment.source_id) & (ImportSource.owner_id == ImportSourceAttachment.owner_id))
        .where(
            ImportSourceAttachment.owner_id == owner,
            ImportSourceAttachment.source_id != source_id,
            ImportSource.status.in_(('draft', 'extracting', 'review', 'blocked', 'committed')),
        )
    ):
        referenced_keys.add(other_att.storage_key)

    cleaned = 0
    preserved = 0
    for att in atts:
        is_removable = (src.status == 'cancelled' and att.archived_storage_key is None) or (
            src.status == 'committed' and not att.active_in_manifest and att.archived_storage_key is None
        )
        if not is_removable:
            preserved += 1
            continue
        if att.storage_key in referenced_keys:
            preserved += 1
            continue
        fp = resolve_safe_storage_path(private_dir / 'ingestion', att.storage_key)
        if fp and fp.is_file():
            try:
                fp.unlink(missing_ok=True)
            except OSError:
                pass
        att.storage_status = 'expired'
        cleaned += 1

    session.flush()
    return {'cleaned': cleaned, 'preserved': preserved}


def create_derived_snapshot_draft(
    session,
    parent_commit_group_id: str,
    *,
    currency_hint: str | None = None,
) -> dict[str, Any]:
    """Derive a snapshot-only draft from an already committed mixed-statement trade group (no re-upload)."""
    owner = request_owner.get() or 'legacy'
    parent_grp = session.scalar(
        select(ImportCommitGroup).where(
            ImportCommitGroup.id == parent_commit_group_id,
            ImportCommitGroup.owner_id == owner,
        )
    )
    if parent_grp is None:
        raise KeyError('未找到父提交组。')
    if parent_grp.status != 'committed':
        raise CommitConflictError('父提交组已撤销，无法派生持仓快照草稿。')
    if parent_grp.write_mode == 'manual_snapshot':
        raise ValueError('快照提交组不能再次派生快照草稿。')

    parent_src = session.scalar(
        select(ImportSource).where(
            ImportSource.id == parent_grp.source_id,
            ImportSource.owner_id == owner,
        )
    )
    parent_pv = session.scalar(
        select(ImportParseVersion).where(
            ImportParseVersion.id == parent_grp.parse_version_id,
            ImportParseVersion.owner_id == owner,
        )
    )
    if parent_src is None or parent_pv is None:
        raise KeyError('父来源或解析版本缺失。')

    # Dedup derived draft by (parent_source_id, parent_parse_version_id, parent_commit_group_id)
    existing = session.scalar(
        select(ImportSource).where(
            ImportSource.owner_id == owner,
            ImportSource.source_kind == 'derived_snapshot',
            ImportSource.parent_commit_group_id == parent_grp.id,
            ImportSource.status.in_(('draft', 'review', 'blocked', 'committed')),
        )
    )
    if existing is not None:
        return {
            'id': existing.id,
            'source_kind': existing.source_kind,
            'parent_source_id': existing.parent_source_id,
            'parent_commit_group_id': existing.parent_commit_group_id,
            'status': existing.status,
            'deduplicated': True,
        }

    derived_id = uid()
    derived_fp = hashlib.sha256(
        f'derived_snapshot|{owner}|{parent_src.id}|{parent_pv.id}|{parent_grp.id}'.encode('utf-8')
    ).hexdigest()
    eff_cur = str(currency_hint or parent_src.currency_hint or '').strip().upper() or None
    derived_src = ImportSource(
        id=derived_id,
        owner_id=owner,
        source_kind='derived_snapshot',
        filename=f'{parent_src.filename}（派生持仓快照）'[:255],
        suffix=parent_src.suffix,
        mime_hint=parent_src.mime_hint,
        sha256=derived_fp,
        byte_size=parent_src.byte_size,
        storage_key=parent_src.storage_key,
        storage_available=True,
        package_manifest_version=parent_src.package_manifest_version,
        package_fingerprint=derived_fp,
        parent_source_id=parent_src.id,
        parent_parse_version_id=parent_pv.id,
        parent_commit_group_id=parent_grp.id,
        platform_hint_display=parent_src.platform_hint_display,
        platform_id=parent_src.platform_id,
        platform_display=parent_src.platform_display,
        currency_hint=eff_cur,
        status='review',
        latest_version_no=1,
        selected_mode='manual_snapshot',
    )
    session.add(derived_src)
    session.flush()

    # Copy snapshot candidate rows from parent parse version into derived parse version v1
    parent_rows = list(
        session.scalars(
            select(ImportSourceRow)
            .where(
                ImportSourceRow.owner_id == owner,
                ImportSourceRow.parse_version_id == parent_pv.id,
            )
            .order_by(ImportSourceRow.row_index.asc())
        )
    )
    snap_rows = [r for r in parent_rows if r.kind == 'HOLDING_SNAPSHOT' or (isinstance(r.raw_data, dict) and r.raw_data.get('line_kind') == 'holding_snapshot')]
    pv_id = uid()
    pv = ImportParseVersion(
        id=pv_id,
        owner_id=owner,
        source_id=derived_id,
        version_no=1,
        extractor_layer=parent_pv.extractor_layer,
        extractor_name='derived_snapshot',
        rule_version='m2.1',
        verdict='review',
        l1_certified=False,
        preview_digest='',
        coverage_counts={'trade': len(snap_rows), 'verification': 0, 'excluded': 0, 'unresolved': 0},
        sections=[],
        notes=['由已提交交易包派生，仅引用已归档父附件，提交快照前请选择币种匹配的真实账户。'],
        hard_blocks=[],
        warnings=[],
        account_candidates=[],
        balance_checks={},
        manual_edits=[],
        metadata_summary={
            'derived_from_commit_group_id': parent_grp.id,
            'parent_source_id': parent_src.id,
            'parent_parse_version_id': parent_pv.id,
            'manifest_version': parent_src.package_manifest_version,
        },
    )
    session.add(pv)
    session.flush()

    for idx, sr in enumerate(snap_rows):
        session.add(
            ImportSourceRow(
                id=uid(),
                owner_id=owner,
                source_id=derived_id,
                parse_version_id=pv_id,
                row_index=idx,
                section_name='derived_snapshot',
                locator=dict(sr.locator or {}),
                raw_text=sr.raw_text,
                raw_data=dict(sr.raw_data or {}),
                role=sr.role,
                role_reason=sr.role_reason,
                included=(sr.role == 'trade'),
                external_ref='',
                kind='HOLDING_SNAPSHOT',
                symbol=sr.symbol,
                trade_currency=sr.trade_currency,
                settle_currency=sr.settle_currency,
                quantity=sr.quantity,
                price=sr.price,
                gross_amount=sr.gross_amount,
                net_amount=sr.net_amount,
                fee=None,
                fee_currency='',
                fee_missing=False,
                fee_source='missing',
                raw_occurred_at=sr.raw_occurred_at,
                has_explicit_tz=sr.has_explicit_tz,
                raw_local_dt=sr.raw_local_dt,
                time_precision=sr.time_precision,
                occurred_at_utc=sr.occurred_at_utc,
                issues=list(sr.issues or []),
                warnings=list(sr.warnings or []),
            )
        )
    session.flush()
    return {
        'id': derived_src.id,
        'source_kind': derived_src.source_kind,
        'parent_source_id': derived_src.parent_source_id,
        'parent_commit_group_id': derived_src.parent_commit_group_id,
        'status': derived_src.status,
        'snapshot_row_count': len(snap_rows),
        'deduplicated': False,
    }
