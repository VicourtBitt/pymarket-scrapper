"""Flask review interface, driven through the test client (offline, SQLite)."""

import re
from pathlib import Path

import pytest
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import sessionmaker

pytest.importorskip("flask")

from identity.users import create_user
from models import Base, IdentityResolution, VendorRecord
from models.identity import LINKED, NO_MATCH, PENDING_REVIEW
from review_app import create_app
from test_identity import _add_vendor, _sync, erp  # noqa: F401  (erp is a fixture)


@pytest.fixture
def setup(tmp_path: Path, erp):  # noqa: F811
    url = f"sqlite:///{tmp_path / 'local.db'}"
    engine = create_engine(url)
    event.listen(engine, "connect", lambda connection, _: connection.execute("PRAGMA foreign_keys=ON"))
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    _add_vendor(factory, "S1", "Loja Sementes", cnpj="12345678000190")  # auto-linked
    _add_vendor(factory, "S2", "Agro Verde Comercio")                     # pending
    _add_vendor(factory, "S4", "Agro Verde Comercio de Sementes Ltda")    # pending
    _sync(factory, erp)
    with factory() as session:
        create_user(session, "admin", "admin-password", is_admin=True)
        create_user(session, "ana", "analyst-password")

    def make(csrf: bool = False):
        return create_app({
            "DATABASE_URL": url, "ENGINE": engine, "SECRET_KEY": "test-secret",
            "WTF_CSRF_ENABLED": csrf, "SESSION_COOKIE_SECURE": False, "TESTING": True,
        })

    yield make, factory
    engine.dispose()


def _login(client, username="ana", password="analyst-password"):
    return client.post("/login", data={"username": username, "password": password})


def _pending(factory, local_id):
    with factory() as session:
        resolution = session.scalar(select(IdentityResolution).where(IdentityResolution.local_id == local_id))
        _ = list(resolution.candidates)
        return resolution


def test_pages_require_sign_in_and_reject_bad_passwords(setup) -> None:
    make, _ = setup
    client = make().test_client()

    assert client.get("/").status_code == 302
    assert "/login" in client.get("/").headers["Location"]
    response = _login(client, password="wrong-password")
    assert response.status_code == 401
    assert b"Invalid username or password" in response.data
    assert _login(client).status_code == 302
    assert client.get("/").status_code == 200


def test_login_does_not_redirect_off_site(setup) -> None:
    make, _ = setup
    client = make().test_client()
    response = client.post("/login?next=https://evil.example/", data={"username": "ana", "password": "analyst-password"})
    assert response.headers["Location"] == "/"
    client.post("/logout")
    response = client.post("/login?next=//evil.example", data={"username": "ana", "password": "analyst-password"})
    assert response.headers["Location"] == "/"


def test_csrf_token_is_required_for_posts(setup) -> None:
    make, _ = setup
    client = make(csrf=True).test_client()
    assert client.post("/login", data={"username": "ana", "password": "analyst-password"}).status_code == 400
    token = re.search(rb'name="csrf_token" value="([^"]+)"', client.get("/login").data).group(1).decode()
    response = client.post("/login", data={"username": "ana", "password": "analyst-password", "csrf_token": token})
    assert response.status_code == 302


def test_queue_lists_pending_by_default_and_filters_by_state(setup) -> None:
    make, _ = setup
    client = make().test_client()
    _login(client)

    pending = client.get("/").get_data(as_text=True)
    assert "Agro Verde Comercio<" in pending and "Agro Verde Comercio de Sementes Ltda" in pending
    assert "Loja Sementes" not in pending
    linked = client.get("/?state=linked").get_data(as_text=True)
    assert "Loja Sementes" in linked and "Agro Verde" not in linked


def test_comparison_shows_candidates_scores_and_verdicts(setup) -> None:
    make, factory = setup
    client = make().test_client()
    _login(client)
    resolution = _pending(factory, "S2")

    page = client.get(f"/resolutions/{resolution.resolution_id}").get_data(as_text=True)

    for candidate in resolution.candidates:
        assert candidate.external_key in page
    assert "verdict-match" in page and "verdict-missing" in page
    assert 'value="accept:' in page and "None of these" in page


def test_accept_links_the_vendor_and_moves_to_the_next_pending_record(setup) -> None:
    make, factory = setup
    client = make().test_client()
    _login(client)
    resolution = _pending(factory, "S2")
    chosen = next(c for c in resolution.candidates if c.external_key == "F-003")

    response = client.post(f"/resolutions/{resolution.resolution_id}/decide", data={
        "action": f"accept:{chosen.candidate_id}", "version": resolution.version, "note": "checked invoice",
    })

    assert response.status_code == 302
    assert response.headers["Location"].startswith(f"/resolutions/{_pending(factory, 'S4').resolution_id}")
    after = _pending(factory, "S2")
    assert (after.state, after.external_key) == (LINKED, "F-003")
    with factory() as session:
        assert session.get(VendorRecord, ("amazon", "S2")).external_id == "F-003"
    history = client.get("/history").get_data(as_text=True)
    assert "checked invoice" in history and "ana" in history


