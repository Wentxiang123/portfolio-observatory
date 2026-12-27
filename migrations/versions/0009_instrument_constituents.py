"""A5 additive instrument_constituents table (migration 0009).

Explicit Alembic DDL only (no metadata.create_all, never alters or drops existing tables).
Supports public static/disclosed snapshots (scope='public', owner_id IS NULL) and
owner-isolated private CSV imports (scope='private', owner_id IS NOT NULL), with separate
indexes for report_date and disclosed_at (point-in-time visibility) retrieval.
"""
from alembic import op
import sqlalchemy as sa

revision = '0009'
down_revision = '0008'
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing_tables = set(inspector.get_table_names())

    if 'instrument_constituents' not in existing_tables:
        op.create_table(
            'instrument_constituents',
            sa.Column('id', sa.String(length=36), nullable=False),
            sa.Column('scope', sa.String(length=16), nullable=False),
            sa.Column('owner_id', sa.String(length=36), nullable=True),
            sa.Column('parent_key', sa.String(length=160), nullable=False),
            sa.Column('child_key', sa.String(length=160), nullable=False),
            sa.Column('child_symbol', sa.String(length=80), nullable=False),
            sa.Column('child_name', sa.String(length=160), nullable=False),
            sa.Column('weight', sa.Numeric(precision=18, scale=10), nullable=False),
            sa.Column('report_date', sa.Date(), nullable=False),
            sa.Column('disclosed_at', sa.DateTime(timezone=True), nullable=False),
            sa.Column('source', sa.String(length=64), nullable=False),
            sa.Column('version', sa.Integer(), nullable=False),
            sa.Column('payload', sa.JSON(), nullable=False),
            sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
            sa.CheckConstraint(
                "scope IN ('public', 'private')",
                name='ck_inst_const_scope',
            ),
            sa.CheckConstraint(
                "(scope = 'public' AND owner_id IS NULL) OR (scope = 'private' AND owner_id IS NOT NULL)",
                name='ck_inst_const_owner_scope',
            ),
            sa.CheckConstraint(
                'weight > 0 AND weight <= 1',
                name='ck_inst_const_weight_range',
            ),
            sa.CheckConstraint(
                'version >= 1',
                name='ck_inst_const_version',
            ),
            sa.CheckConstraint(
                'parent_key <> child_key',
                name='ck_inst_const_no_self_loop',
            ),
            sa.PrimaryKeyConstraint('id'),
        )

    indexes = {idx['name'] for idx in sa.inspect(bind).get_indexes('instrument_constituents')}
    if 'uq_inst_const_public_key' not in indexes:
        op.create_index(
            'uq_inst_const_public_key',
            'instrument_constituents',
            ['parent_key', 'child_key', 'report_date', 'source', 'version'],
            unique=True,
            postgresql_where=sa.text("scope = 'public'"),
        )
    if 'uq_inst_const_private_key' not in indexes:
        op.create_index(
            'uq_inst_const_private_key',
            'instrument_constituents',
            ['owner_id', 'parent_key', 'child_key', 'report_date', 'source', 'version'],
            unique=True,
            postgresql_where=sa.text("scope = 'private'"),
        )
    if 'ix_inst_const_parent_report' not in indexes:
        op.create_index(
            'ix_inst_const_parent_report',
            'instrument_constituents',
            ['parent_key', 'report_date', 'scope', 'owner_id'],
            unique=False,
        )
    if 'ix_inst_const_parent_disclosed' not in indexes:
        op.create_index(
            'ix_inst_const_parent_disclosed',
            'instrument_constituents',
            ['parent_key', 'disclosed_at', 'scope', 'owner_id'],
            unique=False,
        )
    if 'ix_inst_const_owner_scope' not in indexes:
        op.create_index(
            'ix_inst_const_owner_scope',
            'instrument_constituents',
            ['owner_id', 'scope'],
            unique=False,
        )


def downgrade():
    raise RuntimeError('请使用升级前备份恢复；降级不会自动删除成分披露记录。')
