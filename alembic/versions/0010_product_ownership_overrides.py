"""Analyst overrides of whether a product is ours or a competitor's.

Revision ID: 0010_product_ownership_overrides
Revises: 0009_product_relations
"""

from typing import Optional

from alembic import op
import sqlalchemy as sa

revision: str = "0010_product_ownership_overrides"
down_revision: Optional[str] = "0009_product_relations"
branch_labels: Optional[str] = None
depends_on: Optional[str] = None


def upgrade() -> None:
    op.create_table(
        "product_ownership_overrides",
        sa.Column("marketplace", sa.String(100), primary_key=True),
        sa.Column("product_id", sa.String(255), primary_key=True),
        sa.Column("is_ours", sa.Boolean(), nullable=False),
        sa.Column("decided_by", sa.String(150)),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["marketplace", "product_id"], ["products.marketplace", "products.product_id"],
                                ondelete="CASCADE", name="fk_ownership_product"),
    )


def downgrade() -> None:
    op.drop_table("product_ownership_overrides")
