"""Flask review interface for identity resolution (ARCHITECTURE_ROADMAP.md §6.5).

Run locally::

    export DATABASE_URL=postgresql://...   REVIEW_SECRET_KEY=<random>
    flask --app review_app run

In production, serve ``review_app:create_app()`` with gunicorn behind HTTPS.
The app only reads and writes our database; it never connects to the ERP.
"""

import os
from datetime import timedelta
from typing import Any, Optional

from flask import Flask, g
from flask_login import LoginManager
from flask_wtf.csrf import CSRFProtect
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from include import load_environment
from models.identity import User

csrf = CSRFProtect()
login_manager = LoginManager()
login_manager.login_view = "auth.login"
login_manager.login_message = "Please sign in to continue."
login_manager.login_message_category = "info"


def create_app(overrides: Optional[dict[str, Any]] = None) -> Flask:
    """Build the review app; ``overrides`` replace settings (tests pass ``ENGINE``).

    Raises ``RuntimeError`` when ``DATABASE_URL`` or ``REVIEW_SECRET_KEY`` is missing.
    """
    load_environment()
    app = Flask(__name__)
    app.config.update(
        DATABASE_URL=os.getenv("DATABASE_URL"),
        SECRET_KEY=os.getenv("REVIEW_SECRET_KEY"),
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=os.getenv("REVIEW_SECURE_COOKIES", "true").lower() != "false",
        REMEMBER_COOKIE_SECURE=os.getenv("REVIEW_SECURE_COOKIES", "true").lower() != "false",
        PERMANENT_SESSION_LIFETIME=timedelta(hours=int(os.getenv("REVIEW_SESSION_HOURS", "10"))),
        QUEUE_PAGE_SIZE=50,
    )
    app.config.update(overrides or {})
    if not app.config["DATABASE_URL"]:
        raise RuntimeError("DATABASE_URL is required for the review app")
    if not app.config["SECRET_KEY"]:
        raise RuntimeError("REVIEW_SECRET_KEY is required (a long random value)")

    engine = app.config.get("ENGINE") or create_engine(app.config["DATABASE_URL"], pool_pre_ping=True)
    app.extensions["db_sessions"] = sessionmaker(bind=engine, expire_on_commit=False)

    csrf.init_app(app)
    login_manager.init_app(app)

    from review_app import auth, data_views, jobs_views, views

    app.register_blueprint(auth.bp)
    app.register_blueprint(views.bp)
    app.register_blueprint(data_views.bp)
    app.register_blueprint(jobs_views.bp)
    app.context_processor(jobs_views.schedule_helpers)
    app.jinja_env.filters["pct"] = lambda value: "-" if value is None else f"{float(value):.1f}%"
    app.jinja_env.filters["when"] = lambda value: value.strftime("%Y-%m-%d %H:%M") if value else "-"
    app.jinja_env.filters["money"] = lambda value, currency=None: (
        "-" if value is None else (f"{currency} " if currency else "") + f"{float(value):,.2f}"
    )

    @app.teardown_appcontext
    def _close_session(_exc: Optional[BaseException]) -> None:
        session = g.pop("db", None)
        if session is not None:
            session.close()

    @app.after_request
    def _security_headers(response):
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "same-origin")
        response.headers.setdefault(
            "Content-Security-Policy", "default-src 'self'; style-src 'self'; script-src 'self'"
        )
        return response

    return app


def db():
    """The request's SQLAlchemy session."""
    from flask import current_app

    if "db" not in g:
        g.db = current_app.extensions["db_sessions"]()
    return g.db


@login_manager.user_loader
def _load_user(user_id: str) -> Optional["LoginUser"]:
    user = db().get(User, user_id)
    return LoginUser(user) if user is not None and user.is_active else None


class LoginUser:
    """Flask-Login wrapper around the ``User`` row."""

    def __init__(self, user: User) -> None:
        self.row = user

    is_authenticated = True
    is_anonymous = False

    @property
    def is_active(self) -> bool:
        """Inactive accounts are signed out on their next request."""
        return self.row.is_active

    @property
    def is_admin(self) -> bool:
        """Administrators can manage users."""
        return self.row.is_admin

    @property
    def username(self) -> str:
        """The account's username."""
        return self.row.username

    @property
    def user_id(self) -> str:
        """The ``users.user_id`` primary key."""
        return self.row.user_id

    def get_id(self) -> str:
        """Identifier Flask-Login stores in the session."""
        return self.row.user_id
