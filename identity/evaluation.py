"""Measure identity-resolution quality against a labelled test set.

The test set (``tests/fixtures/identity_golden``) has an ERP supplier table and
scraped vendors whose correct ERP supplier is known. ``evaluate`` loads both
into throwaway SQLite databases (the ERP under an ``erp`` schema, so the real
``configs/identity/vendor.yml`` is used unchanged), runs the real sync and
classifies every outcome.
"""

import csv
import tempfile
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Optional

from sqlalchemy import Column, MetaData, String, Table, create_engine, event, insert, select
from sqlalchemy.orm import sessionmaker

from identity.config import IdentityConfig
from identity.source import ExternalSource
from identity.sync import IdentitySync
from models import Base, IdentityResolution, VendorRecord
from models.identity import LINKED, NO_MATCH, PENDING_REVIEW

GOLDEN_DIR = Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "identity_golden"
# The reference configuration the quality gate measures (see its header).
REFERENCE_CONFIG_DIR = GOLDEN_DIR
MARKETPLACE = "golden"

# Outcome classes
AUTO_CORRECT = "auto_correct"            # linked to the right supplier
AUTO_WRONG = "auto_wrong"                # linked to a wrong supplier (or one that should not match)
REVIEW_WITH_ANSWER = "review_with_answer"  # waiting for review; the right supplier is a candidate
REVIEW_WITHOUT_ANSWER = "review_without_answer"  # waiting for review; right supplier not offered
REVIEW_NOT_IN_ERP = "review_not_in_erp"  # not in the ERP, sent to review (analyst rejects)
MISSED = "missed"                        # in the ERP but recorded as no match
CORRECT_NO_MATCH = "correct_no_match"    # not in the ERP and recorded as no match


@dataclass
class CaseResult:
    """One scraped vendor: what was expected and what the sync did."""

    vendor_id: str
    name: str
    case: str
    expected: Optional[str]
    state: str
    linked: Optional[str]
    candidates: list[tuple[str, float]]
    outcome: str


@dataclass
class Report:
    """All case results plus the headline rates."""

    results: list[CaseResult] = field(default_factory=list)

    @property
    def counts(self) -> Counter:
        """Number of cases per outcome class."""
        return Counter(result.outcome for result in self.results)

    @property
    def in_erp(self) -> int:
        """Cases whose vendor exists in the ERP."""
        return sum(1 for result in self.results if result.expected)

    @property
    def wrong_links(self) -> int:
        """Automatic links to the wrong supplier (must be zero)."""
        return self.counts[AUTO_WRONG]

    @property
    def automation_rate(self) -> float:
        """Share of vendors that exist in the ERP and were linked automatically and correctly."""
        return self.counts[AUTO_CORRECT] / self.in_erp if self.in_erp else 0.0

    @property
    def found_rate(self) -> float:
        """Share of vendors in the ERP that were linked or whose answer was offered for review."""
        found = self.counts[AUTO_CORRECT] + self.counts[REVIEW_WITH_ANSWER]
        return found / self.in_erp if self.in_erp else 0.0

    @property
    def auto_precision(self) -> float:
        """Share of automatic links that are correct."""
        linked = self.counts[AUTO_CORRECT] + self.counts[AUTO_WRONG]
        return self.counts[AUTO_CORRECT] / linked if linked else 1.0


def _rows(path: Path) -> list[dict[str, str]]:
    with path.open(encoding="utf-8", newline="") as handle:
        return [{key: (value or "").strip() for key, value in row.items()} for row in csv.DictReader(handle)]


def _classify(expected: Optional[str], state: str, linked: Optional[str], keys: Iterable[str]) -> str:
    if state == LINKED:
        return AUTO_CORRECT if expected and linked == expected else AUTO_WRONG
    if state == PENDING_REVIEW:
        if not expected:
            return REVIEW_NOT_IN_ERP
        return REVIEW_WITH_ANSWER if expected in set(keys) else REVIEW_WITHOUT_ANSWER
    return MISSED if expected else CORRECT_NO_MATCH


def _filter_value(config: IdentityConfig, column: str) -> str:
    value = config.target.where.get(column, "")
    return str(value[0] if isinstance(value, list) else value)


