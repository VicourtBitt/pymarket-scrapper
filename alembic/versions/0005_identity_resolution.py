"""Identity resolution queue, candidates, audit log, sync runs and users.

Revision ID: 0005_identity_resolution
Revises: 0004_marketplace_scoped_identity
"""

from typing import Optional

from alembic import op
import sqlalchemy as sa

revision: str = "0005_identity_resolution"
down_revision: Optional[str] = "0004_marketplace_scoped_identity"
branch_labels: Optional[str] = None
depends_on: Optional[str] = None


def upgrade() -> None:
    op.create_table(
        "users",
        sa.Column("user_id", sa.String(36), primary_key=True),
        sa.Column("username", sa.String(150), nullable=False, unique=True),
        sa.Column("password_hash", sa.String(255), nullable=False),
        sa.Column("is_admin", sa.Boolean(), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_login_at", sa.DateTime(timezone=True)),
    )
    op.create_table(
        "identity_sync_runs",
        sa.Column("sync_run_id", sa.String(36), primary_key=True),
        sa.Column("entity", sa.String(40), nullable=False),
        sa.Column("marketplace", sa.String(100)),
        sa.Column("status", sa.String(40), nullable=False),
        sa.Column("dry_run", sa.Boolean(), nullable=False),
        sa.Column("config_hash", sa.String(128)),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True)),
        sa.Column("counts", sa.JSON(), nullable=False),
        sa.Column("error_message", sa.String(4000)),
    )
    op.create_table(
        "identity_resolutions",
        sa.Column("resolution_id", sa.String(36), primary_key=True),
        sa.Column("entity", sa.String(40), nullable=False),
        sa.Column("marketplace", sa.String(100), nullable=False),
        sa.Column("local_id", sa.String(255), nullable=False),
        sa.Column("state", sa.String(40), nullable=False),
        sa.Column("method", sa.String(20)),
        sa.Column("external_key", sa.String(255)),
        sa.Column("top_score", sa.Numeric(5, 2)),
        sa.Column("local_fingerprint", sa.String(64), nullable=False),
        sa.Column("local_snapshot", sa.JSON(), nullable=False),
        sa.Column("decided_by", sa.String(36), sa.ForeignKey("users.user_id")),
        sa.Column("decided_at", sa.DateTime(timezone=True)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.UniqueConstraint("entity", "marketplace", "local_id", name="uq_identity_resolution_local"),
    )
    op.create_index(
        "ix_identity_resolutions_queue", "identity_resolutions", ["entity", "state", "top_score"]
    )
    op.create_table(
        "identity_candidates",
        sa.Column("candidate_id", sa.String(36), primary_key=True),
        sa.Column(
            "resolution_id", sa.String(36),
            sa.ForeignKey("identity_resolutions.resolution_id", ondelete="CASCADE"), nullable=False,
        ),
        sa.Column("external_key", sa.String(255), nullable=False),
        sa.Column("score", sa.Numeric(5, 2), nullable=False),
        sa.Column("signals", sa.JSON(), nullable=False),
        sa.Column("external_snapshot", sa.JSON(), nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column(
            "sync_run_id", sa.String(36),
            sa.ForeignKey("identity_sync_runs.sync_run_id", ondelete="SET NULL"),
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("resolution_id", "external_key", name="uq_identity_candidate_external"),
    )
    op.create_index("ix_identity_candidates_resolution_id", "identity_candidates", ["resolution_id"])
    op.create_table(
        "identity_review_events",
        sa.Column("event_id", sa.String(36), primary_key=True),
        sa.Column(
            "resolution_id", sa.String(36),
            sa.ForeignKey("identity_resolutions.resolution_id", ondelete="CASCADE"), nullable=False,
        ),
        sa.Column(
            "candidate_id", sa.String(36),
            sa.ForeignKey("identity_candidates.candidate_id", ondelete="SET NULL"),
        ),
        sa.Column("user_id", sa.String(36), sa.ForeignKey("users.user_id")),
        sa.Column("action", sa.String(40), nullable=False),
        sa.Column("from_state", sa.String(40)),
        sa.Column("to_state", sa.String(40)),
        sa.Column("note", sa.String(2000)),
        sa.Column("at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_identity_review_events_at", "identity_review_events", ["at"])
    op.create_index(
        "ix_identity_review_events_resolution_id", "identity_review_events", ["resolution_id"]
    )


def downgrade() -> None:
    op.drop_table("identity_review_events")
    op.drop_table("identity_candidates")
    op.drop_table("identity_resolutions")
    op.drop_table("identity_sync_runs")
    op.drop_table("users")
