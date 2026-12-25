"""M1a additive unified bill ingestion schema (account-independent drafts, evidence & commit groups).

Strictly additive & idempotent: never alters, truncates, or drops legacy tables or columns.
"""
from alembic import op
import sqlalchemy as sa

revision = '0006'
down_revision = '0005'
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    import sys
    from pathlib import Path
    api_dir = str(Path(__file__).resolve().parents[2] / 'services' / 'api')
    if api_dir not in sys.path:
        sys.path.insert(0, api_dir)
    from app.ingestion import models as _ing_models  # noqa: F401
    from app.db import Base

    inspector = sa.inspect(bind)
    existing = set(inspector.get_table_names())
    target_names = [
        'import_sources',
        'import_parse_versions',
        'import_source_rows',
        'import_commit_groups',
        'import_commit_items',
    ]
    tables_to_create = [
        Base.metadata.tables[name]
        for name in target_names
        if name not in existing and name in Base.metadata.tables
    ]
    if tables_to_create:
        Base.metadata.create_all(bind=bind, tables=tables_to_create)


def downgrade():
    raise RuntimeError('请使用升级前备份恢复；降级不会自动删除 M1a 导入证据与追溯记录。')
