"""Trigram indexes for "contains" (ILIKE) searches on product titles and vendor names.

PostgreSQL only (``pg_trgm``, a trusted extension the database owner may
create on PostgreSQL 13+). Skipped on other engines or when the extension is
not available on the server; searches then still work, just without the index.

Revision ID: 0007_trigram_search_indexes
Revises: 0006_jobs_and_schedules
"""

import logging
from typing import Optional

from alembic import op
import sqlalchemy as sa

revision: str = "0007_trigram_search_indexes"
down_revision: Optional[str] = "0006_jobs_and_schedules"
branch_labels: Optional[str] = None
depends_on: Optional[str] = None

log = logging.getLogger("alembic.runtime.migration")
INDEXES = (("ix_products_title_trgm", "products", "title"), ("ix_vendors_name_trgm", "vendors", "name"))


def _available(bind: sa.engine.Connection) -> bool:
    if bind.dialect.name != "postgresql":
        return False
    return bind.execute(sa.text("SELECT 1 FROM pg_available_extensions WHERE name = 'pg_trgm'")).first() is not None


def upgrade() -> None:
    bind = op.get_bind()
    if not _available(bind):
        log.warning("pg_trgm not available; trigram search indexes skipped")
        return
    op.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm")
    for name, table, column in INDEXES:
        # gin_trgm_ops serves ILIKE '%text%', which is how the app searches.
        op.execute(f"CREATE INDEX IF NOT EXISTS {name} ON {table} USING gin ({column} gin_trgm_ops)")


def downgrade() -> None:
    if op.get_bind().dialect.name != "postgresql":
        return
    for name, _table, _column in INDEXES:
        op.execute(f"DROP INDEX IF EXISTS {name}")
