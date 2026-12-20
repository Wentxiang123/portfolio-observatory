"""A4 additive v3.0 relational schema (DCA, unified transactions, baselines, FX snapshots, curves, daily PnL, backup/job audit).

Strictly additive & idempotent: never drops or modifies legacy tables or `settings` rows.
"""
from alembic import op
import sqlalchemy as sa

revision = '0005'
down_revision = '0004'
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    # Import ORM metadata and create ONLY missing v3 tables additively (zero destructive DDL!)
    import sys
    from pathlib import Path
    api_dir = str(Path(__file__).resolve().parents[2] / 'services' / 'api')
    if api_dir not in sys.path:
        sys.path.insert(0, api_dir)
    from app import v3_models  # noqa: F401
    from app.db import Base

    inspector = sa.inspect(bind)
    existing = set(inspector.get_table_names())
    target_names = [
        'dca_plans',
        'dca_executions',
        'transactions',
        'transaction_legs',
        'position_baselines',
        'cash_balances',
        'fund_proxy_mappings',
        'fx_snapshots',
        'fx_rates',
        'portfolio_curve_days',
        'portfolio_curve_points',
        'asset_curve_points',
        'daily_pnl',
        'daily_pnl_assets',
        'backup_records',
        'job_runs',
    ]
    tables_to_create = [
        Base.metadata.tables[name]
        for name in target_names
        if name not in existing and name in Base.metadata.tables
    ]
    if tables_to_create:
        Base.metadata.create_all(bind=bind, tables=tables_to_create)


def downgrade():
    raise RuntimeError('请使用升级前备份恢复；降级不会自动删除 v3.0 关系表数据。')
