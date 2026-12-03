"""Tune thresholds from decisions analysts actually made.

For every record a person decided (linked to a candidate, or "none of these"),
replay the automatic policy with other thresholds on the stored candidate
scores and signals, and count how many would have been linked automatically,
correctly or wrongly. Human decisions are the ground truth here.
"""

from dataclasses import dataclass
from typing import Iterable, Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from identity.config import IdentityConfig
from identity.scoring import evidence
from models.identity import LINKED, METHOD_HUMAN, NO_MATCH, IdentityResolution


@dataclass
class Replay:
    """Outcome of replaying the policy with one threshold pair."""

    auto_accept: float
    min_auto_evidence: float
    decisions: int = 0
    would_link_correctly: int = 0
    would_link_wrongly: int = 0

    @property
    def still_reviewed(self) -> int:
        """Decisions that would still have gone to a person."""
        return self.decisions - self.would_link_correctly - self.would_link_wrongly


def _would_auto_link(config: IdentityConfig, candidates: list, auto_accept: float,
                     min_auto_evidence: float) -> Optional[str]:
    """The external key the policy would link, or None."""
    ranked = sorted(candidates, key=lambda c: (-float(c.score), c.external_key))
    if not ranked:
        return None
    top = ranked[0]
    runner_up = float(ranked[1].score) if len(ranked) > 1 else None
    if float(top.score) < auto_accept:
        return None
    if runner_up is not None and float(top.score) - runner_up < config.thresholds.ambiguity_margin:
        return None
    if evidence(config, top.signals or {}) < min_auto_evidence:
        return None
    return top.external_key


def replay(session: Session, config: IdentityConfig, auto_accepts: Iterable[float],
           evidences: Iterable[float], marketplace: Optional[str] = None) -> list[Replay]:
    """Replay the policy over human decisions for each threshold pair."""
    statement = select(IdentityResolution).where(
        IdentityResolution.entity == config.entity,
        IdentityResolution.method == METHOD_HUMAN,
        IdentityResolution.state.in_((LINKED, NO_MATCH)),
    )
    if marketplace:
        statement = statement.where(IdentityResolution.marketplace == marketplace)
    decided = [(r.external_key, list(r.candidates)) for r in session.scalars(statement)]
    results = []
    for auto_accept in auto_accepts:
        for min_evidence in evidences:
            result = Replay(auto_accept, min_evidence, decisions=len(decided))
            for answer, candidates in decided:
                linked = _would_auto_link(config, candidates, auto_accept, min_evidence)
                if linked is None:
                    continue
                if answer is not None and linked == answer:
                    result.would_link_correctly += 1
                else:
                    result.would_link_wrongly += 1
            results.append(result)
    return results


def recommend(results: list[Replay]) -> Optional[Replay]:
    """The setting that automates the most with zero wrong links, if any."""
    safe = [r for r in results if r.would_link_wrongly == 0 and r.would_link_correctly > 0]
    return max(safe, key=lambda r: (r.would_link_correctly, r.auto_accept, r.min_auto_evidence), default=None)
