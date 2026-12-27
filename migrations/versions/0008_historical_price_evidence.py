"""A2 additive historical_price_bars & analytics_recalc_marks tables (migration 0008).

Explicit Alembic DDL only (no metadata.create_all, never alters or drops existing tables,
never duplicates daily_pnl or fx_snapshots/fx_rates).
"""
from alembic import op
import sqlalchemy as sa

revision = '0008'
down_revision = '0007'
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing_tables = set(inspector.get_table_names())

    if 'historical_price_bars' not in existing_tables:
        op.create_table(
            'historical_price_bars',
            sa.Column('id', sa.String(length=36), nullable=False),
            sa.Column('market', sa.String(length=24), nullable=False),
            sa.Column('symbol', sa.String(length=80), nullable=False),
            sa.Column('trading_date', sa.Date(), nullable=False),
            sa.Column('business_date_bj', sa.Date(), nullable=False),
            sa.Column('price_basis', sa.String(length=32), nullable=False),
            sa.Column('source', sa.String(length=48), nullable=False),
            sa.Column('version', sa.Integer(), nullable=False),
            sa.Column('close_price', sa.Numeric(precision=24, scale=10), nullable=False),
            sa.Column('currency', sa.String(length=16), nullable=False),
            sa.Column('split_numerator', sa.Numeric(precision=18, scale=8), nullable=True),
            sa.Column('split_denominator', sa.Numeric(precision=18, scale=8), nullable=True),
            sa.Column('cash_dividend', sa.Numeric(precision=24, scale=10), nullable=True),
            sa.Column('is_official', sa.Boolean(), nullable=False),
            sa.Column('is_estimated', sa.Boolean(), nullable=False),
            sa.Column('available_at', sa.DateTime(timezone=True), nullable=True),
            sa.Column('fetched_at', sa.DateTime(timezone=True), nullable=False),
            sa.Column('payload', sa.JSON(), nullable=False),
            sa.CheckConstraint('close_price > 0', name='ck_hist_price_bars_positive'),
            sa.CheckConstraint('version >= 1', name='ck_hist_price_bars_version'),
            sa.PrimaryKeyConstraint('id'),
        )

    bar_indexes = {idx['name'] for idx in sa.inspect(bind).get_indexes('historical_price_bars')}
    if 'uq_hist_price_bars_key' not in bar_indexes:
        op.create_index(
            'uq_hist_price_bars_key',
            'historical_price_bars',
            ['market', 'symbol', 'trading_date', 'price_basis', 'source', 'version'],
            unique=True,
        )
    if 'ix_hist_price_bars_lookup_bj' not in bar_indexes:
        op.create_index(
            'ix_hist_price_bars_lookup_bj',
            'historical_price_bars',
            ['market', 'symbol', 'business_date_bj', 'price_basis'],
            unique=False,
        )
    if 'ix_hist_price_bars_lookup_td' not in bar_indexes:
        op.create_index(
            'ix_hist_price_bars_lookup_td',
            'historical_price_bars',
            ['market', 'symbol', 'trading_date'],
            unique=False,
        )

    if 'analytics_recalc_marks' not in existing_tables:
        op.create_table(
            'analytics_recalc_marks',
            sa.Column('owner_id', sa.String(length=36), nullable=False),
            sa.Column('id', sa.String(length=36), nullable=False),
            sa.Column('currency', sa.String(length=16), nullable=False),
            sa.Column('earliest_affected_date', sa.Date(), nullable=False),
            sa.Column('reason', sa.String(length=48), nullable=False),
            sa.Column('input_version', sa.String(length=80), nullable=False),
            sa.Column('calculation_version', sa.Integer(), nullable=False),
            sa.Column('invalidated_summaries', sa.JSON(), nullable=False),
            sa.Column('resolved_at', sa.DateTime(timezone=True), nullable=True),
            sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
            sa.CheckConstraint('calculation_version >= 1', name='ck_analytics_recalc_calc_ver'),
            sa.PrimaryKeyConstraint('id'),
        )

    mark_indexes = {idx['name'] for idx in sa.inspect(bind).get_indexes('analytics_recalc_marks')}
    if 'ix_analytics_recalc_marks_owner_id' not in mark_indexes:
        op.create_index(
            'ix_analytics_recalc_marks_owner_id',
            'analytics_recalc_marks',
            ['owner_id'],
            unique=False,
        )
    if 'ix_analytics_recalc_owner_cur_date' not in mark_indexes:
        op.create_index(
            'ix_analytics_recalc_owner_cur_date',
            'analytics_recalc_marks',
            ['owner_id', 'currency', 'earliest_affected_date', 'created_at'],
            unique=False,
        )


def downgrade():
    raise RuntimeError('请使用升级前备份恢复；降级不会自动删除历史价格证据或重算记录。')