def _erp_row(config: IdentityConfig, row: dict[str, str]) -> dict[str, Optional[str]]:
    """Lay a fixture supplier (keyed by our field names) out in the config's columns.

    The first key column takes the fixture key; other key columns and the
    ``where`` columns take the filter value, so the row passes the filter.
    """
    target = config.target
    values: dict[str, Optional[str]] = {column: _filter_value(config, column) or None for column in target.where}
    for index, column in enumerate(target.key_columns):
        values[column] = row["key"] if index == 0 else (_filter_value(config, column) or None)
    for field, column in target.fields.items():
        values[column] = row.get(field) or None
    return values


def _expected_key(config: IdentityConfig, key: str) -> str:
    """The external ID the config produces for fixture key ``key``."""
    target = config.target
    parts = [key] + [_filter_value(config, column) for column in target.key_columns[1:]]
    return target.key_separator.join(parts)


def evaluate(config: IdentityConfig, golden_dir: Path = GOLDEN_DIR) -> Report:
    """Run the real sync over the labelled test set and classify each vendor."""
    suppliers = _rows(golden_dir / "erp_suppliers.csv")
    vendors = _rows(golden_dir / "scraped_vendors.csv")
    with tempfile.TemporaryDirectory() as workdir:
        erp_file = Path(workdir) / "erp.db"
        erp_engine = create_engine(f"sqlite:///{Path(workdir) / 'external_main.db'}")

        @event.listens_for(erp_engine, "connect")
        def _attach(connection, _record):  # the ERP table lives in an "erp" schema
            connection.execute(f"ATTACH DATABASE '{erp_file}' AS erp")

        target = config.target
        columns = list(dict.fromkeys([*target.key_columns, *target.fields.values(), *target.where]))
        table = Table(target.table, MetaData(), *[Column(name, String) for name in columns],
                      schema=target.schema_)
        table.metadata.create_all(erp_engine)
        with erp_engine.begin() as connection:
            connection.execute(insert(table), [_erp_row(config, row) for row in suppliers])

        local_engine = create_engine(f"sqlite:///{Path(workdir) / 'local.db'}")
        Base.metadata.create_all(local_engine)
        factory = sessionmaker(bind=local_engine, expire_on_commit=False)
        with factory() as session:
            for row in vendors:
                seller_info = {}
                if row["trade_name"]:
                    seller_info["Nome Comercial:"] = row["trade_name"]
                if row["phone"]:
                    seller_info["Telefone:"] = row["phone"]
                session.add(VendorRecord(
                    marketplace=MARKETPLACE, vendor_id=row["vendor_id"], name=row["name"],
                    cnpj=row["cnpj"] or None, metadata_blob={"seller_info": seller_info},
                ))
            session.commit()

        source = ExternalSource(config, erp_engine)
        try:
            IdentitySync(factory, config, source).run(marketplace=MARKETPLACE)
        finally:
            source.close()

        report = Report()
        with factory() as session:
            resolutions = {
                r.local_id: r for r in session.scalars(
                    select(IdentityResolution).where(IdentityResolution.marketplace == MARKETPLACE)
                )
            }
            for row in vendors:
                resolution = resolutions[row["vendor_id"]]
                candidates = [(c.external_key, float(c.score)) for c in resolution.candidates]
                expected = _expected_key(config, row["expected"]) if row["expected"] else None
                report.results.append(CaseResult(
                    vendor_id=row["vendor_id"], name=row["name"], case=row["case"], expected=expected,
                    state=resolution.state, linked=resolution.external_key, candidates=candidates,
                    outcome=_classify(expected, resolution.state, resolution.external_key,
                                      [key for key, _ in candidates]),
                ))
        local_engine.dispose()
        erp_engine.dispose()
    return report


def with_thresholds(config: IdentityConfig, **thresholds: float) -> IdentityConfig:
    """A copy of ``config`` with some thresholds replaced (for sweeps)."""
    data = config.model_dump(by_alias=True)
    data["thresholds"].update(thresholds)
    return IdentityConfig.model_validate(data)


