"""Human review decisions, shared by the Flask app and tests.

Every action checks the version the analyst saw (optimistic locking), writes
the local external ID in the same transaction, and appends an audit event.
"""

from typing import Optional

from sqlalchemy.orm import Session
from sqlalchemy.orm.exc import StaleDataError

from identity.local import LinkConflict, set_link
from models.database import utc_now
from models.identity import (
    CANDIDATE_ACCEPTED,
    CANDIDATE_OPEN,
    CANDIDATE_REJECTED,
    LINKED,
    METHOD_HUMAN,
    NO_MATCH,
    PENDING_REVIEW,
    IdentityCandidate,
    IdentityResolution,
    IdentityReviewEvent,
)


class ReviewError(Exception):
    """A decision that cannot be applied (shown to the analyst)."""


class ConcurrentReview(ReviewError):
    """The resolution changed since the analyst loaded it."""

    def __init__(self, resolution: Optional[IdentityResolution]) -> None:
        who = resolution.decider.username if resolution and resolution.decider else "a sync or another analyst"
        super().__init__(f"This record was changed by {who} while you were reviewing it.")


def _load(session: Session, resolution_id: str, expected_version: int) -> IdentityResolution:
    resolution = session.get(IdentityResolution, resolution_id)
    if resolution is None:
        raise ReviewError("This record no longer exists.")
    if resolution.version != expected_version:
        raise ConcurrentReview(resolution)
    return resolution


def _candidate(resolution: IdentityResolution, candidate_id: str) -> IdentityCandidate:
    for candidate in resolution.candidates:
        if candidate.candidate_id == candidate_id:
            return candidate
    raise ReviewError("This candidate does not belong to the record.")


def _commit(session: Session, resolution: IdentityResolution, action: str, from_state: str,
            user_id: str, candidate_id: Optional[str], note: Optional[str]) -> None:
    session.add(IdentityReviewEvent(
        resolution_id=resolution.resolution_id, candidate_id=candidate_id, user_id=user_id,
        action=action, from_state=from_state, to_state=resolution.state,
        note=(note or "").strip()[:2000] or None,
    ))
    try:
        session.commit()
    except StaleDataError as exc:  # someone committed between our read and write
        session.rollback()
        raise ConcurrentReview(session.get(IdentityResolution, resolution.resolution_id)) from exc


def _decide(resolution: IdentityResolution, state: str, user_id: str, external_key: Optional[str]) -> None:
    resolution.state = state
    resolution.method = METHOD_HUMAN
    resolution.external_key = external_key
    resolution.decided_by = user_id
    resolution.decided_at = utc_now()


def accept(session: Session, resolution_id: str, expected_version: int, candidate_id: str,
           user_id: str, note: Optional[str] = None) -> IdentityResolution:
    """Link the local record to this candidate; the other candidates are rejected."""
    resolution = _load(session, resolution_id, expected_version)
    if resolution.state != PENDING_REVIEW:
        raise ReviewError("Only records waiting for review can be accepted; reopen it first.")
    chosen = _candidate(resolution, candidate_id)
    if chosen.status == CANDIDATE_REJECTED:
        raise ReviewError("This candidate was rejected; reopen the record to reconsider it.")
    from_state = resolution.state
    try:
        set_link(session, resolution.entity, resolution.marketplace, resolution.local_id, chosen.external_key)
    except (LinkConflict, LookupError) as exc:
        session.rollback()
        raise ReviewError(str(exc)) from exc
    for candidate in resolution.candidates:
        candidate.status = CANDIDATE_ACCEPTED if candidate is chosen else CANDIDATE_REJECTED
    _decide(resolution, LINKED, user_id, chosen.external_key)
    _commit(session, resolution, "accept", from_state, user_id, chosen.candidate_id, note)
    return resolution


def reject(session: Session, resolution_id: str, expected_version: int, candidate_id: str,
           user_id: str, note: Optional[str] = None) -> IdentityResolution:
    """Reject one candidate; rejecting the last open one means "no match"."""
    resolution = _load(session, resolution_id, expected_version)
    if resolution.state != PENDING_REVIEW:
        raise ReviewError("Only records waiting for review can be changed; reopen it first.")
    candidate = _candidate(resolution, candidate_id)
    from_state = resolution.state
    candidate.status = CANDIDATE_REJECTED
    if not any(c.status == CANDIDATE_OPEN for c in resolution.candidates):
        _decide(resolution, NO_MATCH, user_id, None)
    else:
        resolution.updated_at = utc_now()  # bumps the version
    _commit(session, resolution, "reject", from_state, user_id, candidate.candidate_id, note)
    return resolution


def none_of_these(session: Session, resolution_id: str, expected_version: int,
                  user_id: str, note: Optional[str] = None) -> IdentityResolution:
    """Reject every candidate and record the decision as "no match"."""
    resolution = _load(session, resolution_id, expected_version)
    if resolution.state != PENDING_REVIEW:
        raise ReviewError("Only records waiting for review can be changed; reopen it first.")
    from_state = resolution.state
    for candidate in resolution.candidates:
        candidate.status = CANDIDATE_REJECTED
    _decide(resolution, NO_MATCH, user_id, None)
    _commit(session, resolution, "none_of_these", from_state, user_id, None, note)
    return resolution


def reopen(session: Session, resolution_id: str, expected_version: int,
           user_id: str, note: Optional[str] = None) -> IdentityResolution:
    """Send a decided record back to the queue and clear its link.

    The previously accepted candidate becomes open again and rejected ones stay
    rejected. If that leaves nothing open (a "none of these" decision), every
    candidate is reopened so the analyst can reconsider all of them.
    """
    resolution = _load(session, resolution_id, expected_version)
    if resolution.state == PENDING_REVIEW:
        raise ReviewError("This record is already waiting for review.")
    from_state = resolution.state
    if resolution.external_key is not None:
        set_link(session, resolution.entity, resolution.marketplace, resolution.local_id, None)
    for candidate in resolution.candidates:
        if candidate.status == CANDIDATE_ACCEPTED:
            candidate.status = CANDIDATE_OPEN
    if not any(c.status == CANDIDATE_OPEN for c in resolution.candidates):
        # Nothing left to choose from: let the analyst reconsider everything.
        for candidate in resolution.candidates:
            candidate.status = CANDIDATE_OPEN
    resolution.state = PENDING_REVIEW
    resolution.method = None
    resolution.external_key = None
    resolution.decided_by = None
    resolution.decided_at = None
    _commit(session, resolution, "reopen", from_state, user_id, None, note)
    return resolution
