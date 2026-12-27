from datetime import date, datetime, timezone
from decimal import Decimal
from uuid import uuid4
from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKeyConstraint,
    Index,
    Integer,
    JSON,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    create_engine,
    text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, Session as OrmSession, mapped_column, sessionmaker, with_loader_criteria
from sqlalchemy import event
from contextvars import ContextVar
from .config import DATABASE_URL

def now():
    return datetime.now(timezone.utc)

def uid():
    return str(uuid4())

engine = create_engine(
    DATABASE_URL,
    pool_pre_ping=True,
    pool_timeout=5,
    connect_args={'connect_timeout': 5},
)
Session = sessionmaker(engine, expire_on_commit=False)
request_owner = ContextVar('request_owner', default=None)

def ledger_key():
    owner=request_owner.get()
    return 'ledger_version' if owner in {None,'legacy'} else 'ledger:'+owner

class Owned:
    owner_id: Mapped[str] = mapped_column(String(36), default='legacy', index=True)

class Base(DeclarativeBase):
    pass

class Setting(Base):
    __tablename__ = 'settings'
    key: Mapped[str] = mapped_column(String(100), primary_key=True)
    value: Mapped[dict] = mapped_column(JSON)

class Account(Owned, Base):
    __tablename__ = 'accounts'
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    name: Mapped[str] = mapped_column(String(100))
    platform: Mapped[str] = mapped_column(String(30))
    currency: Mapped[str] = mapped_column(String(20))
    confirmed_at: Mapped[str | None] = mapped_column(String(60), nullable=True)

class Batch(Owned, Base):
    __tablename__ = 'import_batches'
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    account_id: Mapped[str] = mapped_column(String(36), index=True)
    filename: Mapped[str] = mapped_column(String(255))
    sha256: Mapped[str] = mapped_column(String(64), index=True)
    storage_key: Mapped[str] = mapped_column(String(300))
    status: Mapped[str] = mapped_column(String(30), default='queued')
    version: Mapped[int] = mapped_column(Integer, default=1)
    payload: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)

class Event(Owned, Base):
    __tablename__ = 'events'
    __table_args__ = (UniqueConstraint('account_id', 'source_id'),)
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    account_id: Mapped[str] = mapped_column(String(36), index=True)
    batch_id: Mapped[str] = mapped_column(String(36), index=True)
    source_id: Mapped[str] = mapped_column(String(200))
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    kind: Mapped[str] = mapped_column(String(20))
    symbol: Mapped[str] = mapped_column(String(40))
    currency: Mapped[str] = mapped_column(String(20))
    quantity: Mapped[object] = mapped_column(Numeric(60,24))
    price: Mapped[object] = mapped_column(Numeric(60,24))
    fee: Mapped[object] = mapped_column(Numeric(60,24))
    fee_currency: Mapped[str] = mapped_column(String(40))
    active: Mapped[int] = mapped_column(Integer, default=1)
    evidence: Mapped[dict] = mapped_column(JSON, default=dict)

class Quote(Owned, Base):
    __tablename__ = 'quotes'
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    symbol: Mapped[str] = mapped_column(String(40), index=True)
    currency: Mapped[str] = mapped_column(String(20))
    price: Mapped[object] = mapped_column(Numeric(60,24))
    as_of: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    source: Mapped[str] = mapped_column(String(150))
    extra: Mapped[dict] = mapped_column(JSON, default=dict)
    instrument_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)

class Job(Base):
    __tablename__ = 'jobs'
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    batch_id: Mapped[str] = mapped_column(String(36))
    status: Mapped[str] = mapped_column(String(20), default='queued', index=True)
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    token: Mapped[str | None] = mapped_column(String(36), nullable=True)

class Audit(Owned, Base):
    __tablename__ = 'audit_log'
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    action: Mapped[str] = mapped_column(String(40))
    target: Mapped[str] = mapped_column(String(100))
    details: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)

class SavedReport(Owned, Base):
    __tablename__ = 'reports'
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    account_id: Mapped[str] = mapped_column(String(36))
    ledger_version: Mapped[int] = mapped_column(Integer)
    content: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)

