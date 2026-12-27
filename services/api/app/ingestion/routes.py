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
                row_edits=[e.model_dump(exclude_unset=True) for e in (body.row_edits or [])],
                edit_reason=body.edit_reason,
            )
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
            return cancel_source_draft(s, source_id)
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
