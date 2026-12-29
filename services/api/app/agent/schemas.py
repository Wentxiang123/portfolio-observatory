"""Pydantic contracts for 8A import commit receipt (`GET /api/agent/reviews/imports/{group_id}`)."""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field


class ImportReceiptCounts(BaseModel):
    written: int = 0
    record_only: int = 0
    skipped_exact: int = 0
    excluded: int = 0
    unresolved: int = 0
    verification: int = 0
    total_source_rows: int = 0


class ImportReceiptItem(BaseModel):
    item_id: str
    source_row_id: str | None = None
    target_kind: str
    target_id: str
    symbol: str = ''
    kind: str = ''
    currency: str = ''
    occurred_at_bj: str | None = None
    month_bj: str | None = None
    status: str = 'active'
    has_original_locator: bool = False


class ImportReceiptMonthCurrency(BaseModel):
    month: str
    currency: str


class ImportReceiptActions(BaseModel):
    can_view_trades: bool = False
    can_view_portfolio: bool = False
    can_review_months: bool = False
    can_open_original: bool = False
    default_month: str | None = None
    default_currency: str | None = None


class ImportReceiptResponse(BaseModel):
    commit_group_id: str
    source_id: str
    source_kind: str = 'file'
    filename: str
    batch_id: str | None = None
    account_id: str | None = None
    account_name: str | None = None
    account_currency: str | None = None
    write_mode: Literal['record_only', 'position_action', 'ledger', 'manual_snapshot']
    status: Literal['committed', 'retracted']
    is_retracted: bool = False
    created_at: str
    retracted_at: str | None = None
    parent_commit_group_id: str | None = None
    derived_snapshot_source_id: str | None = None
    counts: ImportReceiptCounts
    currencies: list[str] = Field(default_factory=list)
    affected_months: list[str] = Field(default_factory=list)
    month_currency_pairs: list[ImportReceiptMonthCurrency] = Field(default_factory=list)
    impact_explanation: str
    items: list[ImportReceiptItem] = Field(default_factory=list)
    actions: ImportReceiptActions
