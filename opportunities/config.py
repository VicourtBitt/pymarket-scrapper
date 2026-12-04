"""``configs/opportunities.yml``: ownership rules (and, later, similarity settings)."""

import os
import re
from pathlib import Path
from typing import Optional

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from models.config_reader import ConfigFileError, ConfigParseError, ConfigValidationError


class OwnershipConfig(BaseModel):
    """Regular expressions that identify our products by their title."""

    model_config = ConfigDict(extra="forbid")

    brand_patterns: list[str] = Field(min_length=1)
    line_patterns: list[str] = Field(default_factory=list)

    @field_validator("brand_patterns", "line_patterns")
    @classmethod
    def _valid_regex(cls, patterns: list[str]) -> list[str]:
        for pattern in patterns:
            try:
                re.compile(pattern)
            except re.error as exc:
                raise ValueError(f"invalid pattern {pattern!r}: {exc}") from exc
        return patterns


class OpportunitiesConfig(BaseModel):
    """The whole ``configs/opportunities.yml``."""

    model_config = ConfigDict(extra="forbid")

    ownership: OwnershipConfig


def default_path() -> Path:
    """``OPPORTUNITIES_CONFIG`` or ``configs/opportunities.yml``."""
    return Path(os.getenv("OPPORTUNITIES_CONFIG", "configs/opportunities.yml"))


def load_opportunities_config(path: Optional[Path] = None) -> OpportunitiesConfig:
    """Load and validate the opportunities YAML."""
    path = Path(path or default_path())
    if not path.is_file():
        raise ConfigFileError(f"Opportunities configuration does not exist: {path}")
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise ConfigParseError(f"Invalid YAML in '{path}': {exc}") from exc
    if not isinstance(raw, dict):
        raise ConfigValidationError(f"'{path}' must contain a YAML mapping")
    try:
        return OpportunitiesConfig.model_validate(raw)
    except ValidationError as exc:
        raise ConfigValidationError(f"'{path}' failed schema validation: {exc}") from exc
