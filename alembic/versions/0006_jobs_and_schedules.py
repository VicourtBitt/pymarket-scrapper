"""Interface-started jobs, scheduled searches and the run permission.

Revision ID: 0006_jobs_and_schedules
Revises: 0005_identity_resolution
"""

from typing import Optional

from alembic import op
import sqlalchemy as sa

revision: str = "0006_jobs_and_schedules"
down_revision: Optional[str] = "0005_identity_resolution"
branch_labels: Optional[str] = None
depends_on: Optional[str] = None


def upgrade() -> None:
    op.add_column(
        "users",
        sa.Column("can_run_jobs", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.alter_column("users", "can_run_jobs", server_default=None)
    op.create_table(
        "extraction_schedules",
        sa.Column("schedule_id", sa.String(36), primary_key=True),
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column("kind", sa.String(40), nullable=False),
        sa.Column("params", sa.JSON(), nullable=False),
        sa.Column("frequency", sa.String(20), nullable=False),
        sa.Column("time_of_day", sa.String(5), nullable=False),
        sa.Column("weekdays", sa.JSON(), nullable=False),
        sa.Column("timezone", sa.String(64), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("next_run_at", sa.DateTime(timezone=True)),
        sa.Column("last_job_id", sa.String(36)),
        sa.Column("created_by", sa.String(36), sa.ForeignKey("users.user_id")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_extraction_schedules_due", "extraction_schedules", ["enabled", "next_run_at"])
    op.create_table(
        "jobs",
        sa.Column("job_id", sa.String(36), primary_key=True),
        sa.Column("kind", sa.String(40), nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("params", sa.JSON(), nullable=False),
        sa.Column("marketplace", sa.String(100)),
        sa.Column("requested_by", sa.String(36), sa.ForeignKey("users.user_id")),
        sa.Column(
            "schedule_id", sa.String(36),
            sa.ForeignKey("extraction_schedules.schedule_id", ondelete="SET NULL"),
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True)),
        sa.Column("finished_at", sa.DateTime(timezone=True)),
        sa.Column("worker", sa.String(200)),
        sa.Column("extraction_run_id", sa.String(36)),
        sa.Column("sync_run_id", sa.String(36)),
        sa.Column("summary", sa.String(500)),
        sa.Column("error_message", sa.String(4000)),
    )
    op.create_index("ix_jobs_status_created", "jobs", ["status", "created_at"])
    op.create_index("ix_jobs_requested_by_created", "jobs", ["requested_by", "created_at"])


def downgrade() -> None:
    op.drop_table("jobs")
    op.drop_table("extraction_schedules")
    op.drop_column("users", "can_run_jobs")
