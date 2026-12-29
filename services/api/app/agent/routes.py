"""FastAPI routes for 8A import commit receipts & 8B-Lite monthly highlights."""
from __future__ import annotations

from datetime import date

from fastapi import APIRouter, HTTPException, Query

from ..db import Session
from ..news_desk import require_active_owner
from .imports_receipt import get_import_commit_receipt
from .monthly_highlights import get_monthly_highlights
from .schemas import ImportReceiptResponse, MonthlyHighlightsResponse

router = APIRouter()


@router.get('/api/agent/reviews/imports/{group_id}', response_model=ImportReceiptResponse)
def api_agent_import_receipt(group_id: str):
    require_active_owner()
    try:
        with Session() as s:
            return get_import_commit_receipt(s, group_id)
    except KeyError as exc:
        raise HTTPException(404, str(exc)) from exc


@router.get('/api/agent/reviews/monthly-highlights', response_model=MonthlyHighlightsResponse)
def api_agent_monthly_highlights(
    date_from: date = Query(..., alias='from'),
    date_to: date = Query(..., alias='to'),
    currency: str = Query(..., min_length=2, max_length=10),
    focus_group_id: str | None = Query(default=None),
    focus_batch_id: str | None = Query(default=None),
    snapshot_id: str | None = Query(default=None),
):
    require_active_owner()
    return get_monthly_highlights(
        date_from=date_from,
        date_to=date_to,
        currency=currency,
        focus_group_id=focus_group_id,
        focus_batch_id=focus_batch_id,
        snapshot_id=snapshot_id,
    )
