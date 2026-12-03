"""Job queue, schedules, worker and their web pages (offline, SQLite)."""

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import sessionmaker

from identity.users import create_user
from jobs import schedule as rules
from jobs.params import ExtractionJobParams, IdentitySyncJobParams, sort_options
from jobs.queue import QueueError, can_run, cancel, claim_next, enqueue, recover_stale
from jobs.worker import Outcome, Worker, explain, run_extraction
from models import Base, ExtractionRun
from models.jobs import (
    JOB_CANCELLED, JOB_EXTRACTION, JOB_FAILED, JOB_IDENTITY_SYNC, JOB_QUEUED, JOB_RUNNING,
    JOB_SUCCEEDED, ExtractionSchedule, Job,
)

UTC = timezone.utc


@pytest.fixture
def factory(tmp_path: Path):
    engine = create_engine(f"sqlite:///{tmp_path / 'jobs.db'}")
    event.listen(engine, "connect", lambda connection, _: connection.execute("PRAGMA foreign_keys=ON"))
    Base.metadata.create_all(engine)
    yield sessionmaker(bind=engine, expire_on_commit=False)
    engine.dispose()


@pytest.fixture
def users(factory):
    with factory() as session:
        admin = create_user(session, "admin", "admin-password", is_admin=True)
        runner = create_user(session, "ana", "analyst-password")
        runner.can_run_jobs = True
        viewer = create_user(session, "bia", "viewer-password")
        session.commit()
    return {"admin": admin, "runner": runner, "viewer": viewer}


def _params(**overrides: Any) -> ExtractionJobParams:
    return ExtractionJobParams(**{"marketplace": "amazon", "search": "sementes", **overrides})


# ------------------------------------------------------------------ params
def test_extraction_params_are_validated_against_the_yaml() -> None:
    params = _params(search="  sementes   de tomate ", sort_strategy="best_sellers", title_contains="  ")
    params.check_choices()
    assert params.search == "sementes de tomate" and params.title_contains is None
    assert ("best_sellers", "Best sellers") in sort_options("amazon")
    with pytest.raises(ValueError, match="at most 200"):
        _params(limit=201)
    with pytest.raises(ValueError, match="Unknown marketplace"):
        _params(marketplace="nope").check_choices()
    with pytest.raises(ValueError, match="sort order"):
        _params(sort_strategy="cheapest").check_choices()
    with pytest.raises(ValueError):
        ExtractionJobParams(marketplace="amazon", search="x", unexpected=1)


def test_params_describe_themselves_in_plain_words() -> None:
    assert _params(mode="all", limit=20, sort_strategy="price_asc").describe() == (
        "“sementes”, everything, up to 20, lowest price"
    )
    assert IdentitySyncJobParams(entity="product").describe() == "ERP matching for products (all marketplaces)"


# --------------------------------------------------------------- schedules
def test_next_run_respects_time_zone_and_weekdays() -> None:
    tuesday_7am_sp = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)  # 07:00 in São Paulo (UTC-3)
    zone = "America/Sao_Paulo"
    assert rules.next_run("daily", "08:30", [], zone, tuesday_7am_sp) == datetime(2026, 12, 1, 11, 30, tzinfo=UTC)
    assert rules.next_run("daily", "06:00", [], zone, tuesday_7am_sp) == datetime(2026, 12, 2, 9, 0, tzinfo=UTC)
    assert rules.next_run("weekly", "09:00", [0, 4], zone, tuesday_7am_sp) == datetime(2026, 12, 4, 12, 0, tzinfo=UTC)
    # A time that does not exist on a DST change day still gives a valid moment.
    spring = rules.next_run("daily", "02:30", [], "America/New_York", datetime(2026, 3, 8, 5, 0, tzinfo=UTC))
    assert spring > datetime(2026, 3, 8, 5, 0, tzinfo=UTC)


def test_schedule_validation_messages() -> None:
    with pytest.raises(ValueError, match="HH:MM"):
        rules.validate("daily", "7am", [], "UTC")
    with pytest.raises(ValueError, match="weekday"):
        rules.validate("weekly", "07:00", [], "UTC")
    with pytest.raises(ValueError, match="time zone"):
        rules.validate("daily", "07:00", [], "Mars/Olympus")
    assert rules.validate("daily", "07:00", [1, 2], "UTC") == ("07:00", [])
    assert rules.describe("weekly", "07:00", [4, 0], "UTC") == "Every Monday, Friday at 07:00 (UTC)"


