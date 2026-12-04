"""Declarative identity-resolution configuration (``configs/identity/<entity>.yml``)."""

import hashlib
import re
from pathlib import Path
from typing import Literal, Optional, Union

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from models.config_reader import ConfigFileError, ConfigParseError, ConfigValidationError

Entity = Literal["vendor", "product"]
NormalizerName = Literal["none", "digits", "casefold", "casefold_unaccent", "cnpj", "phone"]


class TargetTable(BaseModel):
    """The external table and how its columns map to local field names."""

    model_config = ConfigDict(extra="forbid")

    schema_: Optional[str] = Field(default=None, alias="schema")
    table: str
    # One column, or several forming a composite key (e.g. [party_code, party_type]);
    # their trimmed values are joined with key_separator into the external ID.
    key: Union[str, list[str]] = Field(description="External key column(s); stored as the local external ID")
    key_separator: str = ""
    fields: dict[str, str] = Field(description="local field name -> external column")
    # Fixed conditions on every query, e.g. {party_type: C} to read only
    # customers from a table that also holds suppliers. A list means "one of".
    where: dict[str, Union[str, int, float, bool, list[Union[str, int, float, bool]]]] = Field(
        default_factory=dict
    )

    @property
    def key_columns(self) -> list[str]:
        return [self.key] if isinstance(self.key, str) else list(self.key)

    @model_validator(mode="after")
    def _key_present(self) -> "TargetTable":
        if not self.key_columns or any(not column for column in self.key_columns):
            raise ValueError("target.key needs at least one column")
        return self


class NarrowingStep(BaseModel):
    """One shortlist query. Steps run in order until ``max_candidates`` is reached."""

    model_config = ConfigDict(extra="forbid")

    strategy: Literal["exact", "prefix", "tokens", "pg_trgm"]
    field: str
    normalize: NormalizerName = "none"
    # exact: alternative stored formats to query (e.g. raw and formatted CNPJ)
    variants: list[Literal["raw", "normalized", "formatted_cnpj"]] = Field(
        default_factory=lambda: ["normalized"]
    )
    length: int = Field(default=6, ge=1)            # prefix
    min_token_length: int = Field(default=4, ge=1)  # tokens
    max_tokens: int = Field(default=3, ge=1)        # tokens
    threshold: float = Field(default=0.3, gt=0, le=1)  # pg_trgm similarity
    # Also search these mapped fields' columns with the same value (e.g. a store
    # name against the ERP trade name).
    also_against: list[str] = Field(default_factory=list)


class Signal(BaseModel):
    """How one field contributes to the score."""

    model_config = ConfigDict(extra="forbid")

    comparer: Literal["exact", "fuzzy_name", "fuzzy_token_set", "numeric_proximity"]
    normalize: NormalizerName = "none"
    weight: float = Field(gt=0)
    decisive: bool = False
    tolerance: float = Field(default=0.1, gt=0)  # numeric_proximity: relative tolerance
    # Also compare the local value with these external fields; the best match counts.
    also_against: list[str] = Field(default_factory=list)


class Thresholds(BaseModel):
    """Score thresholds for the decision policy (percentages and evidence share)."""
    model_config = ConfigDict(extra="forbid")

    auto_accept: float = Field(default=95, ge=0, le=100)
    review_floor: float = Field(default=60, ge=0, le=100)
    ambiguity_margin: float = Field(default=10, ge=0, le=100)
    # Share of the total signal weight that must be present on both sides for
    # an automatic link: a name-only match must never link by itself.
    min_auto_evidence: float = Field(default=0.5, ge=0, le=1)

    @model_validator(mode="after")
    def _ordered(self) -> "Thresholds":
        if self.review_floor > self.auto_accept:
            raise ValueError("review_floor must not exceed auto_accept")
        return self


class IdentityConfig(BaseModel):
    """Complete configuration for resolving one entity."""

    model_config = ConfigDict(extra="forbid")

    entity: Entity
    connection_env: str = "EXTERNAL_DATABASE_URL"
    target: TargetTable
    narrowing: list[NarrowingStep] = Field(min_length=1)
    signals: dict[str, Signal] = Field(min_length=1)
    thresholds: Thresholds = Field(default_factory=Thresholds)
    max_candidates: int = Field(default=5, ge=1, le=50)

    @model_validator(mode="after")
    def _fields_are_mapped(self) -> "IdentityConfig":
        mapped = set(self.target.fields)
        extra = [field for step in self.narrowing for field in step.also_against]
        extra += [field for signal in self.signals.values() for field in signal.also_against]
        for name in [step.field for step in self.narrowing] + list(self.signals) + extra:
            if name not in mapped:
                raise ValueError(f"field {name!r} is used but not mapped in target.fields")
        return self

    def config_hash(self) -> str:
        """Hash of the configuration, stored with each sync run."""
        return hashlib.sha256(self.model_dump_json(by_alias=True).encode("utf-8")).hexdigest()


def load_identity_config(entity: str, configs_dir: Path) -> IdentityConfig:
    """Load ``<configs_dir>/<entity>.yml`` safely (same rules as marketplace configs)."""
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", entity or ""):
        raise ConfigFileError("Invalid identity entity key")
    root = Path(configs_dir).expanduser().resolve()
    path = (root / f"{entity}.yml").resolve()
    try:
        path.relative_to(root)
    except ValueError as exc:
        raise ConfigFileError("Identity configuration must be inside the configured directory") from exc
    if not path.is_file():
        raise ConfigFileError(f"Identity configuration does not exist: {path}")
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise ConfigParseError(f"Invalid YAML in identity configuration '{path}': {exc}") from exc
    if not isinstance(raw, dict):
        raise ConfigValidationError(f"Identity configuration '{path}' must contain a YAML mapping")
    try:
        config = IdentityConfig.model_validate(raw)
    except ValidationError as exc:
        raise ConfigValidationError(
            f"Identity configuration '{path}' failed schema validation: {exc}"
        ) from exc
    if config.entity != entity:
        raise ConfigValidationError(
            f"Identity configuration '{path}' declares entity {config.entity!r}, expected {entity!r}"
        )
    return config
