"""Sign-in limiting: failed attempt counter and lock time on users.

Revision ID: 0008_login_limiting
Revises: 0007_trigram_search_indexes
"""

from typing import Optional

from alembic import op
import sqlalchemy as sa

revision: str = "0008_login_limiting"
down_revision: Optional[str] = "0007_trigram_search_indexes"
branch_labels: Optional[str] = None
depends_on: Optional[str] = None


def upgrade() -> None:
    op.add_column("users", sa.Column("failed_logins", sa.Integer(), nullable=False, server_default="0"))
    op.alter_column("users", "failed_logins", server_default=None)
    op.add_column("users", sa.Column("locked_until", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    op.drop_column("users", "locked_until")
    op.drop_column("users", "failed_logins")