def test_a_stale_page_cannot_overwrite_another_decision(setup) -> None:
    make, factory = setup
    resolution = _pending(factory, "S2")
    first, second = make().test_client(), make().test_client()
    _login(first)
    _login(second, "admin", "admin-password")

    first.post(f"/resolutions/{resolution.resolution_id}/decide",
               data={"action": "none_of_these", "version": resolution.version})
    response = second.post(f"/resolutions/{resolution.resolution_id}/decide", data={
        "action": f"accept:{resolution.candidates[0].candidate_id}", "version": resolution.version,
    }, follow_redirects=True)

    assert "changed by ana" in response.get_data(as_text=True)
    assert _pending(factory, "S2").state == NO_MATCH


def test_reopen_sends_a_decision_back_to_the_queue(setup) -> None:
    make, factory = setup
    client = make().test_client()
    _login(client)
    resolution = _pending(factory, "S1")  # auto-linked

    client.post(f"/resolutions/{resolution.resolution_id}/decide",
                data={"action": "reopen", "version": resolution.version, "note": "wrong branch"})

    assert _pending(factory, "S1").state == PENDING_REVIEW
    with factory() as session:
        assert session.get(VendorRecord, ("amazon", "S1")).external_id is None


def test_only_admins_manage_users(setup) -> None:
    make, factory = setup
    analyst = make().test_client()
    _login(analyst)
    assert analyst.get("/users").status_code == 403

    admin = make().test_client()
    _login(admin, "admin", "admin-password")
    admin.post("/users", data={"operation": "create", "username": "bea", "password": "bea-password-1"})
    assert "bea" in admin.get("/users").get_data(as_text=True)
    with factory() as session:
        from models import User
        me = session.scalar(select(User).where(User.username == "admin"))
    response = admin.post("/users", data={"operation": "toggle_active", "user_id": me.user_id}, follow_redirects=True)
    assert "cannot deactivate your own account" in response.get_data(as_text=True)


def test_deactivated_users_lose_access(setup) -> None:
    make, factory = setup
    client = make().test_client()
    _login(client)
    with factory() as session:
        from models import User
        user = session.scalar(select(User).where(User.username == "ana"))
        user.is_active = False
        session.commit()
    assert client.get("/").status_code == 302
    assert _login(client).status_code == 401


def test_security_headers_are_set(setup) -> None:
    make, _ = setup
    response = make().test_client().get("/login")
    assert response.headers["X-Frame-Options"] == "DENY"
    assert "default-src 'self'" in response.headers["Content-Security-Policy"]


def test_app_refuses_to_start_without_a_secret_key(monkeypatch) -> None:
    monkeypatch.delenv("REVIEW_SECRET_KEY", raising=False)
    monkeypatch.setattr("review_app.load_environment", lambda: None)
    with pytest.raises(RuntimeError, match="REVIEW_SECRET_KEY"):
        create_app({"DATABASE_URL": "sqlite://"})


def test_repeated_failed_sign_ins_lock_the_account_without_revealing_it(setup, monkeypatch) -> None:
    from datetime import datetime, timedelta, timezone

    from models import User

    monkeypatch.setenv("LOGIN_MAX_FAILURES", "3")
    make, factory = setup
    client = make().test_client()
    messages = set()
    for _ in range(3):
        response = _login(client, password="wrong-password")
        messages.add(response.get_data(as_text=True).count("After 3 failed attempts"))
    # Locked now: even the right password is refused, with the same message.
    locked = _login(client)
    assert locked.status_code == 401 and "After 3 failed attempts an account is locked for 15 minutes" in locked.get_data(as_text=True)
    unknown = _login(client, username="nobody")
    assert unknown.status_code == 401 and messages == {1}

    admin = make().test_client()
    _login(admin, "admin", "admin-password")
    with factory() as session:
        ana = session.scalar(select(User).where(User.username == "ana"))
    assert "locked until" in admin.get("/users").get_data(as_text=True)
    admin.post("/users", data={"operation": "unlock", "user_id": ana.user_id})
    assert _login(client).status_code == 302

    # The lock also expires on its own.
    with factory() as session:
        ana = session.get(User, ana.user_id)
        ana.locked_until = datetime.now(timezone.utc) - timedelta(seconds=1)
        session.commit()
    client.post("/logout")
    assert _login(client).status_code == 302


def test_a_successful_sign_in_resets_the_failure_count(setup, monkeypatch) -> None:
    from models import User

    monkeypatch.setenv("LOGIN_MAX_FAILURES", "3")
    make, factory = setup
    client = make().test_client()
    _login(client, password="wrong-password")
    _login(client, password="wrong-password")
    assert _login(client).status_code == 302
    client.post("/logout")
    _login(client, password="wrong-password")
    _login(client, password="wrong-password")
    assert _login(client).status_code == 302  # never reached 3 in a row
    with factory() as session:
        assert session.scalar(select(User).where(User.username == "ana")).failed_logins == 0
