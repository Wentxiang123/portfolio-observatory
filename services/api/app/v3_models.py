"""v3.0 A4 additive relational ORM models (A4.1 - A4.6).

Strictly additive alongside legacy tables and `settings` JSON so existing code
and instant rollback remain 100% intact throughout staged migration.
"""
from __future__ import annotations

from datetime import date, datetime
from sqlalchemy import (
    BigInteger,
    Boolean,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    JSON,
    Numeric,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from .db import Base, Owned, now, uid


# ---------------------------------------------------------------------------
# A4.1: DCA Plans & Executions
# ---------------------------------------------------------------------------

class DcaPlanRow(Owned, Base):
    __tablename__ = 'dca_plans'
    __table_args__ = (
        Index('ix_dca_plans_owner_status', 'owner_id', 'status'),
    )
    id: Mapped[str] = mapped_column(String(80), primary_key=True)
    symbol: Mapped[str] = mapped_column(String(60), default='')
    currency: Mapped[str] = mapped_column(String(20), default='')
    amount: Mapped[object | None] = mapped_column(Numeric(36, 12), nullable=True)
    status: Mapped[str] = mapped_column(String(24), default='active')
    payload: Mapped[dict] = mapped_column(JSON, default=dict)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now, onupdate=now)


class DcaExecutionRow(Owned, Base):
    __tablename__ = 'dca_executions'
    __table_args__ = (
        Index('ix_dca_executions_owner_plan', 'owner_id', 'plan_id'),
        Index('ix_dca_executions_owner_action', 'owner_id', 'action_id'),
    )
    id: Mapped[str] = mapped_column(String(80), primary_key=True)
    plan_id: Mapped[str | None] = mapped_column(String(80), nullable=True)
    action_id: Mapped[str | None] = mapped_column(String(80), nullable=True)
    symbol: Mapped[str] = mapped_column(String(60), default='')
    currency: Mapped[str] = mapped_column(String(20), default='')
    status: Mapped[str] = mapped_column(String(24), default='pending')
    amount: Mapped[object | None] = mapped_column(Numeric(36, 12), nullable=True)
    confirmed_quantity: Mapped[object | None] = mapped_column(Numeric(36, 12), nullable=True)
    confirmed_price: Mapped[object | None] = mapped_column(Numeric(36, 12), nullable=True)
    scheduled_date: Mapped[str | None] = mapped_column(String(20), nullable=True)
    effective_date: Mapped[str | None] = mapped_column(String(20), nullable=True)
    occurred_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    payload: Mapped[dict] = mapped_column(JSON, default=dict)


# ---------------------------------------------------------------------------
# A4.2: Unified Transactions & Double-Entry Legs
# ---------------------------------------------------------------------------

class TransactionRow(Owned, Base):
    __tablename__ = 'transactions'
    __table_args__ = (
        UniqueConstraint('owner_id', 'idempotency_key', name='uq_transactions_owner_idem'),
        Index('ix_transactions_owner_occurred', 'owner_id', 'occurred_at'),
        Index('ix_transactions_owner_source_batch', 'owner_id', 'source_batch_id'),
    )
    id: Mapped[str] = mapped_column(String(80), primary_key=True, default=uid)
    account_id: Mapped[str | None] = mapped_column(String(60), nullable=True)
    transaction_type: Mapped[str] = mapped_column(String(32))
    occurred_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    effective_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    settled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    status: Mapped[str] = mapped_column(String(24), default='active')
    source_type: Mapped[str] = mapped_column(String(32), default='ledger')
    source_batch_id: Mapped[str | None] = mapped_column(String(60), nullable=True)
    external_ref: Mapped[str | None] = mapped_column(String(200), nullable=True)
    reversal_of: Mapped[str | None] = mapped_column(String(80), nullable=True)
    idempotency_key: Mapped[str] = mapped_column(String(160))
    record_only: Mapped[bool] = mapped_column(Boolean, default=False)
    payload: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class TransactionLegRow(Owned, Base):
    __tablename__ = 'transaction_legs'
    __table_args__ = (
        Index('ix_tx_legs_tx_id', 'transaction_id'),
        Index('ix_tx_legs_owner_symbol', 'owner_id', 'instrument_symbol'),
    )
    id: Mapped[str] = mapped_column(String(80), primary_key=True, default=uid)
    transaction_id: Mapped[str] = mapped_column(String(80), ForeignKey('transactions.id', ondelete='CASCADE'))
    account_id: Mapped[str | None] = mapped_column(String(60), nullable=True)
    instrument_symbol: Mapped[str] = mapped_column(String(60), default='')
    leg_type: Mapped[str] = mapped_column(String(20))  # 'asset' | 'cash' | 'fee'
    quantity: Mapped[object] = mapped_column(Numeric(60, 24), default=0)
    unit_price: Mapped[object | None] = mapped_column(Numeric(60, 24), nullable=True)
    amount: Mapped[object] = mapped_column(Numeric(60, 24), default=0)
    currency: Mapped[str] = mapped_column(String(20), default='')
    effective_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


