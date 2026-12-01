"""Queueing rules: permission, limits, cancellation and a portable claim."""

import os
from datetime import datetime, timedelta, timezone
from typing import Optional, Union

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from jobs.params import ExtractionJobParams, IdentitySyncJobParams
from models.database import utc_now
from models.identity import User
from models.jobs import (
    JOB_ACTIVE,
    JOB_CANCELLED,
    JOB_EXTRACTION,
    JOB_FAILED,
    JOB_IDENTITY_SYNC,
    JOB_QUEUED,
    JOB_RUNNING,
    ExtractionSchedule,
    Job,
)

Params = Union[ExtractionJobParams, IdentitySyncJobParams]


class QueueError(ValueError):
    """A request the queue refuses (shown to the user)."""


def max_queued() -> int:
    """Most jobs that may wait at once (``JOBS_MAX_QUEUED``, default 20)."""
    return int(os.getenv("JOBS_MAX_QUEUED", "20"))


def daily_limit() -> int:
    """Interface runs per user per 24 hours (``JOBS_DAILY_LIMIT_PER_USER``, default 20)."""
    return int(os.getenv("JOBS_DAILY_LIMIT_PER_USER", "20"))


def stale_after() -> timedelta:
    """How long a running job may go without finishing before it is failed (``JOBS_STALE_HOURS``, default 6)."""
    return timedelta(hours=float(os.getenv("JOBS_STALE_HOURS", "6")))


def can_run(user: Optional[User]) -> bool:
    """Whether a user may start runs (active admins, or users granted the permission)."""
    return bool(user and user.is_active and (user.is_admin or user.can_run_jobs))


def enqueue(
    session: Session,
    params: Params,
    user: Optional[User],
    schedule: Optional[ExtractionSchedule] = None,
) -> Job:
    """Queue a job after checking permission and limits.

    Interface requests need ``can_run(user)`` and count towards the user's
    daily limit; scheduled jobs only respect the queue size.
    """
    if schedule is None and not can_run(user):
        raise QueueError("You do not have permission to start runs. Ask an administrator.")
    params.check_choices()
    queued = session.scalar(select(func.count()).select_from(Job).where(Job.status == JOB_QUEUED))
    if queued >= max_queued():
        raise QueueError(f"The queue already has {queued} waiting jobs. Try again after some finish.")
    if schedule is None:
        since = utc_now() - timedelta(days=1)
        today = session.scalar(
            select(func.count()).select_from(Job)
            .where(Job.requested_by == user.user_id, Job.created_at >= since, Job.schedule_id.is_(None))
        )
        if today >= daily_limit():
            raise QueueError(f"You have started {today} runs in the last 24 hours (limit {daily_limit()}).")
    kind = JOB_EXTRACTION if isinstance(params, ExtractionJobParams) else JOB_IDENTITY_SYNC
    job = Job(
        kind=kind, status=JOB_QUEUED, params=params.model_dump(), marketplace=params.marketplace,
        requested_by=(user.user_id if user else (schedule.created_by if schedule else None)),
        schedule_id=schedule.schedule_id if schedule else None,
    )
    session.add(job)
    session.commit()
    return job


def cancel(session: Session, job_id: str, user: User) -> Job:
    """Cancel a job that has not started (own jobs, or any job for admins)."""
    job = session.get(Job, job_id)
    if job is None:
        raise QueueError("This job no longer exists.")
    if not (user.is_admin or job.requested_by == user.user_id):
        raise QueueError("Only the person who started a job, or an administrator, can cancel it.")
    result = session.execute(
        update(Job).where(Job.job_id == job_id, Job.status == JOB_QUEUED)
        .values(status=JOB_CANCELLED, finished_at=utc_now(), summary="Cancelled before it started.")
        .execution_options(synchronize_session=False)
    )
    session.commit()
    if result.rowcount == 0:
        session.refresh(job)
        raise QueueError("Only waiting jobs can be cancelled; this one has already started or finished.")
    session.refresh(job)
    return job


def claim_next(session: Session, worker: str) -> Optional[Job]:
    """Atomically move the oldest runnable job to ``running``.

    A job is skipped while another job of the same marketplace runs. The claim
    is a conditional UPDATE, so two workers can never take the same job, on
    any database engine.
    """
    busy = set(session.scalars(
        select(Job.marketplace).where(Job.status == JOB_RUNNING, Job.marketplace.is_not(None))
    ))
    candidates = session.scalars(
        select(Job).where(Job.status == JOB_QUEUED).order_by(Job.created_at, Job.job_id).limit(50)
    ).all()
    for job in candidates:
        if job.marketplace and job.marketplace in busy:
            continue
        claimed = session.execute(
            update(Job).where(Job.job_id == job.job_id, Job.status == JOB_QUEUED)
            .values(status=JOB_RUNNING, started_at=utc_now(), worker=worker)
            .execution_options(synchronize_session=False)
        ).rowcount
        session.commit()
        if claimed:
            session.refresh(job)
            return job
    return None


def recover_stale(session: Session, now: Optional[datetime] = None) -> int:
    """Fail jobs left ``running`` by a worker that stopped."""
    cutoff = (now or datetime.now(timezone.utc)) - stale_after()
    result = session.execute(
        update(Job).where(Job.status == JOB_RUNNING, Job.started_at < cutoff).values(
            status=JOB_FAILED, finished_at=utc_now(),
            summary="The worker stopped while this job was running. Start it again.",
        ).execution_options(synchronize_session=False)  # callers reload what they need
    )
    session.commit()
    return result.rowcount


def active_jobs_exist(session: Session) -> bool:
    """Whether any job is queued or running (the Runs page then refreshes itself)."""
    return session.scalar(select(func.count()).select_from(Job).where(Job.status.in_(JOB_ACTIVE))) > 0