# ------------------------------------------------------------------- queue
def test_only_permitted_users_can_queue(factory, users) -> None:
    assert can_run(users["admin"]) and can_run(users["runner"]) and not can_run(users["viewer"])
    with factory() as session:
        with pytest.raises(QueueError, match="permission"):
            enqueue(session, _params(), users["viewer"])
        job = enqueue(session, _params(), users["runner"])
        assert (job.status, job.kind, job.marketplace) == (JOB_QUEUED, JOB_EXTRACTION, "amazon")


def test_daily_and_queue_limits(factory, users, monkeypatch) -> None:
    monkeypatch.setenv("JOBS_DAILY_LIMIT_PER_USER", "2")
    monkeypatch.setenv("JOBS_MAX_QUEUED", "3")
    with factory() as session:
        enqueue(session, _params(), users["runner"])
        enqueue(session, _params(), users["runner"])
        with pytest.raises(QueueError, match="last 24 hours"):
            enqueue(session, _params(), users["runner"])
        enqueue(session, _params(), users["admin"])
        with pytest.raises(QueueError, match="queue already has 3"):
            enqueue(session, _params(), users["admin"])


def test_cancel_rules(factory, users) -> None:
    with factory() as session:
        own = enqueue(session, _params(), users["runner"])
        other = enqueue(session, _params(), users["admin"])
        with pytest.raises(QueueError, match="Only the person"):
            cancel(session, other.job_id, users["runner"])
        assert cancel(session, own.job_id, users["runner"]).status == JOB_CANCELLED
        assert cancel(session, other.job_id, users["admin"]).status == JOB_CANCELLED
        running = enqueue(session, _params(), users["runner"])
        claim_next(session, "w1")
        with pytest.raises(QueueError, match="already started"):
            cancel(session, running.job_id, users["runner"])


def test_claim_is_fifo_exclusive_and_one_per_marketplace(factory, users) -> None:
    with factory() as session:
        first = enqueue(session, _params(), users["runner"])
        second = enqueue(session, _params(), users["runner"])
        sync = enqueue(session, IdentitySyncJobParams(), users["runner"])
        assert claim_next(session, "w1").job_id == first.job_id
        # amazon is busy, so the next claim skips the second amazon job.
        assert claim_next(session, "w2").job_id == sync.job_id
        assert claim_next(session, "w3") is None
        session.get(Job, first.job_id).status = JOB_SUCCEEDED
        session.commit()
        assert claim_next(session, "w3").job_id == second.job_id


def test_stale_running_jobs_are_failed(factory, users) -> None:
    with factory() as session:
        job = enqueue(session, _params(), users["runner"])
        claim_next(session, "w1")
        assert recover_stale(session) == 0
        assert recover_stale(session, now=datetime.now(UTC) + timedelta(hours=7)) == 1
        session.refresh(job)
        assert job.status == JOB_FAILED and "worker stopped" in job.summary


# ------------------------------------------------------------------ worker
def _worker(factory, runners):
    return Worker(factory, "sqlite://", runners=runners, name="test-worker")


def test_worker_records_success_and_plain_failures(factory, users) -> None:
    with factory() as session:
        ok = enqueue(session, _params(), users["runner"])
        bad = enqueue(session, IdentitySyncJobParams(), users["runner"])

    class TimeoutError(Exception):
        pass
    TimeoutError.__module__ = "playwright._impl._errors"

    def extraction(job, params, url):
        assert params.search == "sementes"
        return Outcome("12 products found, 12 saved.", extraction_run_id="run-1")

    def sync(job, params, url):
        raise TimeoutError("Timeout 30000ms exceeded")

    worker = _worker(factory, {JOB_EXTRACTION: extraction, JOB_IDENTITY_SYNC: sync})
    assert worker.tick() and worker.tick() and not worker.tick()
    with factory() as session:
        done, failed = session.get(Job, ok.job_id), session.get(Job, bad.job_id)
    assert (done.status, done.summary, done.extraction_run_id, done.worker) == (
        JOB_SUCCEEDED, "12 products found, 12 saved.", "run-1", "test-worker")
    assert failed.status == JOB_FAILED
    assert "took too long to respond" in failed.summary
    assert failed.error_message == "TimeoutError: Timeout 30000ms exceeded"


