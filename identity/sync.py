"""``sync-identities``: score local records against the external table.

Rules (ARCHITECTURE_ROADMAP.md §6):

* a resolution decided by a person is never changed by a sync;
* rejected candidates are never offered again;
* once a person has acted on a record (for example rejected one candidate),
  a sync refreshes its candidates but never decides it automatically;
* automatic decisions are re-evaluated only when the local data changed
  (or with ``force``), and pending ones are refreshed on every sync.
"""

import logging
from collections import Counter
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Callable, Optional

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from identity.config import IdentityConfig
from identity.local import LOCAL_FIELDS, LinkConflict, fingerprint, iter_local, set_link
from identity.scoring import Decision, decide
from identity.source import ExternalSource
from models.database import utc_now
from models.identity import (
    CANDIDATE_ACCEPTED,
    CANDIDATE_OPEN,
    CANDIDATE_REJECTED,
    LINKED,
    METHOD_AUTO,
    METHOD_HUMAN,
    NO_MATCH,
    PENDING_REVIEW,
    IdentityCandidate,
    IdentityResolution,
    IdentityReviewEvent,
    IdentitySyncRun,
)

logger = logging.getLogger("pymarket_scrapper.identity.sync")


@dataclass
class SyncPreview:
    """One record's outcome in a ``--dry-run``."""
    marketplace: str
    local_id: str
    state: str
    top: list[tuple[str, float]]


@dataclass
class SyncResult:
    """Counts per outcome, dry-run previews and the sync run ID."""
    counts: Counter = field(default_factory=Counter)
    previews: list[SyncPreview] = field(default_factory=list)
    sync_run_id: Optional[str] = None


