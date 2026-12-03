"""Persistence for identity resolution and the review application.

See ARCHITECTURE_ROADMAP.md section 6. All of these tables live in our own
database; the external database is only ever read.
"""

from datetime import datetime
from decimal import Decimal
from typing import Any, Dict, List, Optional

from sqlalchemy import (
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    JSON,
    Numeric,
    String,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from models.database import Base, new_id, utc_now

# Resolution states
PENDING_REVIEW = "pending_review"
LINKED = "linked"
NO_MATCH = "no_match"
RESOLUTION_STATES = (PENDING_REVIEW, LINKED, NO_MATCH)

# How a resolution was decided
METHOD_AUTO = "auto"
METHOD_HUMAN = "human"

# Candidate statuses
CANDIDATE_OPEN = "open"
CANDIDATE_ACCEPTED = "accepted"
CANDIDATE_REJECTED = "rejected"

# Entities that can be resolved
ENTITY_VENDOR = "vendor"
ENTITY_PRODUCT = "product"
ENTITIES = (ENTITY_VENDOR, ENTITY_PRODUCT)


class User(Base):
    """Review application account."""

    __tablename__ = "users"

    user_id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    username: Mapped[str] = mapped_column(String(150), nullable=False, unique=True)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    is_admin: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    # May start extractions and identity syncs from the interface (admins always can).
    can_run_jobs: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    # Sign-in limiting (identity.users.authenticate).
    failed_logins: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    locked_until: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, nullable=False)
    last_login_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))


class IdentitySyncRun(Base):
    """One execution of ``sync-identities``."""

    __tablename__ = "identity_sync_runs"

    sync_run_id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    entity: Mapped[str] = mapped_column(String(40), nullable=False)
    marketplace: Mapped[Optional[str]] = mapped_column(String(100))
    status: Mapped[str] = mapped_column(String(40), nullable=False)
    dry_run: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    config_hash: Mapped[Optional[str]] = mapped_column(String(128))
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, nullable=False)
    finished_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    counts: Mapped[Dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)
    error_message: Mapped[Optional[str]] = mapped_column(String(4000))


class IdentityResolution(Base):
    """The matching state of one local record (the review queue)."""

    __tablename__ = "identity_resolutions"
    __table_args__ = (
        UniqueConstraint("entity", "marketplace", "local_id", name="uq_identity_resolution_local"),
        Index("ix_identity_resolutions_queue", "entity", "state", "top_score"),
    )

    resolution_id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    entity: Mapped[str] = mapped_column(String(40), nullable=False)
    marketplace: Mapped[str] = mapped_column(String(100), nullable=False)
    local_id: Mapped[str] = mapped_column(String(255), nullable=False)
    state: Mapped[str] = mapped_column(String(40), nullable=False)
    method: Mapped[Optional[str]] = mapped_column(String(20))
    external_key: Mapped[Optional[str]] = mapped_column(String(255))
    top_score: Mapped[Optional[Decimal]] = mapped_column(Numeric(5, 2))
    local_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    local_snapshot: Mapped[Dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)
    decided_by: Mapped[Optional[str]] = mapped_column(ForeignKey("users.user_id"))
    decided_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, onupdate=utc_now, nullable=False
    )
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)

    candidates: Mapped[List["IdentityCandidate"]] = relationship(
        back_populates="resolution",
        cascade="all, delete-orphan",
        order_by="IdentityCandidate.score.desc()",
    )
    decider: Mapped[Optional[User]] = relationship()

    __mapper_args__ = {"version_id_col": version}


class IdentityCandidate(Base):
    """One external record proposed for a resolution."""

    __tablename__ = "identity_candidates"
    __table_args__ = (
        UniqueConstraint("resolution_id", "external_key", name="uq_identity_candidate_external"),
    )

    candidate_id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    resolution_id: Mapped[str] = mapped_column(
        ForeignKey("identity_resolutions.resolution_id", ondelete="CASCADE"), nullable=False, index=True
    )
    external_key: Mapped[str] = mapped_column(String(255), nullable=False)
    score: Mapped[Decimal] = mapped_column(Numeric(5, 2), nullable=False)
    signals: Mapped[Dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)
    external_snapshot: Mapped[Dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default=CANDIDATE_OPEN)
    sync_run_id: Mapped[Optional[str]] = mapped_column(
        ForeignKey("identity_sync_runs.sync_run_id", ondelete="SET NULL")
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, nullable=False)

    resolution: Mapped[IdentityResolution] = relationship(back_populates="candidates")


class IdentityReviewEvent(Base):
    """Append-only audit log of every decision."""

    __tablename__ = "identity_review_events"
    __table_args__ = (Index("ix_identity_review_events_at", "at"),)

    event_id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    resolution_id: Mapped[str] = mapped_column(
        ForeignKey("identity_resolutions.resolution_id", ondelete="CASCADE"), nullable=False, index=True
    )
    candidate_id: Mapped[Optional[str]] = mapped_column(
        ForeignKey("identity_candidates.candidate_id", ondelete="SET NULL")
    )
    user_id: Mapped[Optional[str]] = mapped_column(ForeignKey("users.user_id"))
    action: Mapped[str] = mapped_column(String(40), nullable=False)
    from_state: Mapped[Optional[str]] = mapped_column(String(40))
    to_state: Mapped[Optional[str]] = mapped_column(String(40))
    note: Mapped[Optional[str]] = mapped_column(String(2000))
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, nullable=False)

    user: Mapped[Optional[User]] = relationship()
    resolution: Mapped[IdentityResolution] = relationship()
    candidate: Mapped[Optional[IdentityCandidate]] = relationship()
