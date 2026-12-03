"""Runs and Schedules pages: starting, cancelling and scheduling jobs."""

from pathlib import Path

import pytest
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import sessionmaker

pytest.importorskip("flask")

from identity.users import create_user
from models import Base, User
from models.jobs import JOB_CANCELLED, JOB_IDENTITY_SYNC, JOB_QUEUED, ExtractionSchedule, Job
from review_app import create_app


@pytest.fixture
def app_and_db(tmp_path: Path):
    url = f"sqlite:///{tmp_path / 'ui.db'}"
    engine = create_engine(url)
    event.listen(engine, "connect", lambda connection, _: connection.execute("PRAGMA foreign_keys=ON"))
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    with factory() as session:
        create_user(session, "admin", "admin-password", is_admin=True)
        runner = create_user(session, "ana", "analyst-password")
        runner.can_run_jobs = True
        create_user(session, "bia", "viewer-password")
        session.commit()
    app = create_app({"DATABASE_URL": url, "ENGINE": engine, "SECRET_KEY": "test", "WTF_CSRF_ENABLED": False,
                      "SESSION_COOKIE_SECURE": False, "TESTING": True})
    yield app, factory
    engine.dispose()


def _client(app, username, password):
    client = app.test_client()
    client.post("/login", data={"username": username, "password": password})
    return client


EXTRACTION = {"kind": "extraction", "marketplace": "amazon", "search": "sementes de tomate",
              "limit": "30", "mode": "all", "sort_strategy": "best_sellers"}


def test_runs_page_offers_forms_only_to_permitted_users(app_and_db) -> None:
    app, _ = app_and_db
    runner = _client(app, "ana", "analyst-password").get("/data/runs").get_data(as_text=True)
    assert "Start an extraction" in runner and "Update ERP matches" in runner
    assert 'value="best_sellers"' in runner and "Everything" in runner
    viewer = _client(app, "bia", "viewer-password")
    assert "ask an administrator" in viewer.get("/data/runs").get_data(as_text=True)
    assert viewer.post("/jobs", data=EXTRACTION).status_code == 403


def test_starting_an_extraction_queues_a_validated_job(app_and_db) -> None:
    app, factory = app_and_db
    client = _client(app, "ana", "analyst-password")
    page = client.post("/jobs", data=EXTRACTION, follow_redirects=True).get_data(as_text=True)
    assert "Queued: “sementes de tomate”, everything, up to 30, best sellers" in page
    assert "data-active-jobs" in page and "runs.js" in page
    with factory() as session:
        job = session.scalar(select(Job))
    assert job.status == JOB_QUEUED
    assert job.params == {"marketplace": "amazon", "search": "sementes de tomate", "mode": "all", "limit": 30,
                          "sort_strategy": "best_sellers", "title_contains": None, "storefront_products": False,
                          "similar_products": False}


def test_invalid_requests_explain_the_problem(app_and_db) -> None:
    app, factory = app_and_db
    client = _client(app, "ana", "analyst-password")
    too_many = client.post("/jobs", data={**EXTRACTION, "limit": "5000"}, follow_redirects=True)
    assert "Not started. Limit: at most 200 results per run" in too_many.get_data(as_text=True)
    bad_market = client.post("/jobs", data={**EXTRACTION, "marketplace": "nope"}, follow_redirects=True)
    assert "Unknown marketplace" in bad_market.get_data(as_text=True)
    with factory() as session:
        assert session.scalar(select(Job)) is None


def test_erp_matching_job_and_cancel(app_and_db) -> None:
    app, factory = app_and_db
    client = _client(app, "ana", "analyst-password")
    client.post("/jobs", data={"kind": "identity_sync", "sync_entity": "product", "sync_marketplace": "amazon"})
    with factory() as session:
        job = session.scalar(select(Job))
    assert (job.kind, job.params) == (JOB_IDENTITY_SYNC, {"entity": "product", "marketplace": "amazon"})
    other = _client(app, "admin", "admin-password")
    page = client.post(f"/jobs/{job.job_id}/cancel", follow_redirects=True).get_data(as_text=True)
    assert "Job cancelled." in page
    assert "Only waiting jobs" in other.post(f"/jobs/{job.job_id}/cancel", follow_redirects=True).get_data(as_text=True)
    with factory() as session:
        assert session.get(Job, job.job_id).status == JOB_CANCELLED


