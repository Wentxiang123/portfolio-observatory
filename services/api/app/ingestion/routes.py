"""FastAPI routes for M1a unified bill ingestion & review workbench (`/api/ingestion/...`)."""
from __future__ import annotations

from contextlib import ExitStack
from typing import Any

from fastapi import APIRouter, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from ..config import PRIVATE
from ..db import Session
from ..news_desk import require_active_owner
from .committer import CommitConflictError, cancel_source_draft, commit_source_draft, preview_source_draft, retract_commit_group
from .generic_table import MAPPABLE_FIELDS
from .models import ImportCommitGroup, ImportSource
from .ocr_runner import check_ocr_weights_offline
from .ocr_slot import cancel_package_extraction, enqueue_package_extraction, get_extraction_progress
from .packages import (
    add_package_attachment,
    create_derived_snapshot_draft,
    create_package_source,
    list_source_attachments,
    remove_package_attachment,
    reorder_package_attachments,
    resolve_attachment_original,
)
from .pipeline import (
    apply_source_mapping,
    create_source_draft,
    get_source_detail,
    list_sources,
    reparse_source_draft,
    update_source_review,
)
from .platforms import suggest_platforms
from .security import L0Error, MAX_RAW_BYTES, resolve_safe_storage_path

router = APIRouter()


class ReviewRowEdit(BaseModel):
    row_index: int
    role: str | None = None
    included: bool | None = None
    kind: str | None = None
    symbol: str | None = None
    trade_currency: str | None = None
    quantity: str | None = None
    price: str | None = None
    gross_amount: str | None = None
    net_amount: str | None = None
    fee: str | None = None
    fee_currency: str | None = None
    external_ref: str | None = None
    occurred_at: str | None = None
    related_symbol: str | None = Field(default=None, max_length=40)
    intent_tag: str | None = Field(default=None, max_length=32)
    source_choice: str | None = Field(default=None, max_length=16)
    reason: str | None = None


class SourceReviewReq(BaseModel):
    platform_display: str | None = Field(default=None, max_length=120)
    selected_account_id: str | None = Field(default=None, max_length=36)
    clear_account: bool = False
    new_account_spec: dict[str, Any] | None = None
    selected_mode: str | None = None
    timezone_mode: str | None = None
    timezone_spec: str | None = None
    timezone_confirmed: bool | None = None
    confirm_date_only_cashflows: bool = False
    exclude_non_trade_cashflows: bool = False
    seed_opening_cash: bool = False
    snapshot_currency: str | None = Field(default=None, max_length=20)
    excluded_row_indices: list[int] | None = None
    row_edits: list[ReviewRowEdit] | None = None
    edit_reason: str = Field(default='', max_length=200)


class SectionMappingItem(BaseModel):
    section_id: str = Field(min_length=1, max_length=64)
    header_row: int | None = Field(default=None, ge=1)
    mapping: dict[str, str | None] = Field(default_factory=dict)
    skip_section: bool = False


class SourceMappingReq(BaseModel):
    section_mappings: list[SectionMappingItem] = Field(min_length=1, max_length=50)
    edit_reason: str = Field(default='', max_length=200)


class SourceCommitReq(BaseModel):
    version_no: int
    preview_digest: str
    idempotency_key: str = Field(min_length=1, max_length=120)
    mode: str | None = None
    account_id: str | None = None
    create_account: dict[str, Any] | None = None
    snapshot_currency: str | None = Field(default=None, max_length=20)
    excluded_row_indices: list[int] | None = None


class PackageCreateReq(BaseModel):
    title: str | None = Field(default=None, max_length=120)
    platform_hint: str | None = Field(default=None, max_length=120)
    currency_hint: str | None = Field(default=None, max_length=20)


class PackageReorderReq(BaseModel):
    attachment_ids: list[str] = Field(min_length=1, max_length=20)


class OverlapResolutionReq(BaseModel):
    candidate_id: str = Field(min_length=1, max_length=80)
    resolution: str = Field(pattern='^(same_row|two_trades|uncertain)$')


class DerivedSnapshotReq(BaseModel):
    currency_hint: str | None = Field(default=None, max_length=20)


class MultiMonthPreviewReq(BaseModel):
    account_id: str = Field(min_length=1, max_length=36)
    source_ids: list[str] = Field(min_length=1, max_length=12)
    currency: str | None = Field(default=None, max_length=20)