# ---------------------------------------------------------------------------
# A4.3: Position Baselines & Cash Balances
# ---------------------------------------------------------------------------

class PositionBaselineRow(Owned, Base):
    __tablename__ = 'position_baselines'
    __table_args__ = (
        Index('ix_pos_baselines_owner_acc_sym', 'owner_id', 'account_id', 'symbol'),
    )
    id: Mapped[str] = mapped_column(String(80), primary_key=True)
    account_id: Mapped[str] = mapped_column(String(60))
    symbol: Mapped[str] = mapped_column(String(60))
    currency: Mapped[str] = mapped_column(String(20), default='')
    asset_type: Mapped[str] = mapped_column(String(20), default='')
    market: Mapped[str] = mapped_column(String(30), default='')
    quantity: Mapped[object | None] = mapped_column(Numeric(60, 24), nullable=True)
    cost: Mapped[object | None] = mapped_column(Numeric(60, 24), nullable=True)
    value: Mapped[object] = mapped_column(Numeric(60, 24), default=0)
    profit: Mapped[object | None] = mapped_column(Numeric(60, 24), nullable=True)
    profit_kind: Mapped[str] = mapped_column(String(20), default='total')
    archived: Mapped[bool] = mapped_column(Boolean, default=False)
    as_of: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class CashBalanceRow(Owned, Base):
    __tablename__ = 'cash_balances'
    owner_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    currency: Mapped[str] = mapped_column(String(20), primary_key=True)
    amount: Mapped[object] = mapped_column(Numeric(60, 24), default=0)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now, onupdate=now)


# ---------------------------------------------------------------------------
# A4.4: Fund Proxy Mappings, Deduplicated FX Snapshots & Rates
# ---------------------------------------------------------------------------

class FundProxyMappingRow(Owned, Base):
    __tablename__ = 'fund_proxy_mappings'
    owner_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    fund_code: Mapped[str] = mapped_column(String(30), primary_key=True)
    proxy_symbol: Mapped[str] = mapped_column(String(60), default='')
    ratio: Mapped[object | None] = mapped_column(Numeric(18, 8), nullable=True)
    label: Mapped[str] = mapped_column(String(160), default='')
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    payload: Mapped[dict] = mapped_column(JSON, default=dict)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now, onupdate=now)


class FxSnapshotRow(Base):
    __tablename__ = 'fx_snapshots'
    id: Mapped[str] = mapped_column(String(40), primary_key=True)  # deterministic content hash
    as_of_date: Mapped[str] = mapped_column(String(20), default='')
    source: Mapped[str] = mapped_column(String(80), default='')
    is_estimated: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class FxRateRow(Base):
    __tablename__ = 'fx_rates'
    snapshot_id: Mapped[str] = mapped_column(
        String(40), ForeignKey('fx_snapshots.id', ondelete='CASCADE'), primary_key=True
    )
    currency: Mapped[str] = mapped_column(String(20), primary_key=True)
    rate: Mapped[object] = mapped_column(Numeric(36, 16))


# ---------------------------------------------------------------------------
# A4.5: Incremental Live Portfolio Curve & Per-Asset Curve Points
# ---------------------------------------------------------------------------

class PortfolioCurveDayRow(Owned, Base):
    __tablename__ = 'portfolio_curve_days'
    __table_args__ = (
        UniqueConstraint('owner_id', 'trading_date', name='uq_curve_days_owner_date'),
    )
    id: Mapped[str] = mapped_column(String(80), primary_key=True, default=uid)
    trading_date: Mapped[date] = mapped_column(Date)
    curve_version: Mapped[int] = mapped_column(Integer, default=1)
    latest_seq: Mapped[int] = mapped_column(Integer, default=0)
    fx_open_snapshot_id: Mapped[str | None] = mapped_column(String(40), nullable=True)
    fx_close_snapshot_id: Mapped[str | None] = mapped_column(String(40), nullable=True)
    coverage_status: Mapped[str] = mapped_column(String(40), default='ok')
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now, onupdate=now)