class User(Base):
    __tablename__ = 'users'
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    email: Mapped[str] = mapped_column(String(254), unique=True)
    username: Mapped[str] = mapped_column(String(40), unique=True)
    salt: Mapped[str] = mapped_column(String(32))
    password_hash: Mapped[str] = mapped_column(Text)
    session_version: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)

class EmailChallenge(Base):
    __tablename__ = 'email_challenges'
    key: Mapped[str] = mapped_column(String(100), primary_key=True)
    code_hash: Mapped[str] = mapped_column(String(64))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    sent_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    consumed: Mapped[int] = mapped_column(Integer, default=0)

class AuthThrottle(Base):
    __tablename__ = 'auth_throttles'
    key: Mapped[str] = mapped_column(String(100), primary_key=True)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    count: Mapped[int] = mapped_column(Integer, default=0)

class Instrument(Owned, Base):
    __tablename__ = 'instruments'
    __table_args__ = (UniqueConstraint('account_id', 'symbol'),)
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    account_id: Mapped[str] = mapped_column(String(36), index=True)
    symbol: Mapped[str] = mapped_column(String(40))
    currency: Mapped[str] = mapped_column(String(20))
    asset_type: Mapped[str] = mapped_column(String(20))
    market: Mapped[str] = mapped_column(String(20))
    provider_symbol: Mapped[str] = mapped_column(String(60))
    enabled: Mapped[int] = mapped_column(Integer, default=1)
    mapping_revision: Mapped[int] = mapped_column(Integer, default=0)
    next_poll: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now, index=True)
    checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    error: Mapped[str | None] = mapped_column(String(250), nullable=True)
    failures: Mapped[int] = mapped_column(Integer, default=0)
    lease_token: Mapped[str | None] = mapped_column(String(36), nullable=True)

class ManualSnapshot(Owned, Base):
    __tablename__ = 'manual_snapshots'
    account_id: Mapped[str] = mapped_column(String(36), index=True)
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    symbol: Mapped[str] = mapped_column(String(40))
    value: Mapped[object] = mapped_column(Numeric(60, 24))
    profit: Mapped[object | None] = mapped_column(Numeric(60, 24), nullable=True)
    cost: Mapped[object | None] = mapped_column(Numeric(60, 24), nullable=True)
    quantity: Mapped[object | None] = mapped_column(Numeric(60, 24), nullable=True)
    profit_kind: Mapped[str] = mapped_column(String(12))
    asset_type: Mapped[str] = mapped_column(String(12))
    market: Mapped[str] = mapped_column(String(30))
    market_symbol: Mapped[str] = mapped_column(String(60))
    note: Mapped[str] = mapped_column(String(300))
    source_choice: Mapped[str | None] = mapped_column(String(10), nullable=True)
    archived: Mapped[bool] = mapped_column()
    as_of: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)

class ManualSubmission(Owned, Base):
    __tablename__ = 'manual_submissions'
    __table_args__ = (UniqueConstraint('owner_id', 'request_id'),)
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    request_id: Mapped[str] = mapped_column(String(36))
    digest: Mapped[str] = mapped_column(String(64))
    saved: Mapped[int] = mapped_column(Integer)

class HoldingLink(Owned, Base):
    __tablename__ = 'holding_links'
    __table_args__ = (UniqueConstraint('owner_id', 'account_id', 'symbol'),)
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    account_id: Mapped[str] = mapped_column(String(36))
    symbol: Mapped[str] = mapped_column(String(40))
    url: Mapped[str] = mapped_column(String(450))


