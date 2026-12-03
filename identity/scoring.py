"""Confidence scoring (0-100) and the auto-link / review / no-match policy."""

from dataclasses import dataclass, field
from typing import Any, Optional

from rapidfuzz import fuzz

from identity.config import IdentityConfig, Signal
from identity.normalize import normalize
from models.identity import LINKED, NO_MATCH, PENDING_REVIEW


@dataclass
class ScoredCandidate:
    """An external row with its score and per-signal breakdown."""
    key: str
    score: float
    signals: dict[str, Any]
    fields: dict[str, Any]


@dataclass
class Decision:
    """The outcome for one local record and the candidates kept."""
    state: str
    candidates: list[ScoredCandidate] = field(default_factory=list)

    @property
    def linked_key(self) -> Optional[str]:
        """External key to link, when the decision is an automatic link."""
        return self.candidates[0].key if self.state == LINKED else None


def _as_list(value: Any) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, (list, tuple, set)):
        return [item for item in value if item not in (None, "")]
    return [value] if str(value).strip() else []


def _compare(signal: Signal, local: Any, external: Any) -> Optional[float]:
    """Similarity in [0, 1], or None when one side has no value."""
    if signal.comparer == "numeric_proximity":
        try:
            a, b = float(local), float(external)
        except (TypeError, ValueError):
            return None
        biggest = max(abs(a), abs(b))
        if biggest == 0:
            return 1.0
        return max(0.0, 1.0 - (abs(a - b) / biggest) / signal.tolerance)

    left = normalize(signal.normalize, local)
    right = normalize(signal.normalize, external)
    if left is None or right is None:
        return None
    if signal.comparer == "exact":
        return 1.0 if left == right else 0.0
    if signal.comparer == "fuzzy_token_set":
        # Generous: a name contained in a longer one scores 100.
        return fuzz.token_set_ratio(left, right) / 100.0
    if signal.comparer == "fuzzy_name":
        # Word order does not matter, but extra or missing words lower the
        # score ("Agro" vs "Agro Verde Comercio" is not a match).
        return (fuzz.token_set_ratio(left, right) + fuzz.token_sort_ratio(left, right)) / 200.0
    raise ValueError(f"Unknown comparer {signal.comparer!r}")


def score(config: IdentityConfig, local: dict[str, Any], external: dict[str, Any]) -> tuple[float, dict[str, Any]]:
    """Weighted mean of the signals both sides have, as a percentage.

    An exact match on a ``decisive`` signal scores 100; a decisive signal
    present on both sides that differs caps the score below ``auto_accept``.
    """
    breakdown: dict[str, Any] = {}
    weighted = total_weight = 0.0
    decisive_hit = decisive_conflict = False
    for name, signal in config.signals.items():
        best: Optional[float] = None
        best_pair: tuple[Any, Any] = (None, None)
        external_values = [value for field in [name, *signal.also_against]
                           for value in _as_list(external.get(field))]
        for local_value in _as_list(local.get(name)):
            for external_value in external_values:
                similarity = _compare(signal, local_value, external_value)
                if similarity is not None and (best is None or similarity > best):
                    best, best_pair = similarity, (local_value, external_value)
        entry: dict[str, Any] = {
            "comparer": signal.comparer,
            "weight": signal.weight,
            "decisive": signal.decisive,
            "local": best_pair[0] if best is not None else _first(local.get(name)),
            "external": best_pair[1] if best is not None else _first(external_values),
            "similarity": None if best is None else round(best * 100, 2),
        }
        breakdown[name] = entry
        if best is None:
            continue
        weighted += signal.weight * best
        total_weight += signal.weight
        if signal.decisive:
            if best >= 1.0:
                decisive_hit = True
            elif signal.comparer == "exact":
                decisive_conflict = True

    value = 100.0 * weighted / total_weight if total_weight else 0.0
    if decisive_hit:
        value = 100.0
    elif decisive_conflict:
        value = min(value, max(0.0, config.thresholds.auto_accept - 1))
    return round(value, 2), breakdown


def _first(value: Any) -> Any:
    values = _as_list(value)
    return values[0] if values else None


def evidence(config: IdentityConfig, breakdown: dict[str, Any]) -> float:
    """Share of the configured signal weight that both sides could compare."""
    total = sum(signal.weight for signal in config.signals.values())
    present = sum(
        config.signals[name].weight
        for name, entry in breakdown.items()
        if name in config.signals and entry.get("similarity") is not None
    )
    return present / total if total else 0.0


def decide(config: IdentityConfig, local: dict[str, Any], rows: list[dict[str, Any]]) -> Decision:
    """Score external rows and apply the thresholds."""
    thresholds = config.thresholds
    scored = []
    for row in rows:
        value, breakdown = score(config, local, row["fields"])
        scored.append(ScoredCandidate(row["key"], value, breakdown, row["fields"]))
    scored.sort(key=lambda candidate: (-candidate.score, candidate.key))
    kept = [c for c in scored if c.score >= thresholds.review_floor][: config.max_candidates]
    if not kept:
        return Decision(NO_MATCH, [])
    top = kept[0]
    runner_up = kept[1].score if len(kept) > 1 else None
    if (
        top.score >= thresholds.auto_accept
        and evidence(config, top.signals) >= thresholds.min_auto_evidence
        and (runner_up is None or top.score - runner_up >= thresholds.ambiguity_margin)
    ):
        return Decision(LINKED, kept)
    return Decision(PENDING_REVIEW, kept)
