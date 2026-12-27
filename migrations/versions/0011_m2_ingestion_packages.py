"""M2 additive migration: ingestion packages, per-attachment evidence, dedicated OCR slot,
and snapshot commit/archive traceability (migration 0011).

Explicit Alembic DDL only (idempotent checks so both fresh DBs and upgraded 0010 DBs succeed cleanly).
"""
from alembic import op
import sqlalchemy as sa

revision = '0011'
down_revision = '0010'
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing_tables = set(inspector.get_table_names())

    # 1. Additive columns & composite unique key on import_sources
    if 'import_sources' in existing_tables:
        src_cols = {c['name'] for c in inspector.get_columns('import_sources')}
        if 'source_kind' not in src_cols:
            op.add_column(
                'import_sources',
                sa.Column('source_kind', sa.String(length=24), nullable=False, server_default='file'),
            )
        if 'package_manifest_version' not in src_cols:
            op.add_column(
                'import_sources',
                sa.Column('package_manifest_version', sa.Integer(), nullable=False, server_default='0'),
            )
        if 'package_fingerprint' not in src_cols:
            op.add_column(
                'import_sources',
                sa.Column('package_fingerprint', sa.String(length=64), nullable=True),
            )
            op.create_index('ix_import_sources_pkg_fp', 'import_sources', ['owner_id', 'package_fingerprint'])
        if 'parent_source_id' not in src_cols:
            op.add_column(
                'import_sources',
                sa.Column('parent_source_id', sa.String(length=36), nullable=True),
            )
            op.create_index('ix_import_sources_parent_src', 'import_sources', ['owner_id', 'parent_source_id'])
        if 'parent_parse_version_id' not in src_cols:
            op.add_column(
                'import_sources',
                sa.Column('parent_parse_version_id', sa.String(length=36), nullable=True),
            )
        if 'parent_commit_group_id' not in src_cols:
            op.add_column(
                'import_sources',
                sa.Column('parent_commit_group_id', sa.String(length=36), nullable=True),
            )
            op.create_index('ix_import_sources_parent_grp', 'import_sources', ['owner_id', 'parent_commit_group_id'])
        if 'extract_generation' not in src_cols:
            op.add_column(
                'import_sources',
                sa.Column('extract_generation', sa.Integer(), nullable=False, server_default='0'),
            )
        src_uqs = {uq['name'] for uq in inspector.get_unique_constraints('import_sources') if uq.get('name')}
        if 'uq_import_sources_owner_id' not in src_uqs:
            op.create_unique_constraint('uq_import_sources_owner_id', 'import_sources', ['owner_id', 'id'])

    # 2. New table: import_source_attachments (owner-scoped composite FK -> import_sources)
    if 'import_source_attachments' not in existing_tables:
        op.create_table(
            'import_source_attachments',
            sa.Column('id', sa.String(length=36), nullable=False),
            sa.Column('owner_id', sa.String(length=36), nullable=False),
            sa.Column('source_id', sa.String(length=36), nullable=False),
            sa.Column('filename', sa.String(length=255), nullable=False),
            sa.Column('suffix', sa.String(length=16), nullable=False, server_default=''),
            sa.Column('mime_type', sa.String(length=120), nullable=False, server_default=''),
            sa.Column('byte_size', sa.Integer(), nullable=False, server_default='0'),
            sa.Column('sha256', sa.String(length=64), nullable=False),
            sa.Column('storage_key', sa.String(length=300), nullable=False),
            sa.Column('archived_storage_key', sa.String(length=300), nullable=True),
            sa.Column('storage_status', sa.String(length=24), nullable=False, server_default='active'),
            sa.Column('page_count', sa.Integer(), nullable=True),
            sa.Column('width', sa.Integer(), nullable=True),
            sa.Column('height', sa.Integer(), nullable=True),
            sa.Column('sort_order', sa.Integer(), nullable=False, server_default='0'),
            sa.Column('active_in_manifest', sa.Boolean(), nullable=False, server_default=sa.text('true')),
            sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
            sa.PrimaryKeyConstraint('id'),
            sa.UniqueConstraint('owner_id', 'id', name='uq_import_att_owner_id'),
            sa.ForeignKeyConstraint(
                ['owner_id', 'source_id'],
                ['import_sources.owner_id', 'import_sources.id'],
                name='fk_import_att_owner_source',
                ondelete='CASCADE',
            ),
        )
        op.create_index('ix_import_source_attachments_owner_id', 'import_source_attachments', ['owner_id'])
        op.create_index('ix_import_att_owner_source_order', 'import_source_attachments', ['owner_id', 'source_id', 'sort_order'])
        op.create_index('ix_import_att_owner_sha', 'import_source_attachments', ['owner_id', 'sha256'])

    # 3. New table: import_extraction_jobs (dedicated M2 single-concurrency OCR slot)
    if 'import_extraction_jobs' not in existing_tables:
        op.create_table(
            'import_extraction_jobs',
            sa.Column('id', sa.String(length=36), nullable=False),
            sa.Column('owner_id', sa.String(length=36), nullable=False),
            sa.Column('source_id', sa.String(length=36), nullable=False),
            sa.Column('generation', sa.Integer(), nullable=False),
            sa.Column('manifest_version', sa.Integer(), nullable=False, server_default='0'),
            sa.Column('manifest_fingerprint', sa.String(length=64), nullable=False, server_default=''),
            sa.Column('status', sa.String(length=24), nullable=False, server_default='queued'),
            sa.Column('completed_pages', sa.Integer(), nullable=False, server_default='0'),
            sa.Column('total_pages', sa.Integer(), nullable=True),
            sa.Column('failed_pages', sa.JSON(), nullable=False),
            sa.Column('page_results', sa.JSON(), nullable=False),
            sa.Column('error_code', sa.String(length=64), nullable=True),
            sa.Column('error_message', sa.String(length=300), nullable=True),
            sa.Column('lease_token', sa.String(length=64), nullable=True),
            sa.Column('lease_owner', sa.String(length=80), nullable=True),
            sa.Column('lease_until', sa.DateTime(timezone=True), nullable=True),
            sa.Column('cancel_requested', sa.Boolean(), nullable=False, server_default=sa.text('false')),
            sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
            sa.Column('started_at', sa.DateTime(timezone=True), nullable=True),
            sa.Column('finished_at', sa.DateTime(timezone=True), nullable=True),
            sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
            sa.PrimaryKeyConstraint('id'),
            sa.UniqueConstraint('owner_id', 'source_id', 'generation', name='uq_import_extract_owner_src_gen'),
            sa.ForeignKeyConstraint(
                ['owner_id', 'source_id'],
                ['import_sources.owner_id', 'import_sources.id'],
                name='fk_import_extract_owner_source',
                ondelete='CASCADE',
            ),
        )
        op.create_index('ix_import_extraction_jobs_owner_id', 'import_extraction_jobs', ['owner_id'])
        op.create_index('ix_import_extract_status_created', 'import_extraction_jobs', ['status', 'created_at'])

    # 4. Additive columns on import_commit_groups (per-attachment archive + derived parent link)
    if 'import_commit_groups' in existing_tables:
        grp_cols = {c['name'] for c in inspector.get_columns('import_commit_groups')}
        if 'archived_manifest_key' not in grp_cols:
            op.add_column('import_commit_groups', sa.Column('archived_manifest_key', sa.String(length=300), nullable=True))
        if 'archived_attachments' not in grp_cols:
            op.add_column('import_commit_groups', sa.Column('archived_attachments', sa.JSON(), nullable=True))
        if 'parent_commit_group_id' not in grp_cols:
            op.add_column('import_commit_groups', sa.Column('parent_commit_group_id', sa.String(length=36), nullable=True))
            op.create_index('ix_import_commit_groups_parent', 'import_commit_groups', ['owner_id', 'parent_commit_group_id'])

    # 5. Additive columns on import_commit_items (manual_snapshot before/after + source_choice traceability)
    if 'import_commit_items' in existing_tables:
        item_cols = {c['name'] for c in inspector.get_columns('import_commit_items')}
        if 'before_snapshot_id' not in item_cols:
            op.add_column('import_commit_items', sa.Column('before_snapshot_id', sa.String(length=36), nullable=True))
        if 'after_snapshot_id' not in item_cols:
            op.add_column('import_commit_items', sa.Column('after_snapshot_id', sa.String(length=36), nullable=True))
        if 'prior_source_choice' not in item_cols:
            op.add_column('import_commit_items', sa.Column('prior_source_choice', sa.String(length=24), nullable=True))
        if 'symbol' not in item_cols:
            op.add_column('import_commit_items', sa.Column('symbol', sa.String(length=60), nullable=True))


def downgrade():
    # Additive migration: keep downgrade safe without dropping historical committed data.
    pass