class ResearchProfile(Owned, Base):
    __tablename__ = 'research_profiles'
    __table_args__ = (
        UniqueConstraint('owner_id', 'id', name='uq_research_profiles_owner_id_id'),
        Index('ix_research_profiles_owner_updated', 'owner_id', 'updated_at'),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    display_name: Mapped[str] = mapped_column(String(160))
    asset_type: Mapped[str] = mapped_column(String(20), default='other')
    market: Mapped[str] = mapped_column(String(30), default='')
    currency: Mapped[str] = mapped_column(String(20), default='')
    raw_symbol: Mapped[str] = mapped_column(String(40), default='')
    canonical_code: Mapped[str] = mapped_column(String(60), default='')
    provider_symbol: Mapped[str] = mapped_column(String(60), default='')
    exchange: Mapped[str] = mapped_column(String(60), default='')
    external_ids: Mapped[dict] = mapped_column(JSON, default=dict)
    field_sources: Mapped[dict] = mapped_column(JSON, default=dict)
    manual_locks: Mapped[dict] = mapped_column(JSON, default=dict)
    pending_suggestions: Mapped[dict] = mapped_column(JSON, default=dict)
    identity_status: Mapped[str] = mapped_column(String(24), default='unconfirmed')
    verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    version: Mapped[int] = mapped_column(Integer, default=1)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now, onupdate=now)


