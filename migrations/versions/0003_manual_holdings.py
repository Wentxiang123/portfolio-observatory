"""Keep manual valuations and links independent of imported transactions."""
from alembic import op
import sqlalchemy as sa

revision = '0003'
down_revision = '0002'
branch_labels = None
depends_on = None


def upgrade():
    existing = set(sa.inspect(op.get_bind()).get_table_names())
    # Historical initial migrations create current metadata on a fresh install.
    if 'manual_snapshots' not in existing:
        op.create_table(
            'manual_snapshots',
            sa.Column('id', sa.String(36), primary_key=True),
            sa.Column('owner_id', sa.String(36), nullable=False),
            sa.Column('account_id', sa.String(36), nullable=False),
            sa.Column('symbol', sa.String(40), nullable=False),
            sa.Column('value', sa.Numeric(60, 24), nullable=False),
            sa.Column('profit', sa.Numeric(60, 24)),
            sa.Column('cost', sa.Numeric(60, 24)),
            sa.Column('quantity', sa.Numeric(60, 24)),
            sa.Column('profit_kind', sa.String(12), nullable=False),
            sa.Column('asset_type', sa.String(12), nullable=False),
            sa.Column('market', sa.String(30), nullable=False),
            sa.Column('market_symbol', sa.String(60), nullable=False),
            sa.Column('note', sa.String(300), nullable=False),
            sa.Column('source_choice', sa.String(10)),
            sa.Column('archived', sa.Boolean(), nullable=False),
            sa.Column('as_of', sa.DateTime(timezone=True), nullable=False),
            sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        )
        op.create_index('ix_manual_snapshots_owner_id', 'manual_snapshots', ['owner_id'])
        op.create_index('ix_manual_snapshots_account_id', 'manual_snapshots', ['account_id'])
    if 'manual_submissions' not in existing:
        op.create_table(
            'manual_submissions',
            sa.Column('id', sa.String(36), primary_key=True),
            sa.Column('owner_id', sa.String(36), nullable=False),
            sa.Column('request_id', sa.String(36), nullable=False),
            sa.Column('digest', sa.String(64), nullable=False),
            sa.Column('saved', sa.Integer(), nullable=False),
            sa.UniqueConstraint('owner_id', 'request_id'),
        )
        op.create_index('ix_manual_submissions_owner_id', 'manual_submissions', ['owner_id'])
    if 'holding_links' not in existing:
        op.create_table(
            'holding_links',
            sa.Column('id', sa.String(36), primary_key=True),
            sa.Column('owner_id', sa.String(36), nullable=False),
            sa.Column('account_id', sa.String(36), nullable=False),
            sa.Column('symbol', sa.String(40), nullable=False),
            sa.Column('url', sa.String(450), nullable=False),
            sa.UniqueConstraint('owner_id', 'account_id', 'symbol'),
        )
        op.create_index('ix_holding_links_owner_id', 'holding_links', ['owner_id'])


def downgrade():
    raise RuntimeError('请使用升级前备份恢复；降级不会自动删除手动持仓。')
