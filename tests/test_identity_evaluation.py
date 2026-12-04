"""Quality gate: identity resolution on the labelled test set.

The thresholds below are the floor for the reference configuration
``tests/fixtures/identity_golden/vendor.yml`` (the matching engine and rules).
A change that links a vendor to the wrong ERP supplier fails the build.
"""

from pathlib import Path

import pytest

from identity import load_identity_config
from identity.evaluation import (
    AUTO_CORRECT,
    AUTO_WRONG,
    REVIEW_NOT_IN_ERP,
    REVIEW_WITH_ANSWER,
    Report,
    evaluate,
    with_thresholds,
)

CONFIG = load_identity_config("vendor", Path(__file__).parent / "fixtures" / "identity_golden")


@pytest.fixture(scope="module")
def report() -> Report:
    return evaluate(CONFIG)


def _outcome(report: Report, vendor_id: str) -> str:
    return next(result.outcome for result in report.results if result.vendor_id == vendor_id)


def test_never_links_a_vendor_to_the_wrong_supplier(report) -> None:
    wrong = [(r.vendor_id, r.name, r.linked) for r in report.results if r.outcome == AUTO_WRONG]
    assert wrong == []
    assert report.auto_precision == 1.0


def test_finds_almost_every_vendor_that_exists_in_the_erp(report) -> None:
    # Linked automatically, or the right supplier is offered to the analyst.
    assert report.found_rate >= 0.95
    assert report.automation_rate >= 0.45


@pytest.mark.parametrize("vendor_id", ["V01", "V02", "V03", "V14", "V22"])
def test_cnpj_decides_even_against_names_and_formatting(report, vendor_id) -> None:
    # Formatting differences, a branch office with the head office's name, and
    # a CNPJ that contradicts the closest name all resolve to the right supplier.
    assert _outcome(report, vendor_id) == AUTO_CORRECT


@pytest.mark.parametrize("vendor_id", ["V04", "V13", "V17", "V23"])
def test_name_only_matches_go_to_an_analyst_with_the_answer(report, vendor_id) -> None:
    assert _outcome(report, vendor_id) == REVIEW_WITH_ANSWER


def test_same_name_different_company_is_never_linked(report) -> None:
    assert _outcome(report, "V31") == REVIEW_NOT_IN_ERP  # exact legal-name homonym, no CNPJ
    assert _outcome(report, "V05") != AUTO_WRONG          # same name, different CNPJ
    assert _outcome(report, "V27") != AUTO_WRONG


def test_the_cnpj_evidence_rule_is_what_prevents_homonym_links() -> None:
    # Documents why min_auto_evidence exists: without it the homonym is linked.
    without_rule = evaluate(with_thresholds(CONFIG, min_auto_evidence=0.0))
    assert [r.vendor_id for r in without_rule.results if r.outcome == AUTO_WRONG] == ["V31"]


def test_a_mistyped_cnpj_is_still_offered_for_review(report) -> None:
    # Invalid check digits make the CNPJ unknown (not "a different company"),
    # and the store name matches the ERP trade name.
    assert _outcome(report, "V30") == REVIEW_WITH_ANSWER


def test_store_names_are_compared_with_erp_trade_names(report) -> None:
    by_id = {result.vendor_id: result for result in report.results}
    for vendor_id, supplier in (("V21", "F-119"), ("V24", "F-122")):
        assert by_id[vendor_id].candidates[0] == (supplier, 100.0)


def test_production_customer_config_also_passes_the_gate() -> None:
    """configs/identity/vendor.yml: ERP customers (ftclcr00, CNPJ + name only)."""
    production = load_identity_config("vendor", Path(__file__).parents[1] / "configs" / "identity")
    assert production.target.key_columns == ["codigo", "tipo_cliente"]
    assert production.target.where == {"tipo_cliente": "C"}
    result = evaluate(production)
    assert result.wrong_links == 0 and result.found_rate >= 0.95
