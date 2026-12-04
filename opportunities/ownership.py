"""Is a marketplace product ours or a competitor's?"""

import re
from dataclasses import dataclass
from typing import Optional

from identity.normalize import casefold_unaccent
from opportunities.config import OwnershipConfig

RULE = "rule"
OVERRIDE = "override"


@dataclass(frozen=True)
class Ownership:
    """The verdict for one product and why."""

    is_ours: bool
    source: str            # "rule" or "override"
    reason: str


class OwnershipRules:
    """Compiled title rules (case- and accent-insensitive)."""

    def __init__(self, config: OwnershipConfig) -> None:
        self.brands = [self._compile(p) for p in config.brand_patterns]
        self.lines = [self._compile(p) for p in config.line_patterns]

    @staticmethod
    def _compile(pattern: str) -> tuple[str, "re.Pattern[str]"]:
        # Patterns are matched case-insensitively against the title with accents
        # and punctuation removed, so write them without accents.
        return pattern, re.compile(pattern, re.IGNORECASE)

    def match(self, title: Optional[str]) -> Optional[str]:
        """The reason the title is ours, or None for a competitor product."""
        text = casefold_unaccent(title) or ""
        for kind, rules in (("brand", self.brands), ("product line", self.lines)):
            for original, regex in rules:
                found = regex.search(text)
                if found:
                    return f"{kind} “{found.group(0)}” in the title"
        return None

    def classify(self, title: Optional[str], override: Optional[bool] = None,
                 override_by: Optional[str] = None) -> Ownership:
        """Apply an analyst override first, then the title rules."""
        if override is not None:
            who = f" by {override_by}" if override_by else ""
            return Ownership(override, OVERRIDE, f"marked as {'ours' if override else 'a competitor'}{who}")
        reason = self.match(title)
        return Ownership(reason is not None, RULE, reason or "no brand or product line of ours in the title")
