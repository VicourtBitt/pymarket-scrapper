"""``python main.py worker``: runs queued jobs and queues due schedules."""

import asyncio
import logging
import socket
import os
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable, Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from jobs.params import ExtractionJobParams, IdentitySyncJobParams, parse_params
from jobs.queue import QueueError, claim_next, enqueue, recover_stale
from jobs.schedule import next_run
from models.database import ExtractionRun, utc_now
from models.identity import User
from models.jobs import (
    JOB_EXTRACTION,
    JOB_FAILED,
    JOB_IDENTITY_SYNC,
    JOB_SUCCEEDED,
    ExtractionSchedule,
    Job,
)

logger = logging.getLogger("pymarket_scrapper.worker")


@dataclass
class Outcome:
    """Plain-language summary of a finished job and the records it produced."""
    summary: str
    extraction_run_id: Optional[str] = None
    sync_run_id: Optional[str] = None


Runner = Callable[[Job, object, str], Outcome]


# ---------------------------------------------------------------- runners
def run_extraction(job: Job, params: ExtractionJobParams, database_url: str) -> Outcome:
    """Run the same workflow as ``main.py extract`` (always headless)."""
    import main
    from pipeline import ExtractionMode

    source = f"job:{job.job_id}"
    asyncio.run(main._run_cli(
        ExtractionMode(params.mode), params.search, params.limit, params.marketplace,
        params.sort_strategy, False, params.storefront_products, True, database_url,
        params.title_contains or "",  # "" disables the env-var default filter
        source=source, requested_by=job.requester.username if job.requester else None,
        collect_related=params.similar_products,
    ))
    from identity.sync import session_factory_for

    with session_factory_for(database_url)() as session:
        run = session.scalar(select(ExtractionRun).where(ExtractionRun.source == source)
                             .order_by(ExtractionRun.started_at.desc()))
    if run is None:
        return Outcome("Finished, but no run was recorded.")
    if run.rows_extracted == 0:
        return Outcome("No products were found for this search.", extraction_run_id=run.run_id)
    summary = f"{run.rows_extracted} products found, {run.rows_loaded} saved"
    if params.mode == "all" or params.storefront_products:
        summary = (f"{run.rows_extracted} products found in the search; {run.rows_loaded} saved "
                   "including vendor storefront products")
    if run.rows_failed:
        summary += f", {run.rows_failed} could not be saved"
    return Outcome(summary + ".", extraction_run_id=run.run_id)


def run_identity_sync(job: Job, params: IdentitySyncJobParams, database_url: str) -> Outcome:
    """Run ``sync-identities`` for one entity and summarize the outcome counts."""
    import main
    from pathlib import Path

    result = main._identity_sync(
        params.entity, params.marketplace, None, False, False, database_url,
        Path(os.getenv("IDENTITY_CONFIG_DIR", "configs/identity")),
    )
    labels = {"linked": "linked automatically", "pending_review": "waiting for review",
              "no_match": "without a match", "unchanged": "unchanged",
              "kept_human_decision": "already decided by a person"}
    parts = [f"{count} {labels.get(name, name)}" for name, count in sorted(result.counts.items())]
    return Outcome((", ".join(parts) or "Nothing to match") + ".", sync_run_id=result.sync_run_id)


DEFAULT_RUNNERS: dict[str, Runner] = {
    JOB_EXTRACTION: run_extraction,  # type: ignore[dict-item]
    JOB_IDENTITY_SYNC: run_identity_sync,  # type: ignore[dict-item]
}


def explain(exc: BaseException) -> str:
    """A sentence a non-technical user can act on."""
    name, module, text = type(exc).__name__, type(exc).__module__, str(exc)
    if name == "BlockedError":
        return ("The marketplace is blocking automated access right now (it showed a robot check "
                "and kept showing it after retries). Try again later; an administrator can "
                "configure proxies to reduce this.")
    if module.startswith("playwright") and name == "TimeoutError":
        return ("The marketplace took too long to respond. Try again later; if it keeps "
                "happening, the site may be blocking automated access.")
    if module.startswith("playwright") and "net::" in text:
        return "The marketplace could not be reached (network error)."
    if module.startswith("playwright"):
        return "The browser could not finish the run. An administrator can check the details."
    if name.startswith("Config") or "configuration" in text.lower():
        return "The marketplace or matching configuration is missing or invalid. Ask an administrator."
    if module.startswith("sqlalchemy"):
        return "The database could not be reached or refused the data. Ask an administrator."
    if "EXTERNAL_DATABASE_URL" in text or "external database" in text.lower():
        return "The ERP connection is not configured. Ask an administrator."
    if isinstance(exc, (KeyboardInterrupt, SystemExit)):
        return "The worker was stopped during this job. Start it again."
    return "The run failed unexpectedly. An administrator can see the technical details."


