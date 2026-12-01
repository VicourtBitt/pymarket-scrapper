"""Queued jobs and scheduled searches, run by ``python main.py worker``.

The web app only writes rows here; the worker process does the work, so a long
browser session never runs inside a web request.
"""

from datetime import datetime
from typing import Any, Dict, List, Optional

from sqlalchemy import JSON, Boolean, DateTime, ForeignKey, Index, String
from sqlalchemy.orm import Mapped, mapped_column, relationship

from models.database import Base, new_id, utc_now
from models.identity import User

# Job kinds
JOB_EXTRACTION = "extraction"
JOB_IDENTITY_SYNC = "identity_sync"
JOB_KINDS = (JOB_EXTRACTION, JOB_IDENTITY_SYNC)

# Job statuses
JOB_QUEUED = "queued"
JOB_RUNNING = "running"
JOB_SUCCEEDED = "succeeded"
JOB_FAILED = "failed"
JOB_CANCELLED = "cancelled"
JOB_ACTIVE = (JOB_QUEUED, JOB_RUNNING)

# Schedule frequencies
FREQUENCY_DAILY = "daily"
FREQUENCY_WEEKLY = "weekly"


class ExtractionSchedule(Base):
    """A saved search that the worker queues on a daily or weekly schedule."""

    __tablename__ = "extraction_schedules"
    __table_args__ = (Index("ix_extraction_schedules_due", "enabled", "next_run_at"),)

    schedule_id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    kind: Mapped[str] = mapped_column(String(40), nullable=False, default=JOB_EXTRACTION)
    params: Mapped[Dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)
    frequency: Mapped[str] = mapped_column(String(20), nullable=False)
    time_of_day: Mapped[str] = mapped_column(String(5), nullable=False)  # "HH:MM"
    weekdays: Mapped[List[int]] = mapped_column(JSON, default=list, nullable=False)  # 0 = Monday
    timezone: Mapped[str] = mapped_column(String(64), nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    next_run_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    last_job_id: Mapped[Optional[str]] = mapped_column(String(36))
    created_by: Mapped[Optional[str]] = mapped_column(ForeignKey("users.user_id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, nullable=False)

    creator: Mapped[Optional[User]] = relationship()


class Job(Base):
    """One extraction or identity sync requested from the interface or a schedule."""

    __tablename__ = "jobs"
    __table_args__ = (
        Index("ix_jobs_status_created", "status", "created_at"),
        Index("ix_jobs_requested_by_created", "requested_by", "created_at"),
    )

    job_id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    kind: Mapped[str] = mapped_column(String(40), nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default=JOB_QUEUED)
    params: Mapped[Dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)
    marketplace: Mapped[Optional[str]] = mapped_column(String(100))
    requested_by: Mapped[Optional[str]] = mapped_column(ForeignKey("users.user_id"))
    schedule_id: Mapped[Optional[str]] = mapped_column(
        ForeignKey("extraction_schedules.schedule_id", ondelete="SET NULL")
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, nullable=False)
    started_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    worker: Mapped[Optional[str]] = mapped_column(String(200))
    extraction_run_id: Mapped[Optional[str]] = mapped_column(String(36))
    sync_run_id: Mapped[Optional[str]] = mapped_column(String(36))
    summary: Mapped[Optional[str]] = mapped_column(String(500))        # plain-language outcome
    error_message: Mapped[Optional[str]] = mapped_column(String(4000))  # technical detail

    requester: Mapped[Optional[User]] = relationship()
    schedule: Mapped[Optional[ExtractionSchedule]] = relationship()