SCHEDULE = {**EXTRACTION, "name": "Tomato seeds every weekday", "frequency": "weekly",
            "time_of_day": "07:15", "weekdays": ["0", "1", "2", "3", "4"], "timezone": "America/Sao_Paulo"}


def test_schedule_lifecycle(app_and_db) -> None:
    app, factory = app_and_db
    client = _client(app, "ana", "analyst-password")
    created = client.post("/schedules", data=SCHEDULE, follow_redirects=True).get_data(as_text=True)
    assert "Schedule “Tomato seeds every weekday” saved. Next run:" in created
    assert "Every Monday, Tuesday, Wednesday, Thursday, Friday at 07:15 (America/Sao_Paulo)" in created
    with factory() as session:
        item = session.scalar(select(ExtractionSchedule))
    assert item.next_run_at is not None and item.params["search"] == "sementes de tomate"

    edit_page = client.get(f"/schedules/{item.schedule_id}").get_data(as_text=True)
    assert 'value="Tomato seeds every weekday"' in edit_page and 'value="07:15"' in edit_page
    client.post(f"/schedules/{item.schedule_id}", data={**SCHEDULE, "operation": "save", "frequency": "daily",
                                                         "time_of_day": "06:00"})
    client.post(f"/schedules/{item.schedule_id}", data={"operation": "toggle"})
    with factory() as session:
        item = session.get(ExtractionSchedule, item.schedule_id)
    assert (item.frequency, item.time_of_day, item.weekdays, item.enabled) == ("daily", "06:00", [], False)

    queued = client.post(f"/schedules/{item.schedule_id}", data={"operation": "run_now"}, follow_redirects=True)
    assert "Queued a run of" in queued.get_data(as_text=True)
    client.post(f"/schedules/{item.schedule_id}", data={"operation": "delete"})
    with factory() as session:
        assert session.scalar(select(ExtractionSchedule)) is None
        assert session.scalar(select(Job)).schedule_id is None  # history kept, link cleared


def test_erp_matching_schedule_uses_its_own_fields(app_and_db) -> None:
    app, factory = app_and_db
    client = _client(app, "ana", "analyst-password")
    client.post("/schedules", data={"name": "Nightly matching", "kind": "identity_sync", "sync_entity": "vendor",
                                    "sync_marketplace": "", "marketplace": "amazon", "search": "",
                                    "frequency": "daily", "time_of_day": "23:00", "timezone": "UTC"})
    with factory() as session:
        item = session.scalar(select(ExtractionSchedule))
    assert (item.kind, item.params) == (JOB_IDENTITY_SYNC, {"entity": "vendor", "marketplace": None})


def test_schedule_validation_and_ownership(app_and_db) -> None:
    app, factory = app_and_db
    client = _client(app, "ana", "analyst-password")
    response = client.post("/schedules", data={**SCHEDULE, "weekdays": []})
    assert response.status_code == 400 and "Pick at least one weekday" in response.get_data(as_text=True)
    admin = _client(app, "admin", "admin-password")
    admin.post("/schedules", data=SCHEDULE)
    with factory() as session:
        item = session.scalar(select(ExtractionSchedule))
    assert client.post(f"/schedules/{item.schedule_id}", data={"operation": "delete"}).status_code == 403
    viewer = _client(app, "bia", "viewer-password")
    page = viewer.get("/schedules").get_data(as_text=True)
    assert "Tomato seeds every weekday" in page and "New schedule" not in page


def test_admin_grants_the_run_permission(app_and_db) -> None:
    app, factory = app_and_db
    admin = _client(app, "admin", "admin-password")
    with factory() as session:
        bia = session.scalar(select(User).where(User.username == "bia"))
    page = admin.post("/users", data={"operation": "toggle_run_jobs", "user_id": bia.user_id},
                      follow_redirects=True).get_data(as_text=True)
    assert "bia can now start runs." in page
    assert "Start an extraction" in _client(app, "bia", "viewer-password").get("/data/runs").get_data(as_text=True)