# ----------------------------------------------------------------- worker
class Worker:
    """Processes the job queue; run several only if they share the same database."""
    def __init__(self, session_factory: Callable[[], Session], database_url: str,
                 runners: Optional[dict[str, Runner]] = None, name: Optional[str] = None) -> None:
        self.session_factory = session_factory
        self.database_url = database_url
        self.runners = runners or DEFAULT_RUNNERS
        self.name = name or f"{socket.gethostname()}:{os.getpid()}"

    def queue_due_schedules(self, now: Optional[datetime] = None) -> int:
        """Queue every enabled schedule that is due and advance it to its next slot."""
        now = now or datetime.now(timezone.utc)
        queued = 0
        with self.session_factory() as session:
            due = session.scalars(select(ExtractionSchedule).where(
                ExtractionSchedule.enabled.is_(True), ExtractionSchedule.next_run_at <= now,
            )).all()
            for schedule in due:
                schedule.next_run_at = next_run(schedule.frequency, schedule.time_of_day,
                                                schedule.weekdays, schedule.timezone, after=now)
                session.commit()  # advance first, so a failure never re-queues in a loop
                try:
                    creator = session.get(User, schedule.created_by) if schedule.created_by else None
                    job = enqueue(session, parse_params(schedule.kind, schedule.params), creator, schedule)
                except (QueueError, ValueError) as exc:
                    session.rollback()
                    logger.warning("schedule %s skipped: %s", schedule.name, exc)
                    continue
                schedule.last_job_id = job.job_id
                session.commit()
                queued += 1
        return queued

    def tick(self) -> bool:
        """Queue due schedules and run at most one job. Returns True if a job ran."""
        with self.session_factory() as session:
            recovered = recover_stale(session)
            if recovered:
                logger.warning("marked %d stale running job(s) as failed", recovered)
        self.queue_due_schedules()
        with self.session_factory() as session:
            job = claim_next(session, self.name)
            if job is None:
                return False
            _ = job.requester  # load before the session closes
        self.execute(job)
        return True

    def execute(self, job: Job) -> None:
        """Run one claimed job and record its outcome (errors become plain-language summaries)."""
        logger.info("job %s (%s) started", job.job_id, job.kind)
        status, outcome, error = JOB_FAILED, Outcome(""), None
        try:
            params = parse_params(job.kind, job.params)
            outcome = self.runners[job.kind](job, params, self.database_url)
            status = JOB_SUCCEEDED
        except BaseException as exc:  # recorded, then re-raised if it stops the worker
            outcome = Outcome(explain(exc))
            error = f"{type(exc).__name__}: {exc}"[:4000]
            logger.exception("job %s failed", job.job_id)
            if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                self._finish(job, status, outcome, error)
                raise
        self._finish(job, status, outcome, error)
        logger.info("job %s %s: %s", job.job_id, status, outcome.summary)

    def _finish(self, job: Job, status: str, outcome: Outcome, error: Optional[str]) -> None:
        with self.session_factory() as session:
            row = session.get(Job, job.job_id)
            row.status = status
            row.finished_at = utc_now()
            row.summary = outcome.summary[:500]
            row.error_message = error
            row.extraction_run_id = outcome.extraction_run_id
            row.sync_run_id = outcome.sync_run_id
            session.commit()

    def run_forever(self, poll_seconds: float = 10.0) -> None:
        """Process jobs until interrupted, sleeping ``poll_seconds`` when idle."""
        logger.info("worker %s polling every %ss", self.name, poll_seconds)
        while True:
            if not self.tick():
                time.sleep(poll_seconds)
