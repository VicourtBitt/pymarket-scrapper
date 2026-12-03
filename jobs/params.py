"""Validated job parameters. Every choice offered in the interface comes from here."""

import os
import re
from pathlib import Path
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from models.config import MarketplaceConfig
from models.config_reader import ConfigReaderError

MODES = {
    "product": ("Products only", "Saves the products found by the search. Fastest."),
    "vendor": ("Products' vendors", "Opens each product to find and save its vendor (seller), without saving the products."),
    "all": ("Everything", "Products with their details and vendors, plus the products in each vendor's storefront. Slowest."),
}
SORT_LABELS = {
    "best_sellers": "Best sellers",
    "price_asc": "Lowest price",
    "price_desc": "Highest price",
    "reviews": "Best reviewed",
    "newest": "Newest",
    "relevance": "Relevance",
}
ENTITY_LABELS = {"vendor": "Vendors", "product": "Products"}


def marketplace_dir() -> Path:
    """Directory of the marketplace YAML files (``MARKETPLACE_CONFIG_DIR``)."""
    return Path(os.getenv("MARKETPLACE_CONFIG_DIR", "configs"))


def max_results() -> int:
    """Largest result count one run may request (``JOBS_MAX_RESULTS``, default 200)."""
    return int(os.getenv("JOBS_MAX_RESULTS", "200"))


def available_marketplaces(configs_dir: Optional[Path] = None) -> list[str]:
    """Marketplace keys that have a valid ``<key>.yml``."""
    directory = configs_dir or marketplace_dir()
    names = []
    for path in sorted(directory.glob("*.yml")):
        if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", path.stem):
            try:
                MarketplaceConfig.from_marketplace(path.stem, directory)
            except ConfigReaderError:
                continue
            names.append(path.stem)
    return names


def sort_options(marketplace: str, configs_dir: Optional[Path] = None) -> list[tuple[str, str]]:
    """``(key, label)`` for the sort orders configured for a marketplace."""
    config = MarketplaceConfig.from_marketplace(marketplace, configs_dir or marketplace_dir())
    values = config.query_parameters.sort_values.model_dump()
    return [(key, SORT_LABELS.get(key, key.replace("_", " ").capitalize()))
            for key, value in values.items() if value]


class ExtractionJobParams(BaseModel):
    """What an extraction job collects; mirrors the ``extract`` CLI options."""
    model_config = ConfigDict(extra="forbid")

    marketplace: str
    search: str = Field(min_length=1, max_length=200)
    mode: Literal["product", "vendor", "all"] = "product"
    limit: int = Field(default=50, ge=1)
    sort_strategy: Optional[str] = None
    title_contains: Optional[str] = Field(default=None, max_length=200)
    storefront_products: bool = False
    similar_products: bool = False  # "customers also viewed"; only with mode "all"

    @model_validator(mode="after")
    def _similar_needs_detail_pages(self) -> "ExtractionJobParams":
        if self.similar_products and self.mode != "all":
            raise ValueError("similar products are only collected with “Everything”")
        return self

    @field_validator("search", "title_contains", "sort_strategy", mode="before")
    @classmethod
    def _strip(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        value = " ".join(str(value).split())
        return value or None

    @field_validator("limit")
    @classmethod
    def _cap(cls, value: int) -> int:
        if value > max_results():
            raise ValueError(f"at most {max_results()} results per run")
        return value

    def check_choices(self, configs_dir: Optional[Path] = None) -> None:
        """Validate marketplace and sort against the YAML configuration."""
        if self.marketplace not in available_marketplaces(configs_dir):
            raise ValueError("Unknown marketplace")
        if self.sort_strategy and self.sort_strategy not in dict(sort_options(self.marketplace, configs_dir)):
            raise ValueError("This sort order is not available for the marketplace")

    def describe(self) -> str:
        """One plain-language line, e.g. ``“seeds”, everything, up to 50``."""
        parts = [f"“{self.search}”", MODES[self.mode][0].lower(), f"up to {self.limit}"]
        if self.sort_strategy:
            parts.append(SORT_LABELS.get(self.sort_strategy, self.sort_strategy).lower())
        if self.title_contains:
            parts.append(f"titles with “{self.title_contains}”")
        if self.storefront_products and self.mode == "vendor":
            parts.append("with storefront products")
        if self.similar_products:
            parts.append("with also-viewed products")
        return ", ".join(parts)


class IdentitySyncJobParams(BaseModel):
    """What an ERP-matching job resolves."""
    model_config = ConfigDict(extra="forbid")

    entity: Literal["vendor", "product"] = "vendor"
    marketplace: Optional[str] = None

    @field_validator("marketplace", mode="before")
    @classmethod
    def _blank(cls, value: Optional[str]) -> Optional[str]:
        return (value or "").strip() or None

    def check_choices(self, configs_dir: Optional[Path] = None) -> None:
        """Validate the marketplace against the YAML configuration."""
        if self.marketplace and self.marketplace not in available_marketplaces(configs_dir):
            raise ValueError("Unknown marketplace")

    def describe(self) -> str:
        """One plain-language line for the job list."""
        scope = self.marketplace or "all marketplaces"
        return f"ERP matching for {ENTITY_LABELS[self.entity].lower()} ({scope})"


def parse_params(kind: str, data: dict) -> "ExtractionJobParams | IdentitySyncJobParams":
    """Validate stored job parameters for ``kind``."""
    from models.jobs import JOB_EXTRACTION, JOB_IDENTITY_SYNC

    if kind == JOB_EXTRACTION:
        return ExtractionJobParams.model_validate(data)
    if kind == JOB_IDENTITY_SYNC:
        return IdentitySyncJobParams.model_validate(data)
    raise ValueError(f"Unknown job kind {kind!r}")
