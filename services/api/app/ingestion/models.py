"""M1a additive ORM models for account-independent import drafts, evidence, and commit groups.

All tables inherit `Owned` for strict `owner_id` query/flush isolation.
Zero legacy columns are altered or truncated: open platform display names use `String(120)`,
raw timestamps keep full text without coercion, and missing fees remain SQL `NULL` (never 0).
"""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import (
    Boolean,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    JSON,
    Numeric,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from ..db import Base, Owned, now, uid


class ImportSource(Owned, Base):
    """Account-independent uploaded bill/statement source draft (single file, package, or derived snapshot)."""
    __tablename__ = 'import_sources'
    __table_args__ = (
        UniqueConstraint('owner_id', 'id', name='uq_import_sources_owner_id'),
        Index('ix_import_sources_owner_sha', 'owner_id', 'sha256'),
        Index('ix_import_sources_owner_status', 'owner_id', 'status'),
        Index('ix_import_sources_pkg_fp', 'owner_id', 'package_fingerprint'),
        Index('ix_import_sources_parent_src', 'owner_id', 'parent_source_id'),
        Index('ix_import_sources_parent_grp', 'owner_id', 'parent_commit_group_id'),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    source_kind: Mapped[str] = mapped_column(String(24), default='file')  # file | package | derived_snapshot
    filename: Mapped[str] = mapped_column(String(255))
    suffix: Mapped[str] = mapped_column(String(16), default='')
    mime_hint: Mapped[str] = mapped_column(String(120), default='')
    sha256: Mapped[str] = mapped_column(String(64), index=True)
    byte_size: Mapped[int] = mapped_column(Integer, default=0)
    storage_key: Mapped[str] = mapped_column(String(300))
    storage_available: Mapped[bool] = mapped_column(Boolean, default=True)
    package_manifest_version: Mapped[int] = mapped_column(Integer, default=0)
    package_fingerprint: Mapped[str | None] = mapped_column(String(64), nullable=True)
    parent_source_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    parent_parse_version_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    parent_commit_group_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    extract_generation: Mapped[int] = mapped_column(Integer, default=0)
    # Open platform display name (user hint only, NEVER truncated to 30 chars or used to bypass L1!)
    platform_hint_display: Mapped[str] = mapped_column(String(120), default='')
    platform_id: Mapped[str] = mapped_column(String(64), default='custom')
    platform_display: Mapped[str] = mapped_column(String(120), default='')
    currency_hint: Mapped[str | None] = mapped_column(String(20), nullable=True)
    # Lifecycle: draft | extracting | review | blocked | committed | retracted | cancelled | failed
    status: Mapped[str] = mapped_column(String(24), default='draft')
    latest_version_no: Mapped[int] = mapped_column(Integer, default=0)
    active_commit_group_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    # Review state (never creates a financial Account before commit!)
    selected_account_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    new_account_spec: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    selected_mode: Mapped[str] = mapped_column(String(24), default='record_only')
    timezone_mode: Mapped[str] = mapped_column(String(24), default='auto')
    timezone_spec: Mapped[str | None] = mapped_column(String(64), nullable=True)
    timezone_confirmed: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now, onupdate=now)


class ImportSourceAttachment(Owned, Base):
    """Per-attachment evidence file inside a package source (composite owner FK)."""
    __tablename__ = 'import_source_attachments'
    __table_args__ = (
        UniqueConstraint('owner_id', 'id', name='uq_import_att_owner_id'),
        ForeignKeyConstraint(
            ['owner_id', 'source_id'],
            ['import_sources.owner_id', 'import_sources.id'],
            name='fk_import_att_owner_source',
            ondelete='CASCADE',
        ),
        Index('ix_import_att_owner_source_order', 'owner_id', 'source_id', 'sort_order'),
        Index('ix_import_att_owner_sha', 'owner_id', 'sha256'),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    source_id: Mapped[str] = mapped_column(String(36), nullable=False)
    filename: Mapped[str] = mapped_column(String(255))
    suffix: Mapped[str] = mapped_column(String(16), default='')
    mime_type: Mapped[str] = mapped_column(String(120), default='')
    byte_size: Mapped[int] = mapped_column(Integer, default=0)
    sha256: Mapped[str] = mapped_column(String(64))
    storage_key: Mapped[str] = mapped_column(String(300))
    archived_storage_key: Mapped[str | None] = mapped_column(String(300), nullable=True)
    storage_status: Mapped[str] = mapped_column(String(24), default='active')  # active | archived | expired | missing
    page_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    width: Mapped[int | None] = mapped_column(Integer, nullable=True)
    height: Mapped[int | None] = mapped_column(Integer, nullable=True)
    sort_order: Mapped[int] = mapped_column(Integer, default=0)
    active_in_manifest: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class ImportExtractionJob(Owned, Base):
    """Dedicated M2 single-concurrency OCR extraction slot progress & lease record."""
    __tablename__ = 'import_extraction_jobs'
    __table_args__ = (
        UniqueConstraint('owner_id', 'source_id', 'generation', name='uq_import_extract_owner_src_gen'),
        ForeignKeyConstraint(
            ['owner_id', 'source_id'],
            ['import_sources.owner_id', 'import_sources.id'],
            name='fk_import_extract_owner_source',
            ondelete='CASCADE',
        ),
        Index('ix_import_extract_status_created', 'status', 'created_at'),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    source_id: Mapped[str] = mapped_column(String(36), nullable=False)
    generation: Mapped[int] = mapped_column(Integer, nullable=False)
    manifest_version: Mapped[int] = mapped_column(Integer, default=0)
    manifest_fingerprint: Mapped[str] = mapped_column(String(64), default='')
    status: Mapped[str] = mapped_column(String(24), default='queued')
    completed_pages: Mapped[int] = mapped_column(Integer, default=0)
    total_pages: Mapped[int | None] = mapped_column(Integer, nullable=True)
    failed_pages: Mapped[list] = mapped_column(JSON, default=list)
    page_results: Mapped[list] = mapped_column(JSON, default=list)
    error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    error_message: Mapped[str | None] = mapped_column(String(300), nullable=True)
    lease_token: Mapped[str | None] = mapped_column(String(64), nullable=True)
    lease_owner: Mapped[str | None] = mapped_column(String(80), nullable=True)
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    cancel_requested: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now, onupdate=now)


class ImportParseVersion(Owned, Base):
    """Immutable parse/verification snapshot per source version (re-parse creates a new row)."""
    __tablename__ = 'import_parse_versions'
    __table_args__ = (
        UniqueConstraint('source_id', 'version_no', name='uq_import_parse_source_ver'),
        Index('ix_import_parse_owner_source', 'owner_id', 'source_id'),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    source_id: Mapped[str] = mapped_column(String(36), ForeignKey('import_sources.id', ondelete='CASCADE'), index=True)
    version_no: Mapped[int] = mapped_column(Integer)
    extractor_layer: Mapped[str] = mapped_column(String(16), default='L2')  # L0 | L1 | L2
    extractor_name: Mapped[str] = mapped_column(String(80), default='generic')
    rule_version: Mapped[str] = mapped_column(String(32), default='m1a.1')
    verdict: Mapped[str] = mapped_column(String(16), default='review')  # pass | review | blocked
    l1_certified: Mapped[bool] = mapped_column(Boolean, default=False)
    preview_digest: Mapped[str] = mapped_column(String(64), default='')
    # 4-bucket coverage: trade, verification, excluded, unresolved
    coverage_counts: Mapped[dict] = mapped_column(JSON, default=dict)
    sections: Mapped[list] = mapped_column(JSON, default=list)
    notes: Mapped[list] = mapped_column(JSON, default=list)
    hard_blocks: Mapped[list] = mapped_column(JSON, default=list)
    warnings: Mapped[list] = mapped_column(JSON, default=list)
    account_candidates: Mapped[list] = mapped_column(JSON, default=list)
    balance_checks: Mapped[dict] = mapped_column(JSON, default=dict)
    manual_edits: Mapped[list] = mapped_column(JSON, default=list)
    metadata_summary: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class ImportSourceRow(Owned, Base):
    """Source evidence row & normalized candidate fields (immutable original text kept alongside edits)."""
    __tablename__ = 'import_source_rows'
    __table_args__ = (
        Index('ix_import_source_rows_ver_idx', 'parse_version_id', 'row_index'),
        Index('ix_import_source_rows_owner_ext', 'owner_id', 'external_ref'),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    source_id: Mapped[str] = mapped_column(String(36), ForeignKey('import_sources.id', ondelete='CASCADE'), index=True)
    parse_version_id: Mapped[str] = mapped_column(String(36), ForeignKey('import_parse_versions.id', ondelete='CASCADE'), index=True)
    row_index: Mapped[int] = mapped_column(Integer)
    # Location evidence (sheet/row/PDF page/section)
    section_name: Mapped[str] = mapped_column(String(80), default='default')
    locator: Mapped[dict] = mapped_column(JSON, default=dict)
    raw_text: Mapped[str] = mapped_column(Text, default='')
    raw_data: Mapped[dict] = mapped_column(JSON, default=dict)
    # 4-bucket role: trade | verification | excluded | unresolved
    role: Mapped[str] = mapped_column(String(20), default='unresolved')
    role_reason: Mapped[str] = mapped_column(String(240), default='')
    included: Mapped[bool] = mapped_column(Boolean, default=False)
    # Extracted / normalized candidate fields (missing fee MUST stay NULL, NEVER 0!)
    external_ref: Mapped[str] = mapped_column(String(200), default='')
    kind: Mapped[str] = mapped_column(String(32), default='')
    symbol: Mapped[str] = mapped_column(String(60), default='')
    trade_currency: Mapped[str] = mapped_column(String(20), default='')
    settle_currency: Mapped[str] = mapped_column(String(20), default='')
    quantity: Mapped[object | None] = mapped_column(Numeric(60, 24), nullable=True)
    price: Mapped[object | None] = mapped_column(Numeric(60, 24), nullable=True)
    gross_amount: Mapped[object | None] = mapped_column(Numeric(60, 24), nullable=True)
    net_amount: Mapped[object | None] = mapped_column(Numeric(60, 24), nullable=True)
    fee: Mapped[object | None] = mapped_column(Numeric(60, 24), nullable=True)
    fee_currency: Mapped[str] = mapped_column(String(40), default='')
    fee_missing: Mapped[bool] = mapped_column(Boolean, default=False)
    fee_source: Mapped[str] = mapped_column(String(20), default='missing')  # raw | missing | manual
    # Time facts (raw immutable, no fabricated 15:00 on date-only!)
    raw_occurred_at: Mapped[str] = mapped_column(String(80), default='')
    has_explicit_tz: Mapped[bool] = mapped_column(Boolean, default=False)
    raw_local_dt: Mapped[str] = mapped_column(String(80), default='')
    time_precision: Mapped[str] = mapped_column(String(16), default='unknown')  # datetime | date | unknown
    occurred_at_utc: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    dst_issue: Mapped[str | None] = mapped_column(String(24), nullable=True)
    # Candidate provenance & verification flags
    field_sources: Mapped[dict] = mapped_column(JSON, default=dict)
    duplicate_status: Mapped[str] = mapped_column(String(24), default='none')  # none | exact | suspected | conflict
    issues: Mapped[list] = mapped_column(JSON, default=list)
    warnings: Mapped[list] = mapped_column(JSON, default=list)
    fx_pair_id: Mapped[str | None] = mapped_column(String(80), nullable=True)
    report_currency: Mapped[str] = mapped_column(String(20), default='')
    manual_override: Mapped[dict | None] = mapped_column(JSON, nullable=True)


class ImportCommitGroup(Owned, Base):
    """Atomic commit group linking an ImportSource parse version to legacy Batch(es) & targets."""
    __tablename__ = 'import_commit_groups'
    __table_args__ = (
        UniqueConstraint('owner_id', 'idempotency_key', name='uq_import_commit_owner_idem'),
        Index('ix_import_commit_owner_source', 'owner_id', 'source_id'),
        Index('ix_import_commit_groups_parent', 'owner_id', 'parent_commit_group_id'),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    source_id: Mapped[str] = mapped_column(String(36), ForeignKey('import_sources.id', ondelete='RESTRICT'), index=True)
    parse_version_id: Mapped[str] = mapped_column(String(36), ForeignKey('import_parse_versions.id', ondelete='RESTRICT'))
    account_id: Mapped[str] = mapped_column(String(36), index=True)
    batch_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    write_mode: Mapped[str] = mapped_column(String(24))  # record_only | position_action | ledger | manual_snapshot
    status: Mapped[str] = mapped_column(String(24), default='committed')  # committed | retracted
    idempotency_key: Mapped[str] = mapped_column(String(120))
    preview_digest: Mapped[str] = mapped_column(String(64), default='')
    created_account: Mapped[bool] = mapped_column(Boolean, default=False)
    archived_manifest_key: Mapped[str | None] = mapped_column(String(300), nullable=True)
    archived_attachments: Mapped[list | None] = mapped_column(JSON, nullable=True)
    parent_commit_group_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    summary: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    retracted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class ImportCommitItem(Owned, Base):
    """Traceability link from each committed candidate row to the target Event / pos_action / manual_snapshot ID."""
    __tablename__ = 'import_commit_items'
    __table_args__ = (
        Index('ix_import_commit_items_group', 'commit_group_id'),
        Index('ix_import_commit_items_target', 'target_kind', 'target_id'),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    commit_group_id: Mapped[str] = mapped_column(String(36), ForeignKey('import_commit_groups.id', ondelete='CASCADE'))
    source_row_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    external_ref: Mapped[str] = mapped_column(String(200), default='')
    target_kind: Mapped[str] = mapped_column(String(24))  # event | pos_action | record_only | manual_snapshot
    target_id: Mapped[str] = mapped_column(String(80))
    before_snapshot_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    after_snapshot_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    prior_source_choice: Mapped[str | None] = mapped_column(String(24), nullable=True)
    symbol: Mapped[str | None] = mapped_column(String(60), nullable=True)
    status: Mapped[str] = mapped_column(String(24), default='active')  # active | reverted
