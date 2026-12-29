"""FastAPI routes for 8A import commit receipts (`/api/agent/reviews/imports/{group_id}`)."""
from __future__ import annotations

from fastapi import APIRouter, HTTPException

from ..db import Session
from ..news_desk import require_active_owner
from .imports_receipt import get_import_commit_receipt
from .schemas import ImportReceiptResponse

router = APIRouter()


@router.get('/api/agent/reviews/imports/{group_id}', response_model=ImportReceiptResponse)
def api_agent_import_receipt(group_id: str):
    require_active_owner()
    try:
        with Session() as s:
            return get_import_commit_receipt(s, group_id)
    except KeyError as exc:
        raise HTTPException(404, str(exc)) from exc