def test_interrupting_the_worker_records_the_job_then_stops(factory, users) -> None:
    with factory() as session:
        job = enqueue(session, _params(), users["runner"])

    def interrupted(job, params, url):
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        _worker(factory, {JOB_EXTRACTION: interrupted}).tick()
    with factory() as session:
        row = session.get(Job, job.job_id)
    assert row.status == JOB_FAILED and "stopped during this job" in row.summary


def test_due_schedules_are_queued_once_and_advanced(factory, users) -> None:
    now = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)
    with factory() as session:
        item = ExtractionSchedule(
            name="Morning seeds", kind=JOB_EXTRACTION, params=_params().model_dump(), frequency="daily",
            time_of_day="06:00", weekdays=[], timezone="America/Sao_Paulo",
            next_run_at=now - timedelta(minutes=5), created_by=users["viewer"].user_id,
        )
        session.add(item)
        session.commit()
    worker = _worker(factory, {})
    assert worker.queue_due_schedules(now) == 1
    assert worker.queue_due_schedules(now) == 0
    with factory() as session:
        item = session.get(ExtractionSchedule, item.schedule_id)
        job = session.scalar(select(Job))
    # Schedules run even if their creator cannot start manual runs, and do not
    # count towards anyone's daily limit.
    assert job.schedule_id == item.schedule_id and item.last_job_id == job.job_id
    assert rules.as_utc(item.next_run_at) == datetime(2026, 12, 2, 9, 0, tzinfo=UTC)


def test_a_full_queue_skips_the_slot_but_still_advances(factory, users, monkeypatch) -> None:
    monkeypatch.setenv("JOBS_MAX_QUEUED", "1")
    now = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)
    with factory() as session:
        enqueue(session, _params(), users["runner"])
        session.add(ExtractionSchedule(
            name="Skipped", kind=JOB_EXTRACTION, params=_params().model_dump(), frequency="daily",
            time_of_day="06:00", weekdays=[], timezone="UTC", next_run_at=now - timedelta(hours=1),
        ))
        session.commit()
    worker = _worker(factory, {})
    assert worker.queue_due_schedules(now) == 0
    with factory() as session:
        item = session.scalar(select(ExtractionSchedule))
        assert rules.as_utc(item.next_run_at) > now
        assert session.scalar(select(Job).where(Job.schedule_id.is_not(None))) is None


def test_run_extraction_links_the_recorded_run(factory, users, monkeypatch, tmp_path) -> None:
    import main

    url = f"sqlite:///{tmp_path / 'jobs.db'}"
    calls: dict[str, Any] = {}

    async def fake_run_cli(*args, source, requested_by, **kwargs):
        calls.update(args=args, source=source, requested_by=requested_by)
        with factory() as session:
            session.add(ExtractionRun(marketplace="amazon", status="succeeded", source=source,
                                      rows_extracted=12, rows_loaded=11, rows_failed=1))
            session.commit()

    monkeypatch.setattr(main, "_run_cli", fake_run_cli)
    with factory() as session:
        job = enqueue(session, _params(title_contains=None), users["runner"])
        _ = job.requester
    outcome = run_extraction(job, _params(), url)
    storefront = run_extraction(job, _params(mode="all"), url)
    assert storefront.summary.startswith("12 products found in the search; 11 saved including vendor storefront")
    assert calls["source"] == f"job:{job.job_id}" and calls["requested_by"] == "ana"
    assert calls["args"][7] is True        # always headless
    assert calls["args"][9] == ""          # no title filter, ignoring the env default
    assert outcome.summary == "12 products found, 11 saved, 1 could not be saved."
    assert outcome.extraction_run_id is not None


def test_explain_other_errors() -> None:
    from models.config_reader import ConfigFileError

    assert "configuration" in explain(ConfigFileError("missing"))
    assert "unexpectedly" in explain(RuntimeError("boom"))


def test_similar_products_only_with_everything() -> None:
    assert _params(mode="all", similar_products=True).describe().endswith("with also-viewed products")
    with pytest.raises(ValueError, match="Everything"):
        _params(mode="product", similar_products=True)
