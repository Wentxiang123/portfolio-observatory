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


class ImportReceiptStatementPeriod(BaseModel):
    statement_from: str | None = None
    statement_to: str | None = None
    original_statement_from: str | None = None
    original_statement_to: str | None = None
    statement_type: str | None = None
    period_basis: str | None = None
    coverage_status: str | None = None
    cash_reconciled: bool | None = None
    positions_reconciled: bool | None = None
    zero_trade_verified: bool = False
    promoted_record_only_count: int = 0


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
    statement_period: ImportReceiptStatementPeriod | None = None
    impact_explanation: str
    items: list[ImportReceiptItem] = Field(default_factory=list)
    actions: ImportReceiptActions


class TradeReplayItem(BaseModel):
    horizon_trading_days: int
    status: Literal['available', 'not_matured', 'missing_price', 'basis_mismatch', 'unknown_anchor']
    anchor_date: str | None = None
    target_date: str | None = None
    anchor_close: str | None = None
    target_close: str | None = None
    return_pct: str | None = None
    price_basis: str | None = None
    anchor_price_basis: str | None = None
    target_price_basis: str | None = None
    note: str = ''


class TradeEventLink(BaseModel):
    event_id: str
    title: str
    summary: str = ''
    event_type: str = ''
    source: str = ''
    match_path: Literal['direct', 'lookthrough', 'macro']
    match_label: str = ''
    timing_relation: Literal['published_before_trade', 'published_after_trade', 'order_uncertain']
    timing_label: str = ''
    is_scheduled_future: bool = False
    is_retracted: bool = False
    is_revised_post_trade: bool = False
    published_at: str | None = None
    timestamp_precision: Literal['datetime', 'date', 'unknown'] = 'unknown'
    timestamp_basis: str | None = None
    official_url: str | None = None
    day_offset: int | None = None


class MonthlyHighlightTrade(BaseModel):
    trade_id: str
    source_kind: Literal['ledger', 'position_action', 'record_only', 'dca']
    action: Literal['buy', 'sell']
    symbol: str
    market: str
    market_symbol: str
    currency: str
    occurred_at_bj: str | None = None
    occurred_date_bj: str | None = None
    time_precision: Literal['datetime', 'date', 'unknown'] = 'unknown'
    quantity: str | None = None
    price: str | None = None
    notional: str | None = None
    fee: str | None = None
    fee_currency: str | None = None
    fee_missing: bool = False
    from_focus_import: bool = False
    commit_group_id: str | None = None
    batch_id: str | None = None
    source_id: str | None = None
    selection_tier: int
    selection_reasons: list[str] = Field(default_factory=list)
    replays: list[TradeReplayItem] = Field(default_factory=list)
    event_links: list[TradeEventLink] = Field(default_factory=list)


class MonthlyHighlightsResponse(BaseModel):
    date_from: str
    date_to: str
    currency: str
    fetched_at: str
    snapshot_id: str | None = None
    attribution_reliable: bool = False
    attribution_status: str = 'unavailable'
    focus_group_id: str | None = None
    focus_batch_id: str | None = None
    total_trades: int = 0
    selected_count: int = 0
    max_highlights: int = 8
    excluded_in_transit_count: int = 0
    highlights: list[MonthlyHighlightTrade] = Field(default_factory=list)
