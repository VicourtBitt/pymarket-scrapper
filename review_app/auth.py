"""Sign-in, sign-out and the admin-only guard."""

from functools import wraps
from urllib.parse import urlsplit

from flask import Blueprint, abort, flash, redirect, render_template, request, session, url_for
from flask_login import current_user, login_required, login_user, logout_user

from identity.users import authenticate, lock_minutes, max_failures
from review_app import LoginUser, db

bp = Blueprint("auth", __name__)


def admin_required(view):
    """Decorator: signed-in administrators only (others get 403)."""
    @wraps(view)
    @login_required
    def wrapper(*args, **kwargs):
        if not current_user.is_admin:
            abort(403)
        return view(*args, **kwargs)

    return wrapper


def _safe_next(target: str | None) -> str:
    """Only allow redirects to paths on this site (no open redirect)."""
    if not target:
        return url_for("views.queue")
    parts = urlsplit(target)
    if parts.scheme or parts.netloc or not target.startswith("/") or target.startswith("//"):
        return url_for("views.queue")
    return target


@bp.route("/login", methods=["GET", "POST"])
def login():
    """Sign-in form; renews the session and redirects to a local ``next`` URL."""
    if current_user.is_authenticated:
        return redirect(url_for("views.queue"))
    if request.method == "POST":
        user = authenticate(db(), request.form.get("username", ""), request.form.get("password", ""))
        if user is None:
            # One message for every failure, so it never reveals whether an
            # account exists or is locked.
            flash(f"Invalid username or password. After {max_failures()} failed attempts an account "
                  f"is locked for {lock_minutes():g} minutes.", "error")
            return render_template("login.html", username=request.form.get("username", "")), 401
        session.clear()  # new session id on sign-in
        login_user(LoginUser(user))
        session.permanent = True
        return redirect(_safe_next(request.args.get("next")))
    return render_template("login.html", username="")


@bp.route("/logout", methods=["POST"])
@login_required
def logout():
    """Sign out (POST only, CSRF-protected)."""
    logout_user()
    session.clear()
    flash("Signed out.", "info")
    return redirect(url_for("auth.login"))