class ProfileBinding(Owned, Base):
    __tablename__ = 'profile_bindings'
    __table_args__ = (
        ForeignKeyConstraint(
            ['owner_id', 'profile_id'],
            ['research_profiles.owner_id', 'research_profiles.id'],
            name='fk_profile_bindings_owner_profile',
            ondelete='RESTRICT',
        ),
        CheckConstraint(
            '(is_active IS TRUE AND effective_to IS NULL) OR (is_active IS FALSE AND effective_to IS NOT NULL)',
            name='ck_profile_bindings_active_window',
        ),
        Index('ix_profile_bindings_owner_profile_active', 'owner_id', 'profile_id', 'is_active'),
        Index(
            'uq_profile_bindings_owner_asset_active',
            'owner_id',
            'asset_key',
            unique=True,
            postgresql_where=text('is_active IS TRUE'),
        ),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    profile_id: Mapped[str] = mapped_column(String(36))
    asset_key: Mapped[str] = mapped_column(String(160))
    raw_symbol: Mapped[str] = mapped_column(String(40), default='')
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    effective_from: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    effective_to: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    reason: Mapped[str] = mapped_column(String(200), default='')
    previous_asset_key: Mapped[str | None] = mapped_column(String(160), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class ProfilePreference(Owned, Base):
    __tablename__ = 'profile_preferences'
    __table_args__ = (
        UniqueConstraint('owner_id', 'profile_id', name='uq_profile_preferences_owner_profile'),
        ForeignKeyConstraint(
            ['owner_id', 'profile_id'],
            ['research_profiles.owner_id', 'research_profiles.id'],
            name='fk_profile_preferences_owner_profile',
            ondelete='CASCADE',
        ),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    profile_id: Mapped[str] = mapped_column(String(36))
    tags: Mapped[list] = mapped_column(JSON, default=list)
    bookmarks: Mapped[list] = mapped_column(JSON, default=list)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now, onupdate=now)


class ResearchJob(Owned, Base):
    __tablename__ = 'research_jobs'
    __table_args__ = (
        CheckConstraint(
            "status IN ('queued', 'running', 'succeeded', 'partial', 'failed', 'cancelled')",
            name='ck_research_jobs_status',
        ),
        CheckConstraint(
            'attempts >= 0 AND max_attempts >= 1',
            name='ck_research_jobs_attempts',
        ),
        Index(
            'uq_research_jobs_owner_dedup_active',
            'owner_id',
            'dedup_key',
            unique=True,
            postgresql_where=text("status IN ('queued', 'running')"),
        ),
        Index('ix_research_jobs_owner_dedup', 'owner_id', 'dedup_key', 'created_at'),
        Index('ix_research_jobs_claim', 'status', 'next_run_at', 'created_at'),
        Index('ix_research_jobs_lease', 'status', 'lease_until'),
        Index('ix_research_jobs_owner_created', 'owner_id', 'created_at'),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    kind: Mapped[str] = mapped_column(String(40))
    scope_key: Mapped[str] = mapped_column(String(200))
    scope_payload: Mapped[dict] = mapped_column(JSON, default=dict)
    input_version: Mapped[str] = mapped_column(String(80))
    dedup_key: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(20), default='queued')
    cursor: Mapped[dict] = mapped_column(JSON, default=dict)
    result_summary: Mapped[dict] = mapped_column(JSON, default=dict)
    lease_token: Mapped[str | None] = mapped_column(String(36), nullable=True)
    lease_owner: Mapped[str | None] = mapped_column(String(80), nullable=True)
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    next_run_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    max_attempts: Mapped[int] = mapped_column(Integer, default=3)
    ledger_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    cancel_requested: Mapped[bool] = mapped_column(Boolean, default=False)
    error_code: Mapped[str | None] = mapped_column(String(48), nullable=True)
    error_message: Mapped[str | None] = mapped_column(String(300), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now, onupdate=now)


class HistoricalPriceBar(Base):
    """Public historical daily price/NAV evidence (A2, migration 0008).

    Strictly public market data (no owner private fields). Preserves market trading_date,
    Beijing business_date_bj, price_basis, source, version, split/dividend facts, and
    available_at to prevent look-ahead bias and dividend double-counting.
    """

    __tablename__ = 'historical_price_bars'
    __table_args__ = (
        CheckConstraint('close_price > 0', name='ck_hist_price_bars_positive'),
        CheckConstraint('version >= 1', name='ck_hist_price_bars_version'),
        Index(
            'uq_hist_price_bars_key',
            'market',
            'symbol',
            'trading_date',
            'price_basis',
            'source',
            'version',
            unique=True,
        ),
        Index('ix_hist_price_bars_lookup_bj', 'market', 'symbol', 'business_date_bj', 'price_basis'),
        Index('ix_hist_price_bars_lookup_td', 'market', 'symbol', 'trading_date'),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    market: Mapped[str] = mapped_column(String(24))
    symbol: Mapped[str] = mapped_column(String(80))
    trading_date: Mapped[date] = mapped_column(Date)
    business_date_bj: Mapped[date] = mapped_column(Date)
    price_basis: Mapped[str] = mapped_column(String(32))
    source: Mapped[str] = mapped_column(String(48))
    version: Mapped[int] = mapped_column(Integer, default=1)
    close_price: Mapped[Decimal] = mapped_column(Numeric(24, 10))
    currency: Mapped[str] = mapped_column(String(16), default='')
    split_numerator: Mapped[Decimal | None] = mapped_column(Numeric(18, 8), nullable=True)
    split_denominator: Mapped[Decimal | None] = mapped_column(Numeric(18, 8), nullable=True)
    cash_dividend: Mapped[Decimal | None] = mapped_column(Numeric(24, 10), nullable=True)
    is_official: Mapped[bool] = mapped_column(Boolean, default=True)
    is_estimated: Mapped[bool] = mapped_column(Boolean, default=False)
    available_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    payload: Mapped[dict] = mapped_column(JSON, default=dict)


class AnalyticsRecalcMark(Owned, Base):
    """Owner-isolated invalidation & recalculation version log (A2, migration 0008)."""

    __tablename__ = 'analytics_recalc_marks'
    __table_args__ = (
        CheckConstraint('calculation_version >= 1', name='ck_analytics_recalc_calc_ver'),
        Index(
            'ix_analytics_recalc_owner_cur_date',
            'owner_id',
            'currency',
            'earliest_affected_date',
            'created_at',
        ),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    currency: Mapped[str] = mapped_column(String(16))
    earliest_affected_date: Mapped[date] = mapped_column(Date)
    reason: Mapped[str] = mapped_column(String(48))
    input_version: Mapped[str] = mapped_column(String(80))
    calculation_version: Mapped[int] = mapped_column(Integer, default=2)
    invalidated_summaries: Mapped[dict] = mapped_column(JSON, default=dict)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class InstrumentConstituent(Base):
    """ETF / fund constituent disclosures with report_date & point-in-time disclosed_at (A5, migration 0009).

    Supports both public verifiable snapshots (`scope='public'`, `owner_id IS NULL`) and
    strictly owner-isolated private imports (`scope='private'`, `owner_id IS NOT NULL`).
    """

    __tablename__ = 'instrument_constituents'
    __table_args__ = (
        CheckConstraint("scope IN ('public', 'private')", name='ck_inst_const_scope'),
        CheckConstraint(
            "(scope = 'public' AND owner_id IS NULL) OR (scope = 'private' AND owner_id IS NOT NULL)",
            name='ck_inst_const_owner_scope',
        ),
        CheckConstraint('weight > 0 AND weight <= 1', name='ck_inst_const_weight_range'),
        CheckConstraint('version >= 1', name='ck_inst_const_version'),
        CheckConstraint('parent_key <> child_key', name='ck_inst_const_no_self_loop'),
        Index(
            'uq_inst_const_public_key',
            'parent_key',
            'child_key',
            'report_date',
            'source',
            'version',
            unique=True,
            postgresql_where=text("scope = 'public'"),
        ),
        Index(
            'uq_inst_const_private_key',
            'owner_id',
            'parent_key',
            'child_key',
            'report_date',
            'source',
            'version',
            unique=True,
            postgresql_where=text("scope = 'private'"),
        ),
        Index('ix_inst_const_parent_report', 'parent_key', 'report_date', 'scope', 'owner_id'),
        Index('ix_inst_const_parent_disclosed', 'parent_key', 'disclosed_at', 'scope', 'owner_id'),
        Index('ix_inst_const_owner_scope', 'owner_id', 'scope'),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    scope: Mapped[str] = mapped_column(String(16), default='private')
    owner_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    parent_key: Mapped[str] = mapped_column(String(160))
    child_key: Mapped[str] = mapped_column(String(160))
    child_symbol: Mapped[str] = mapped_column(String(80), default='')
    child_name: Mapped[str] = mapped_column(String(160), default='')
    weight: Mapped[Decimal] = mapped_column(Numeric(18, 10))
    report_date: Mapped[date] = mapped_column(Date)
    disclosed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    source: Mapped[str] = mapped_column(String(64))
    version: Mapped[int] = mapped_column(Integer, default=1)
    payload: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class NewsItem(Base):
    """Public raw news / disclosure evidence item (N1, migration 0010).

    Strictly public (no owner_id or private fields). Deduplicated by
    `(source, external_id, content_version)`; revisions append a new version
    and link to the prior version via `supersedes_item_id`.
    """

    __tablename__ = 'news_items'
    __table_args__ = (
        CheckConstraint('content_version >= 1', name='ck_news_items_content_version'),
        CheckConstraint(
            "correction_status IN ('original', 'amended', 'retracted')",
            name='ck_news_items_correction_status',
        ),
        CheckConstraint(
            "quality_status IN ('passed', 'degraded', 'rejected')",
            name='ck_news_items_quality_status',
        ),
        ForeignKeyConstraint(
            ['supersedes_item_id'],
            ['news_items.id'],
            name='fk_news_items_supersedes',
            ondelete='SET NULL',
        ),
        Index(
            'uq_news_items_source_ext_ver',
            'source',
            'external_id',
            'content_version',
            unique=True,
        ),
        Index('ix_news_items_source_ext', 'source', 'external_id'),
        Index('ix_news_items_published', 'published_at', 'id'),
        Index('ix_news_items_entity', 'entity_key', 'published_at'),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    source: Mapped[str] = mapped_column(String(48))
    external_id: Mapped[str] = mapped_column(String(160))
    content_version: Mapped[int] = mapped_column(Integer, default=1)
    canonical_url: Mapped[str] = mapped_column(String(450))
    title: Mapped[str] = mapped_column(String(300))
    summary: Mapped[str] = mapped_column(Text, default='')
    published_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    evidence_locator: Mapped[dict] = mapped_column(JSON, default=dict)
    parser_version: Mapped[str] = mapped_column(String(32), default='v1')
    content_sha256: Mapped[str] = mapped_column(String(64), default='')
    entity_key: Mapped[str] = mapped_column(String(160), default='')
    entity_name: Mapped[str] = mapped_column(String(160), default='')
    correction_status: Mapped[str] = mapped_column(String(24), default='original')
    supersedes_item_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    quality_status: Mapped[str] = mapped_column(String(24), default='passed')
    quality_issues: Mapped[list] = mapped_column(JSON, default=list)
    is_official: Mapped[bool] = mapped_column(Boolean, default=True)
    payload: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class ResearchEvent(Base):
    """Public normalized research event aggregating one or more `news_items` (N1, migration 0010)."""

    __tablename__ = 'research_events'
    __table_args__ = (
        UniqueConstraint('event_key', name='uq_research_events_event_key'),
        CheckConstraint(
            "status IN ('scheduled', 'published', 'revised', 'retracted')",
            name='ck_research_events_status',
        ),
        CheckConstraint(
            "quality_status IN ('passed', 'degraded', 'rejected')",
            name='ck_research_events_quality_status',
        ),
        CheckConstraint('revision_count >= 0', name='ck_research_events_revision_count'),
        ForeignKeyConstraint(
            ['latest_evidence_id'],
            ['news_items.id'],
            name='fk_research_events_latest_evidence',
            ondelete='SET NULL',
        ),
        Index('ix_research_events_occurred', 'occurred_at', 'id'),
        Index('ix_research_events_scheduled', 'scheduled_at', 'id'),
        Index('ix_research_events_subject', 'subject_key', 'status'),
        Index('ix_research_events_status_quality', 'status', 'quality_status'),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    event_key: Mapped[str] = mapped_column(String(200))
    subject_key: Mapped[str] = mapped_column(String(160))
    subject_name: Mapped[str] = mapped_column(String(160), default='')
    market: Mapped[str] = mapped_column(String(30), default='')
    currency: Mapped[str] = mapped_column(String(20), default='')
    event_type: Mapped[str] = mapped_column(String(48))
    title: Mapped[str] = mapped_column(String(300))
    summary: Mapped[str] = mapped_column(Text, default='')
    scheduled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    occurred_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    status: Mapped[str] = mapped_column(String(24), default='published')
    quality_status: Mapped[str] = mapped_column(String(24), default='passed')
    quality_issues: Mapped[list] = mapped_column(JSON, default=list)
    revision_count: Mapped[int] = mapped_column(Integer, default=0)
    latest_evidence_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    tags: Mapped[list] = mapped_column(JSON, default=list)
    payload: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now, onupdate=now)


class ResearchEventEvidence(Base):
    """Public M:N link between `research_events` and `news_items` with relation semantics (N1, migration 0010)."""

    __tablename__ = 'research_event_evidences'
    __table_args__ = (
        CheckConstraint(
            "relation_type IN ('primary', 'corroborating', 'amendment', 'retraction', 'schedule_source')",
            name='ck_event_evidence_relation_type',
        ),
        ForeignKeyConstraint(
            ['event_id'],
            ['research_events.id'],
            name='fk_event_evidence_event',
            ondelete='CASCADE',
        ),
        ForeignKeyConstraint(
            ['news_item_id'],
            ['news_items.id'],
            name='fk_event_evidence_item',
            ondelete='CASCADE',
        ),
        Index('uq_event_evidence_pair', 'event_id', 'news_item_id', unique=True),
        Index('ix_event_evidence_event', 'event_id', 'created_at'),
        Index('ix_event_evidence_item', 'news_item_id'),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    event_id: Mapped[str] = mapped_column(String(36))
    news_item_id: Mapped[str] = mapped_column(String(36))
    relation_type: Mapped[str] = mapped_column(String(24), default='primary')
    is_primary: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class ProfileEventMatch(Owned, Base):
    """Owner-isolated match between an owned `ResearchProfile` and a public `ResearchEvent` (N1, migration 0010)."""

    __tablename__ = 'profile_event_matches'
    __table_args__ = (
        UniqueConstraint(
            'owner_id',
            'profile_id',
            'event_id',
            name='uq_profile_event_matches_owner_prof_ev',
        ),
        CheckConstraint(
            "match_path IN ('direct_asset_key', 'external_id', 'canonical_code', 'tag_match')",
            name='ck_profile_event_matches_path',
        ),
        CheckConstraint(
            'relevance_score >= 0 AND relevance_score <= 1000',
            name='ck_profile_event_matches_score',
        ),
        CheckConstraint('binding_version >= 1', name='ck_profile_event_matches_binding_ver'),
        ForeignKeyConstraint(
            ['owner_id', 'profile_id'],
            ['research_profiles.owner_id', 'research_profiles.id'],
            name='fk_profile_event_matches_owner_profile',
            ondelete='CASCADE',
        ),
        ForeignKeyConstraint(
            ['event_id'],
            ['research_events.id'],
            name='fk_profile_event_matches_event',
            ondelete='CASCADE',
        ),
        Index('ix_profile_event_matches_owner_ev', 'owner_id', 'event_id'),
        Index('ix_profile_event_matches_owner_prof', 'owner_id', 'profile_id'),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    profile_id: Mapped[str] = mapped_column(String(36))
    event_id: Mapped[str] = mapped_column(String(36))
    match_path: Mapped[str] = mapped_column(String(32))
    match_reason: Mapped[str] = mapped_column(String(200), default='')
    relevance_score: Mapped[int] = mapped_column(Integer, default=100)
    binding_version: Mapped[int] = mapped_column(Integer, default=1)
    matched_asset_key: Mapped[str | None] = mapped_column(String(160), nullable=True)
    holding_snapshot: Mapped[dict] = mapped_column(JSON, default=dict)
    computed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class ProfileRefreshState(Owned, Base):
    """Owner-isolated per-profile source refresh watermark & coverage status (N1, migration 0010)."""

    __tablename__ = 'profile_refresh_states'
    __table_args__ = (
        UniqueConstraint(
            'owner_id',
            'profile_id',
            'source',
            name='uq_profile_refresh_states_owner_prof_src',
        ),
        CheckConstraint(
            "status IN ('ok_no_new', 'ok_with_events', 'never_refreshed', 'failed', 'stale')",
            name='ck_profile_refresh_states_status',
        ),
        ForeignKeyConstraint(
            ['owner_id', 'profile_id'],
            ['research_profiles.owner_id', 'research_profiles.id'],
            name='fk_profile_refresh_states_owner_profile',
            ondelete='CASCADE',
        ),
        Index('ix_profile_refresh_states_owner_prof', 'owner_id', 'profile_id'),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    profile_id: Mapped[str] = mapped_column(String(36))
    source: Mapped[str] = mapped_column(String(48), default='default')
    status: Mapped[str] = mapped_column(String(24), default='never_refreshed')
    last_success_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    coverage_from: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    coverage_to: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    failure_reason: Mapped[str | None] = mapped_column(String(300), nullable=True)
    watermark_payload: Mapped[dict] = mapped_column(JSON, default=dict)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now, onupdate=now)

@event.listens_for(OrmSession, 'do_orm_execute')
def isolate_reads(state):
    """HTTP identity is propagated to sync handlers by ContextVar; workers run unscoped."""
    owner = request_owner.get()
    if owner is not None:
        state.statement = state.statement.options(with_loader_criteria(
            Owned, lambda cls: cls.owner_id == owner, include_aliases=True))

@event.listens_for(OrmSession, 'before_flush')
def isolate_writes(session, context, instances):
    owner = request_owner.get()
    if owner is None:
        return  # Trusted local bootstrap, migration and workers only.
    for obj in session.new:
        if isinstance(obj, Owned):
            if obj.owner_id and obj.owner_id != owner:
                raise ValueError('不能写入其他用户的数据。')
            obj.owner_id = owner
    for obj in list(session.dirty) + list(session.deleted):
        if isinstance(obj, Owned) and obj.owner_id != owner:
            raise ValueError('不能修改其他用户的数据。')

