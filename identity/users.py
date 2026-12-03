"""Review-application accounts (passwords hashed with Werkzeug's scrypt default)."""

import os
from datetime import datetime, timedelta, timezone
from typing import Optional

from sqlalchemy import func, select
from sqlalchemy.orm import Session
from werkzeug.security import check_password_hash, generate_password_hash

from jobs.schedule import as_utc
from models.database import utc_now
from models.identity import User

MIN_PASSWORD_LENGTH = 10


class UserError(ValueError):
    """Invalid account data (shown to the administrator)."""
    pass


def create_user(session: Session, username: str, password: str, is_admin: bool = False) -> User:
    """Create an account; usernames are unique ignoring case, passwords need 10+ characters."""
    username = (username or "").strip()
    if not username or len(username) > 150:
        raise UserError("Username must have between 1 and 150 characters.")
    if len(password or "") < MIN_PASSWORD_LENGTH:
        raise UserError(f"Password must have at least {MIN_PASSWORD_LENGTH} characters.")
    if session.scalar(select(User).where(func.lower(User.username) == username.lower())):
        raise UserError(f"User {username!r} already exists.")
    user = User(username=username, password_hash=generate_password_hash(password), is_admin=is_admin)
    session.add(user)
    session.commit()
    return user


def set_password(session: Session, user: User, password: str) -> None:
    """Replace a user's password hash."""
    if len(password or "") < MIN_PASSWORD_LENGTH:
        raise UserError(f"Password must have at least {MIN_PASSWORD_LENGTH} characters.")
    user.password_hash = generate_password_hash(password)
    session.commit()


# Compared against when the user does not exist, so timing does not reveal it.
_DUMMY_HASH = generate_password_hash("not-a-real-password")


def max_failures() -> int:
    """Failed sign-ins before an account is locked (``LOGIN_MAX_FAILURES``, default 5)."""
    return int(os.getenv("LOGIN_MAX_FAILURES", "5"))


def lock_minutes() -> float:
    """How long a locked account stays locked (``LOGIN_LOCK_MINUTES``, default 15)."""
    return float(os.getenv("LOGIN_LOCK_MINUTES", "15"))


def is_locked(user: User, now: Optional[datetime] = None) -> bool:
    locked_until = as_utc(user.locked_until)
    return bool(locked_until and locked_until > (now or datetime.now(timezone.utc)))


def authenticate(session: Session, username: str, password: str) -> Optional[User]:
    """Return the active user for these credentials, or ``None``.

    Records the sign-in time. After ``max_failures()`` wrong passwords in a row
    the account is locked for ``lock_minutes()``; while locked even the right
    password is refused. The caller shows the same message in every case, so
    the response never reveals whether a username exists or is locked.
    """
    user = session.scalar(
        select(User).where(func.lower(User.username) == (username or "").strip().lower())
    )
    if user is None:
        check_password_hash(_DUMMY_HASH, password or "")  # same timing as a real check
        return None
    if is_locked(user):
        check_password_hash(_DUMMY_HASH, password or "")
        return None
    if not check_password_hash(user.password_hash, password or ""):
        user.failed_logins = (user.failed_logins or 0) + 1
        if user.failed_logins >= max_failures():
            user.locked_until = utc_now() + timedelta(minutes=lock_minutes())
            user.failed_logins = 0
        session.commit()
        return None
    if not user.is_active:
        return None
    user.failed_logins = 0
    user.locked_until = None
    user.last_login_at = utc_now()
    session.commit()
    return user


def unlock(session: Session, user: User) -> None:
    """Clear a lock (administrators)."""
    user.failed_logins = 0
    user.locked_until = None
    session.commit()
