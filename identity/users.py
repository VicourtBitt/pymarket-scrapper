"""Review-application accounts (passwords hashed with Werkzeug's scrypt default)."""

from typing import Optional

from sqlalchemy import func, select
from sqlalchemy.orm import Session
from werkzeug.security import check_password_hash, generate_password_hash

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


def authenticate(session: Session, username: str, password: str) -> Optional[User]:
    """Return the active user for these credentials, or ``None``; records the sign-in time."""
    user = session.scalar(
        select(User).where(func.lower(User.username) == (username or "").strip().lower())
    )
    if user is None:
        check_password_hash(_DUMMY_HASH, password or "")
        return None
    if not user.is_active or not check_password_hash(user.password_hash, password or ""):
        return None
    user.last_login_at = utc_now()
    session.commit()
    return user