@router.get('/api/ingestion/platforms')
def api_ingestion_platforms(q: str = Query(default='')):
    require_active_owner()
    return {'items': suggest_platforms(q), 'open_custom_allowed': True}


@router.post('/api/ingestion/sources')
async def api_ingestion_create_source(
    file: UploadFile = File(...),
    platform_hint: str | None = Form(default=None),
    currency_hint: str | None = Form(default=None),
):
    require_active_owner()
    blob = await file.read(MAX_RAW_BYTES + 1)
    try:
        with Session.begin() as s:
            return create_source_draft(
                s,
                filename=file.filename or 'upload',
                blob=blob,
                platform_hint=platform_hint,
                currency_hint=currency_hint,
                mime_hint=file.content_type or '',
                private_dir=PRIVATE,
            )
    except L0Error as exc:
        raise HTTPException(422, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.get('/api/ingestion/sources')
def api_ingestion_list_sources():
    require_active_owner()
    with Session() as s:
        return {'items': list_sources(s)}


@router.get('/api/ingestion/sources/{source_id}')
def api_ingestion_get_source(source_id: str):
    require_active_owner()
    try:
        with Session() as s:
            return get_source_detail(s, source_id)
    except KeyError as exc:
        raise HTTPException(404, str(exc)) from exc


@router.put('/api/ingestion/sources/{source_id}/review')
def api_ingestion_review_source(source_id: str, body: SourceReviewReq):
    require_active_owner()
    try:
        with Session.begin() as s:
            return update_source_review(
                s,
                source_id,
                platform_display=body.platform_display,
                selected_account_id=body.selected_account_id,
                clear_account=body.clear_account,
                new_account_spec=body.new_account_spec,
                selected_mode=body.selected_mode,
                timezone_mode=body.timezone_mode,
                timezone_spec=body.timezone_spec,
                timezone_confirmed=body.timezone_confirmed,
                confirm_date_only_cashflows=body.confirm_date_only_cashflows,
                exclude_non_trade_cashflows=body.exclude_non_trade_cashflows,
                seed_opening_cash=body.seed_opening_cash,
                snapshot_currency=body.snapshot_currency,
                excluded_row_indices=body.excluded_row_indices,
                row_edits=[e.model_dump(exclude_unset=True) for e in (body.row_edits or [])],
                edit_reason=body.edit_reason,
            )
    except CommitConflictError as exc:
        raise HTTPException(409, str(exc)) from exc
    except KeyError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.get('/api/ingestion/mapping-fields')
def api_ingestion_mapping_fields():
    require_active_owner()
    return {'items': MAPPABLE_FIELDS}


@router.put('/api/ingestion/sources/{source_id}/mapping')
def api_ingestion_apply_mapping(source_id: str, body: SourceMappingReq):
    require_active_owner()
    try:
        with Session.begin() as s:
            return apply_source_mapping(
                s,
                source_id,
                section_mappings=[item.model_dump() for item in body.section_mappings],
                edit_reason=body.edit_reason,
                private_dir=PRIVATE,
            )
    except CommitConflictError as exc:
        raise HTTPException(409, str(exc)) from exc
    except KeyError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.post('/api/ingestion/sources/{source_id}/reparse')
def api_ingestion_reparse_source(source_id: str, reset_mapping: bool = Query(default=False)):
    require_active_owner()
    try:
        with Session.begin() as s:
            return reparse_source_draft(s, source_id, private_dir=PRIVATE, reset_mapping=reset_mapping)
    except CommitConflictError as exc:
        raise HTTPException(409, str(exc)) from exc
    except KeyError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.post('/api/ingestion/sources/{source_id}/preview')
def api_ingestion_preview_source(source_id: str):
    require_active_owner()
    try:
        with Session() as s:
            return preview_source_draft(s, source_id)
    except KeyError as exc:
        raise HTTPException(404, str(exc)) from exc


@router.post('/api/ingestion/sources/{source_id}/commit')
def api_ingestion_commit_source(source_id: str, body: SourceCommitReq):
    require_active_owner()
    try:
        with ExitStack() as rollback_files:
            with Session.begin() as s:
                result = commit_source_draft(
                    s,
                    source_id,
                    version_no=body.version_no,
                    preview_digest=body.preview_digest,
                    idempotency_key=body.idempotency_key,
                    mode=body.mode,
                    account_id=body.account_id,
                    create_account=body.create_account,
                    snapshot_currency=body.snapshot_currency,
                    excluded_row_indices=body.excluded_row_indices,
                    private_dir=PRIVATE, rollback_files=rollback_files,
                )
            rollback_files.pop_all()
            if body.mode == 'ledger':
                try:
                    from .. import market as _market
                    _market.discover()
                except Exception:
                    pass
            return result
    except CommitConflictError as exc:
        raise HTTPException(409, str(exc)) from exc
    except KeyError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.post('/api/ingestion/sources/{source_id}/cancel')
def api_ingestion_cancel_source(source_id: str):
    require_active_owner()
    try:
        with Session.begin() as s:
            return cancel_source_draft(s, source_id, private_dir=PRIVATE)
    except CommitConflictError as exc:
        raise HTTPException(409, str(exc)) from exc
    except KeyError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.post('/api/ingestion/commit-groups/{group_id}/retract')
def api_ingestion_retract_group(group_id: str):
    require_active_owner()
    try:
        with Session.begin() as s:
            return retract_commit_group(s, group_id)
    except CommitConflictError as exc:
        raise HTTPException(409, str(exc)) from exc
    except KeyError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.get('/api/ingestion/sources/{source_id}/original')
def api_ingestion_download_original(source_id: str):
    owner = require_active_owner()
    with Session() as s:
        src = s.query(ImportSource).filter(ImportSource.id == source_id, ImportSource.owner_id == owner).first()
        if src is None:
            raise HTTPException(404, '未找到该导入来源。')
        if not src.storage_available:
            raise HTTPException(404, '原文件已清理，无法回看原件。')
        target = resolve_safe_storage_path(PRIVATE / 'ingestion', src.storage_key)
        if target is None or not target.is_file():
            target = resolve_safe_storage_path(PRIVATE / 'uploads', src.storage_key)
        if target is None or not target.is_file():
            raise HTTPException(404, '原文件不存在或路径受限。')
        return FileResponse(path=str(target), filename=src.filename)


@router.get('/api/ingestion/trace/batch/{batch_id}')
def api_ingestion_trace_batch(batch_id: str):
    owner = require_active_owner()
    with Session() as s:
        grp = s.query(ImportCommitGroup).filter(ImportCommitGroup.batch_id == batch_id, ImportCommitGroup.owner_id == owner).first()
        if grp is None:
            return {'linked': False, 'batch_id': batch_id}
        src = s.query(ImportSource).filter(ImportSource.id == grp.source_id, ImportSource.owner_id == owner).first()
        return {
            'linked': True,
            'batch_id': batch_id,
            'commit_group_id': grp.id,
            'source_id': grp.source_id,
            'source_status': src.status if src else None,
            'write_mode': grp.write_mode,
            'status': grp.status,
            'account_id': grp.account_id,
        }


# ---------------------------------------------------------------------------
# M2: Packages, Attachments, Dedicated OCR Slot, Safe Original Viewer & Derived Snapshots
# ---------------------------------------------------------------------------


@router.get('/api/ingestion/ocr/status')
def api_ingestion_ocr_status():
    require_active_owner()
    return check_ocr_weights_offline()


@router.post('/api/ingestion/packages')
def api_ingestion_create_package(body: PackageCreateReq):
    require_active_owner()
    with Session.begin() as s:
        return create_package_source(
            s,
            title=body.title,
            platform_hint=body.platform_hint,
            currency_hint=body.currency_hint,
        )


@router.get('/api/ingestion/sources/{source_id}/attachments')
def api_ingestion_list_attachments(source_id: str):
    require_active_owner()
    try:
        with Session() as s:
            return {'items': list_source_attachments(s, source_id)}
    except KeyError as exc:
        raise HTTPException(404, str(exc)) from exc


@router.post('/api/ingestion/sources/{source_id}/attachments')
async def api_ingestion_upload_attachment(source_id: str, file: UploadFile = File(...)):
    require_active_owner()
    blob = await file.read(MAX_RAW_BYTES + 1)
    try:
        with Session.begin() as s:
            return add_package_attachment(
                s,
                source_id,
                filename=file.filename or 'attachment',
                blob=blob,
                private_dir=PRIVATE,
            )
    except CommitConflictError as exc:
        raise HTTPException(409, str(exc)) from exc
    except KeyError as exc:
        raise HTTPException(404, str(exc)) from exc
    except (L0Error, ValueError) as exc:
        raise HTTPException(422, str(exc)) from exc


@router.delete('/api/ingestion/sources/{source_id}/attachments/{attachment_id}')
def api_ingestion_delete_attachment(source_id: str, attachment_id: str):
    require_active_owner()
    try:
        with Session.begin() as s:
            return remove_package_attachment(s, source_id, attachment_id)
    except CommitConflictError as exc:
        raise HTTPException(409, str(exc)) from exc
    except KeyError as exc:
        raise HTTPException(404, str(exc)) from exc


@router.put('/api/ingestion/sources/{source_id}/attachments/reorder')
def api_ingestion_reorder_attachments(source_id: str, body: PackageReorderReq):
    require_active_owner()
    try:
        with Session.begin() as s:
            return reorder_package_attachments(s, source_id, body.attachment_ids)
    except CommitConflictError as exc:
        raise HTTPException(409, str(exc)) from exc
    except KeyError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.post('/api/ingestion/sources/{source_id}/extract', status_code=202)
def api_ingestion_extract_package(source_id: str):
    require_active_owner()
    try:
        with Session.begin() as s:
            return enqueue_package_extraction(s, source_id, private_dir=PRIVATE)
    except CommitConflictError as exc:
        raise HTTPException(409, str(exc)) from exc
    except KeyError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.get('/api/ingestion/sources/{source_id}/progress')
def api_ingestion_extract_progress(source_id: str):
    require_active_owner()
    try:
        with Session() as s:
            return get_extraction_progress(s, source_id)
    except KeyError as exc:
        raise HTTPException(404, str(exc)) from exc


@router.post('/api/ingestion/sources/{source_id}/extract/cancel')
def api_ingestion_cancel_extract(source_id: str):
    require_active_owner()
    try:
        with Session.begin() as s:
            return cancel_package_extraction(s, source_id)
    except KeyError as exc:
        raise HTTPException(404, str(exc)) from exc


@router.get('/api/ingestion/sources/{source_id}/attachments/{attachment_id}/original')
def api_ingestion_get_attachment_original(source_id: str, attachment_id: str):
    require_active_owner()
    try:
        with Session() as s:
            info = resolve_attachment_original(s, source_id, attachment_id, private_dir=PRIVATE)
    except KeyError as exc:
        raise HTTPException(404, str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(403, str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(404, str(exc)) from exc
    except CommitConflictError as exc:
        raise HTTPException(409, str(exc)) from exc
    except L0Error as exc:
        raise HTTPException(422, str(exc)) from exc

    disposition = 'inline' if info['inline'] else 'attachment'
    headers = {
        'X-Content-Type-Options': 'nosniff',
        'Content-Disposition': f'{disposition}; filename="{info["filename"]}"',
    }
    return FileResponse(path=str(info['path']), media_type=info['mime_type'], headers=headers)


@router.post('/api/ingestion/sources/{source_id}/overlaps/resolve')
def api_ingestion_resolve_overlap(source_id: str, body: OverlapResolutionReq):
    owner = require_active_owner()
    from .models import ImportExtractionJob, ImportParseVersion, ImportSourceRow
    from .verifier import compute_preview_digest
    from ..db import uid

    with Session.begin() as s:
        src = s.query(ImportSource).filter(ImportSource.id == source_id, ImportSource.owner_id == owner).with_for_update().first()
        if src is None:
            raise HTTPException(404, '未找到该导入来源。')
        if src.source_kind != 'package':
            raise HTTPException(409, '仅图片/扫描导入包支持重叠候选裁决。')
        if src.status not in {'review', 'blocked'}:
            raise HTTPException(409, f'当前来源状态为 {src.status}，仅待核对或已阻断的导入包允许裁决重叠候选。')

        old_pv = s.query(ImportParseVersion).filter(
            ImportParseVersion.source_id == src.id,
            ImportParseVersion.version_no == src.latest_version_no,
        ).first()
        if old_pv is None:
            raise HTTPException(404, '尚未生成解析版本。')

        old_meta = dict(old_pv.metadata_summary or {})
        if (
            old_meta.get('extract_generation') is None
            or int(old_meta['extract_generation']) != int(src.extract_generation or 0)
            or old_meta.get('manifest_version') is None
            or int(old_meta['manifest_version']) != int(src.package_manifest_version or 0)
            or (src.package_fingerprint and old_meta.get('manifest_fingerprint') != src.package_fingerprint)
        ):
            raise HTTPException(409, '导入包识别代次、指纹或附件清单已变化，禁止对旧版本裁决，请重新识别。')

        latest_job = s.query(ImportExtractionJob).filter(
            ImportExtractionJob.owner_id == owner,
            ImportExtractionJob.source_id == src.id,
            ImportExtractionJob.generation == int(src.extract_generation or 0),
        ).first()
        if latest_job is not None and latest_job.status in {'failed', 'cancelled'}:
            raise HTTPException(409, '最近一次识别已失败或取消，旧版本不可裁决，请重新识别。')

        cands = [dict(c) for c in (old_meta.get('overlap_candidates') or []) if isinstance(c, dict)]
        matched = None
        for c in cands:
            if c.get('id') == body.candidate_id:
                c['resolution'] = body.resolution
                matched = c
                break
        if matched is None:
            raise HTTPException(404, '未找到对应的重叠候选记录。')

        new_meta = {**old_meta, 'overlap_candidates': cands}
        old_rows = (
            s.query(ImportSourceRow)
            .filter(ImportSourceRow.parse_version_id == old_pv.id)
            .order_by(ImportSourceRow.row_index.asc())
            .all()
        )
        right_idx = int(matched['right_row_index']) if matched.get('right_row_index') is not None else None

        unresolved = [c for c in cands if c.get('resolution') in {'pending', 'uncertain', None, ''}]
        hbs = [dict(b) for b in (old_pv.hard_blocks or []) if isinstance(b, dict) and b.get('code') != 'unresolved_image_overlap']
        if unresolved:
            hbs.append({
                'code': 'unresolved_image_overlap',
                'message': f'仍有 {len(unresolved)} 处相邻截图重叠候选未决（待裁决或暂不确定），请确认后再提交。',
            })

        next_vno = int(src.latest_version_no or 0) + 1
        new_pv_id = uid()
        cloned_rows_snap: list[dict[str, Any]] = []
        new_row_objs: list[ImportSourceRow] = []
        cov = {'trade': 0, 'verification': 0, 'excluded': 0, 'unresolved': 0}

        for r in old_rows:
            r_role = r.role
            r_inc = bool(r.included)
            r_reason = r.role_reason
            if right_idx is not None and int(r.row_index) == right_idx:
                if body.resolution == 'same_row':
                    r_inc = False
                    r_role = 'excluded'
                    r_reason = '人工裁决为相邻截图同一行重叠，已排除重复计入。'
                elif body.resolution == 'two_trades':
                    r_inc = True
                    r_role = 'trade'
                    r_reason = '人工裁决为两笔真实独立成交，保留计入。'
            cov[r_role] = cov.get(r_role, 0) + 1
            new_row_objs.append(
                ImportSourceRow(
                    id=uid(),
                    owner_id=owner,
                    source_id=src.id,
                    parse_version_id=new_pv_id,
                    row_index=r.row_index,
                    section_name=r.section_name,
                    locator=dict(r.locator or {}),
                    raw_text=r.raw_text,
                    raw_data=dict(r.raw_data or {}),
                    role=r_role,
                    role_reason=r_reason,
                    included=r_inc,
                    external_ref=r.external_ref,
                    kind=r.kind,
                    symbol=r.symbol,
                    trade_currency=r.trade_currency,
                    settle_currency=r.settle_currency,
                    report_currency=r.report_currency,
                    quantity=r.quantity,
                    price=r.price,
                    gross_amount=r.gross_amount,
                    net_amount=r.net_amount,
                    fee=r.fee,
                    fee_currency=r.fee_currency,
                    fee_missing=r.fee_missing,
                    fee_source=r.fee_source,
                    raw_occurred_at=r.raw_occurred_at,
                    has_explicit_tz=r.has_explicit_tz,
                    raw_local_dt=r.raw_local_dt,
                    time_precision=r.time_precision,
                    occurred_at_utc=r.occurred_at_utc,
                    dst_issue=r.dst_issue,
                    field_sources=dict(r.field_sources or {}),
                    duplicate_status=r.duplicate_status,
                    issues=list(r.issues or []),
                    warnings=list(r.warnings or []),
                    fx_pair_id=r.fx_pair_id,
                    manual_override=dict(r.manual_override) if isinstance(r.manual_override, dict) else None,
                )
            )
            cloned_rows_snap.append({
                'row_index': r.row_index,
                'role': r_role,
                'included': r_inc,
                'external_ref': r.external_ref,
                'kind': r.kind,
                'symbol': r.symbol,
                'trade_currency': r.trade_currency,
                'quantity': r.quantity,
                'price': r.price,
                'gross_amount': r.gross_amount,
                'net_amount': r.net_amount,
                'fee': r.fee,
                'fee_currency': r.fee_currency,
                'fee_missing': r.fee_missing,
                'occurred_at_utc': r.occurred_at_utc,
                'time_precision': r.time_precision,
                'raw_occurred_at': r.raw_occurred_at,
                'raw_data': r.raw_data,
            })

        new_digest = compute_preview_digest(
            source_id=src.id,
            version_no=next_vno,
            selected_account_id=src.selected_account_id,
            new_account_spec=src.new_account_spec,
            selected_mode=src.selected_mode,
            timezone_mode=src.timezone_mode,
            timezone_spec=src.timezone_spec,
            timezone_confirmed=src.timezone_confirmed,
            rows_snapshot=cloned_rows_snap,
            manifest_version=int(src.package_manifest_version or 0),
            package_fingerprint=src.package_fingerprint,
            extract_generation=int(src.extract_generation or 0),
            overlap_resolutions={str(c['id']): str(c.get('resolution') or 'pending') for c in cands},
        )
        new_verdict = 'blocked' if hbs else 'review'
        new_edits = list(old_pv.manual_edits or []) + [{
            'type': 'overlap_resolution',
            'candidate_id': body.candidate_id,
            'resolution': body.resolution,
        }]
        new_pv = ImportParseVersion(
            id=new_pv_id,
            owner_id=owner,
            source_id=src.id,
            version_no=next_vno,
            extractor_layer=old_pv.extractor_layer,
            extractor_name=old_pv.extractor_name,
            rule_version=old_pv.rule_version,
            verdict=new_verdict,
            l1_certified=False,
            preview_digest=new_digest,
            coverage_counts=cov,
            sections=list(old_pv.sections or []),
            notes=list(old_pv.notes or []),
            hard_blocks=hbs,
            warnings=list(old_pv.warnings or []),
            account_candidates=list(old_pv.account_candidates or []),
            balance_checks=dict(old_pv.balance_checks or {}),
            manual_edits=new_edits,
            metadata_summary=new_meta,
        )
        s.add(new_pv)
        s.flush()
        for nr in new_row_objs:
            s.add(nr)
        src.latest_version_no = next_vno
        src.status = 'blocked' if hbs else 'review'

        return {
            'ok': True,
            'version_no': next_vno,
            'candidate_id': body.candidate_id,
            'resolution': body.resolution,
            'unresolved_count': len(unresolved),
            'verdict': new_pv.verdict,
            'preview_digest': new_pv.preview_digest,
        }


@router.post('/api/ingestion/commit-groups/{group_id}/derive-snapshot')
def api_ingestion_derive_snapshot(group_id: str, body: DerivedSnapshotReq):
    require_active_owner()
    try:
        with Session.begin() as s:
            return create_derived_snapshot_draft(s, group_id, currency_hint=body.currency_hint)
    except CommitConflictError as exc:
        raise HTTPException(409, str(exc)) from exc
    except KeyError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.get('/api/ingestion/accounts/{account_id}/coverage')
def api_ingestion_account_coverage(
    account_id: str,
    currency: str | None = Query(default=None),
):
    """Step 09.3 read-only account statement coverage (continuous verified cutoff, gaps & record_only ranges)."""
    owner = require_active_owner()
    from .broker_statement import compute_account_statement_coverage

    try:
        with Session() as s:
            return compute_account_statement_coverage(s, owner, account_id, currency=currency)
    except KeyError as exc:
        raise HTTPException(404, str(exc)) from exc


@router.post('/api/ingestion/multi-month/preview')
def api_ingestion_multi_month_preview(body: MultiMonthPreviewReq):
    """Step 09.4 multi-month batch ordering & cross-month cash/position continuity preview."""
    owner = require_active_owner()
    from .broker_statement import preview_multi_month_statements

    try:
        with Session() as s:
            return preview_multi_month_statements(
                s,
                owner,
                body.account_id,
                body.source_ids,
                currency=body.currency,
            )
    except KeyError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
