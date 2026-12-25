from alembic import context
from app.db import engine, Base
from app import v3_models as _v3_models  # noqa: F401
from app.ingestion import models as _ingestion_models  # noqa: F401

with engine.connect() as connection:
    context.configure(connection=connection, target_metadata=Base.metadata)
    with context.begin_transaction():
        context.run_migrations()
