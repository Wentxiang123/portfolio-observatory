"""H5 additive research_jobs table with owner deduplication, lease/fencing, cursor & retry tracking.

Explicit Alembic DDL only (no metadata.create_all, never alters or drops legacy tables).
"""
from alembic import op
import sqlalchemy as sa

revision = '0007'
down_revision = '0006'
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing_tables = set(inspector.get_table_names())

    if 'research_jobs' not in existing_tables:
        op.create_table(
            'research_jobs',
            sa.Column('owner_id', sa.String(length=36), nullable=False),
            sa.Column('id', sa.String(length=36), nullable=False),
            sa.Column('kind', sa.String(length=40), nullable=False),
            sa.Column('scope_key', sa.String(length=200), nullable=False),
            sa.Column('scope_payload', sa.JSON(), nullable=False),
            sa.Column('input_version', sa.String(length=80), nullable=False),
            sa.Column('dedup_key', sa.String(length=64), nullable=False),
            sa.Column('status', sa.String(length=20), nullable=False),
            sa.Column('cursor', sa.JSON(), nullable=False),
            sa.Column('result_summary', sa.JSON(), nullable=False),
            sa.Column('lease_token', sa.String(length=36), nullable=True),
            sa.Column('lease_owner', sa.String(length=80), nullable=True),
            sa.Column('lease_until', sa.DateTime(timezone=True), nullable=True),
            sa.Column('next_run_at', sa.DateTime(timezone=True), nullable=False),
            sa.Column('attempts', sa.Integer(), nullable=False),
            sa.Column('max_attempts', sa.Integer(), nullable=False),
            sa.Column('ledger_version', sa.Integer(), nullable=True),
            sa.Column('cancel_requested', sa.Boolean(), nullable=False),
            sa.Column('error_code', sa.String(length=48), nullable=True),
            sa.Column('error_message', sa.String(length=300), nullable=True),
            sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
            sa.Column('started_at', sa.DateTime(timezone=True), nullable=True),
            sa.Column('finished_at', sa.DateTime(timezone=True), nullable=True),
            sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
            sa.CheckConstraint(
                "status IN ('queued', 'running', 'succeeded', 'partial', 'failed', 'cancelled')",
                name='ck_research_jobs_status',
            ),
            sa.CheckConstraint(
                'attempts >= 0 AND max_attempts >= 1',
                name='ck_research_jobs_attempts',
            ),
            sa.PrimaryKeyConstraint('id'),
        )

    existing_indexes = {idx['name'] for idx in sa.inspect(bind).get_indexes('research_jobs')}

    if 'ix_research_jobs_owner_id' not in existing_indexes:
        op.create_index('ix_research_jobs_owner_id', 'research_jobs', ['owner_id'], unique=False)
    if 'uq_research_jobs_owner_dedup_active' not in existing_indexes:
        op.create_index(
            'uq_research_jobs_owner_dedup_active',
            'research_jobs',
            ['owner_id', 'dedup_key'],
            unique=True,
            postgresql_where=sa.text("status IN ('queued', 'running')"),
        )
    if 'ix_research_jobs_owner_dedup' not in existing_indexes:
        op.create_index(
            'ix_research_jobs_owner_dedup',
            'research_jobs',
            ['owner_id', 'dedup_key', 'created_at'],
            unique=False,
        )
    if 'ix_research_jobs_claim' not in existing_indexes:
        op.create_index(
            'ix_research_jobs_claim',
            'research_jobs',
            ['status', 'next_run_at', 'created_at'],
            unique=False,
        )
    if 'ix_research_jobs_lease' not in existing_indexes:
        op.create_index(
            'ix_research_jobs_lease',
            'research_jobs',
            ['status', 'lease_until'],
            unique=False,
        )
    if 'ix_research_jobs_owner_created' not in existing_indexes:
        op.create_index(
            'ix_research_jobs_owner_created',
            'research_jobs',
            ['owner_id', 'created_at'],
            unique=False,
        )


def downgrade():
    raise RuntimeError('请使用升级前备份恢复；降级不会自动删除研究任务记录。')
