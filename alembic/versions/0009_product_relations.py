"""Recommendations seen on product pages ("customers also viewed").

Revision ID: 0009_product_relations
Revises: 0008_login_limiting
"""

from typing import Optional

from alembic import op
import sqlalchemy as sa

revision: str = "0009_product_relations"
down_revision: Optional[str] = "0008_login_limiting"
branch_labels: Optional[str] = None
depends_on: Optional[str] = None


def upgrade() -> None:
    op.create_table(
        "product_relations",
        sa.Column("marketplace", sa.String(100), primary_key=True),
        sa.Column("product_id", sa.String(255), primary_key=True),
        sa.Column("related_product_id", sa.String(255), primary_key=True),
        sa.Column("relation", sa.String(40), primary_key=True),
        sa.Column("position", sa.Integer()),
        sa.Column("times_seen", sa.Integer(), nullable=False),
        sa.Column("first_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["marketplace", "product_id"], ["products.marketplace", "products.product_id"],
                                ondelete="CASCADE", name="fk_relations_product"),
        sa.ForeignKeyConstraint(["marketplace", "related_product_id"],
                                ["products.marketplace", "products.product_id"],
                                ondelete="CASCADE", name="fk_relations_related_product"),
    )
    op.create_index("ix_relations_related", "product_relations", ["marketplace", "related_product_id"])


def downgrade() -> None:
    op.drop_table("product_relations")