class PortfolioCurvePointRow(Base):
    __tablename__ = 'portfolio_curve_points'
    __table_args__ = (
        UniqueConstraint('curve_day_id', 'ts', name='uq_curve_points_day_ts'),
        Index('ix_curve_points_day_seq', 'curve_day_id', 'seq'),
    )
    id: Mapped[str] = mapped_column(String(80), primary_key=True, default=uid)
    curve_day_id: Mapped[str] = mapped_column(String(80), ForeignKey('portfolio_curve_days.id', ondelete='CASCADE'))
    ts: Mapped[int] = mapped_column(BigInteger)
    seq: Mapped[int] = mapped_column(Integer, default=0)
    fx_snapshot_id: Mapped[str | None] = mapped_column(String(40), ForeignKey('fx_snapshots.id'), nullable=True)
    by_currency: Mapped[dict] = mapped_column(JSON, default=dict)
    marker: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    backfilled: Mapped[bool] = mapped_column(Boolean, default=False)
    quality_flags: Mapped[dict] = mapped_column(JSON, default=dict)


class AssetCurvePointRow(Base):
    __tablename__ = 'asset_curve_points'
    __table_args__ = (
        UniqueConstraint('curve_day_id', 'asset_key', 'ts', name='uq_asset_curve_day_key_ts'),
        Index('ix_asset_curve_day_key', 'curve_day_id', 'asset_key'),
    )
    id: Mapped[str] = mapped_column(String(80), primary_key=True, default=uid)
    curve_day_id: Mapped[str] = mapped_column(String(80), ForeignKey('portfolio_curve_days.id', ondelete='CASCADE'))
    asset_key: Mapped[str] = mapped_column(String(160))
    symbol: Mapped[str] = mapped_column(String(60), default='')
    currency: Mapped[str] = mapped_column(String(20), default='')
    ts: Mapped[int] = mapped_column(BigInteger)
    market_value: Mapped[object] = mapped_column(Numeric(36, 12), default=0)
    pnl: Mapped[object] = mapped_column(Numeric(36, 12), default=0)
    is_trade: Mapped[bool] = mapped_column(Boolean, default=False)
    backfilled: Mapped[bool] = mapped_column(Boolean, default=False)


# ---------------------------------------------------------------------------
# A4.6: Daily PnL Calendar, Backup Records & Job Runs
# ---------------------------------------------------------------------------

class DailyPnlRow(Owned, Base):
    __tablename__ = 'daily_pnl'
    owner_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    currency: Mapped[str] = mapped_column(String(20), primary_key=True)
    trading_date: Mapped[date] = mapped_column(Date, primary_key=True)
    opening_total: Mapped[object | None] = mapped_column(Numeric(36, 12), nullable=True)
    closing_total: Mapped[object | None] = mapped_column(Numeric(36, 12), nullable=True)
    net_flow: Mapped[object | None] = mapped_column(Numeric(36, 12), nullable=True)
    net_pnl: Mapped[object | None] = mapped_column(Numeric(36, 12), nullable=True)
    payload: Mapped[dict] = mapped_column(JSON, default=dict)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now, onupdate=now)


class DailyPnlAssetRow(Owned, Base):
    __tablename__ = 'daily_pnl_assets'
    __table_args__ = (
        UniqueConstraint('owner_id', 'currency', 'trading_date', 'asset_key', name='uq_daily_pnl_assets_key'),
    )
    id: Mapped[str] = mapped_column(String(80), primary_key=True, default=uid)
    currency: Mapped[str] = mapped_column(String(20))
    trading_date: Mapped[date] = mapped_column(Date)
    asset_key: Mapped[str] = mapped_column(String(160))
    symbol: Mapped[str] = mapped_column(String(60), default='')
    pnl: Mapped[object | None] = mapped_column(Numeric(36, 12), nullable=True)
    market_value: Mapped[object | None] = mapped_column(Numeric(36, 12), nullable=True)
    payload: Mapped[dict] = mapped_column(JSON, default=dict)


class BackupRecordRow(Base):
    __tablename__ = 'backup_records'
    id: Mapped[str] = mapped_column(String(80), primary_key=True)
    app_version: Mapped[str] = mapped_column(String(32), default='')
    alembic_revision: Mapped[str] = mapped_column(String(64), default='')
    manifest_sha256: Mapped[str] = mapped_column(String(64), default='')
    total_bytes: Mapped[int] = mapped_column(BigInteger, default=0)
    file_count: Mapped[int] = mapped_column(Integer, default=0)
    verified_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    notes: Mapped[str] = mapped_column(Text, default='')


class JobRunRow(Base):
    __tablename__ = 'job_runs'
    __table_args__ = (
        Index('ix_job_runs_job_id', 'job_id'),
    )
    id: Mapped[str] = mapped_column(String(80), primary_key=True, default=uid)
    job_id: Mapped[str] = mapped_column(String(60))
    attempt: Mapped[int] = mapped_column(Integer, default=1)
    status: Mapped[str] = mapped_column(String(24))
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    error_summary: Mapped[str] = mapped_column(Text, default='')