class IdentitySync:
    """Run identity resolution for one entity configuration."""
    def __init__(
        self,
        session_factory: Callable[[], Session],
        config: IdentityConfig,
        source: ExternalSource,
    ) -> None:
        self.session_factory = session_factory
        self.config = config
        self.source = source
        available = set(LOCAL_FIELDS[config.entity])
        unknown = set(config.target.fields) - available
        if unknown:
            raise ValueError(
                f"Unknown local {config.entity} field(s) {sorted(unknown)}; "
                f"available: {sorted(available)}"
            )

    def run(
        self,
        marketplace: Optional[str] = None,
        limit: Optional[int] = None,
        dry_run: bool = False,
        force: bool = False,
    ) -> SyncResult:
        """Process local records (optionally one marketplace, up to ``limit``).

        With ``dry_run`` nothing is written; ``force`` re-scores unchanged automatic decisions.
        """
        result = SyncResult()
        run_id = None if dry_run else self._start_run(marketplace)
        result.sync_run_id = run_id
        try:
            with self.session_factory() as reader:
                for index, (record_marketplace, local_id, fields) in enumerate(
                    iter_local(reader, self.config.entity, marketplace)
                ):
                    if limit is not None and index >= limit:
                        break
                    outcome = self._sync_one(
                        record_marketplace, local_id, fields, run_id, dry_run, force, result
                    )
                    result.counts[outcome] += 1
        except BaseException as exc:
            if run_id:
                self._finish_run(run_id, "failed", result.counts, f"{type(exc).__name__}: {exc}")
            raise
        if run_id:
            self._finish_run(run_id, "succeeded", result.counts)
        logger.info("identity sync %s counts=%s", self.config.entity, dict(result.counts))
        return result

    # ---------------------------------------------------------------- per row
    def _sync_one(
        self,
        marketplace: str,
        local_id: str,
        fields: dict[str, Any],
        run_id: Optional[str],
        dry_run: bool,
        force: bool,
        result: SyncResult,
    ) -> str:
        entity = self.config.entity
        local = {name: fields.get(name) for name in self.config.target.fields}
        local_hash = fingerprint(local)
        with self.session_factory() as session:
            resolution = session.scalar(
                select(IdentityResolution).where(
                    IdentityResolution.entity == entity,
                    IdentityResolution.marketplace == marketplace,
                    IdentityResolution.local_id == local_id,
                )
            )
            if resolution is not None:
                if resolution.method == METHOD_HUMAN and resolution.state in (LINKED, NO_MATCH):
                    return "kept_human_decision"
                if (
                    not force
                    and resolution.state != PENDING_REVIEW
                    and resolution.local_fingerprint == local_hash
                ):
                    return "unchanged"

            rejected = {
                c.external_key for c in (resolution.candidates if resolution else [])
                if c.status == CANDIDATE_REJECTED
            }
            rows = [row for row in self.source.candidates(local) if row["key"] not in rejected]
            decision = decide(self.config, local, rows)
            if resolution is not None and decision.state != PENDING_REVIEW and self._reviewed(session, resolution):
                decision = Decision(PENDING_REVIEW, decision.candidates)
            if dry_run:
                result.previews.append(SyncPreview(
                    marketplace, local_id, decision.state,
                    [(c.key, c.score) for c in decision.candidates],
                ))
                return decision.state

            is_new = resolution is None
            if is_new:
                resolution = IdentityResolution(
                    entity=entity, marketplace=marketplace, local_id=local_id,
                    state=PENDING_REVIEW, local_fingerprint=local_hash,
                )
                session.add(resolution)
                session.flush()
            outcome = self._apply(session, resolution, decision, local, local_hash, run_id, is_new)
            session.commit()
            return outcome

    def _apply(
        self,
        session: Session,
        resolution: IdentityResolution,
        decision: Decision,
        local: dict[str, Any],
        local_hash: str,
        run_id: Optional[str],
        is_new: bool,
    ) -> str:
        previous_state = None if is_new else resolution.state
        previous_key = resolution.external_key
        resolution.local_fingerprint = local_hash
        resolution.local_snapshot = local
        resolution.top_score = (
            Decimal(str(decision.candidates[0].score)) if decision.candidates else None
        )

        # Refresh open candidates; keep rejected ones (never re-offered).
        existing = {c.external_key: c for c in resolution.candidates}
        kept_keys = {c.key for c in decision.candidates}
        for key, candidate in existing.items():
            if candidate.status != CANDIDATE_REJECTED and key not in kept_keys:
                resolution.candidates.remove(candidate)
        for scored in decision.candidates:
            candidate = existing.get(scored.key)
            if candidate is None:
                candidate = IdentityCandidate(external_key=scored.key)
                resolution.candidates.append(candidate)
            candidate.score = Decimal(str(scored.score))
            candidate.signals = scored.signals
            candidate.external_snapshot = scored.fields
            candidate.status = CANDIDATE_OPEN
            candidate.sync_run_id = run_id

        state, note = decision.state, None
        if state == LINKED:
            try:
                set_link(session, resolution.entity, resolution.marketplace,
                         resolution.local_id, decision.linked_key)
            except LinkConflict as exc:
                state, note = PENDING_REVIEW, str(exc)
        if state != LINKED and previous_key is not None:
            set_link(session, resolution.entity, resolution.marketplace, resolution.local_id, None)

        resolution.state = state
        resolution.method = METHOD_AUTO if state in (LINKED, NO_MATCH) else None
        resolution.external_key = decision.linked_key if state == LINKED else None
        resolution.decided_by = None
        resolution.decided_at = utc_now() if resolution.method else None
        if state == LINKED:
            for candidate in resolution.candidates:
                if candidate.external_key == decision.linked_key:
                    candidate.status = CANDIDATE_ACCEPTED
        session.flush()

        if is_new or previous_state != state or previous_key != resolution.external_key or note:
            action = {LINKED: "auto_link", NO_MATCH: "auto_no_match", PENDING_REVIEW: "queued"}[state]
            accepted = next(
                (c.candidate_id for c in resolution.candidates if c.status == CANDIDATE_ACCEPTED), None
            )
            session.add(IdentityReviewEvent(
                resolution_id=resolution.resolution_id,
                candidate_id=accepted,
                action=action,
                from_state=previous_state,
                to_state=state,
                note=note,
            ))
        return state

    @staticmethod
    def _reviewed(session: Session, resolution: IdentityResolution) -> bool:
        return session.scalar(
            select(IdentityReviewEvent.event_id).where(
                IdentityReviewEvent.resolution_id == resolution.resolution_id,
                IdentityReviewEvent.user_id.is_not(None),
            ).limit(1)
        ) is not None

    # ---------------------------------------------------------------- run log
    def _start_run(self, marketplace: Optional[str]) -> str:
        with self.session_factory() as session:
            run = IdentitySyncRun(
                entity=self.config.entity, marketplace=marketplace, status="running",
                config_hash=self.config.config_hash(),
            )
            session.add(run)
            session.commit()
            return run.sync_run_id

    def _finish_run(self, run_id: str, status: str, counts: Counter, error: Optional[str] = None) -> None:
        with self.session_factory() as session:
            run = session.get(IdentitySyncRun, run_id)
            run.status = status
            run.counts = dict(counts)
            run.finished_at = utc_now()
            run.error_message = error[:4000] if error else None
            session.commit()


def session_factory_for(url: str) -> "sessionmaker[Session]":
    """Session factory for our database URL."""
    from sqlalchemy import create_engine

    return sessionmaker(bind=create_engine(url), expire_on_commit=False)
