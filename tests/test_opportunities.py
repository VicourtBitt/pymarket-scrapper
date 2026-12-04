"""Sale opportunities, stage 1: recognizing our products."""

from pathlib import Path

import pytest

from models.config_reader import ConfigValidationError
from opportunities import OwnershipRules, load_opportunities_config
from opportunities.config import OwnershipConfig

RULES = OwnershipRules(load_opportunities_config(Path(__file__).parents[1] / "configs" / "opportunities.yml").ownership)


@pytest.mark.parametrize("title, ours", [
    ("Sementes ISLA Tomate Cereja", True),
    ("Sementes Isla® Rúcula Cultivada", True),
    ("Kit Pratipak Alface", True),
    ("Pratipelet Cenoura Brasília", True),
    ("Sementes Super Tomate", True),
    ("Semente Multi Flores Sortidas", True),
    ("Sementes Pro Pimentão", True),
    ("Sementes de Alface Feltrin", False),
    ("Adubo Profissional 1kg", False),      # "pro" only as a whole word
    ("Supermercado de Sementes", False),    # "super" only as a whole word
    ("Vaso Multiuso", False),
    (None, False),
])
def test_title_rules(title, ours) -> None:
    assert RULES.classify(title).is_ours is ours


def test_reason_names_the_matching_word_and_overrides_win() -> None:
    assert RULES.classify("Sementes ISLA Alface").reason == "brand “isla” in the title"
    assert RULES.classify("Pratipak Couve").reason == "product line “pratipak” in the title"
    override = RULES.classify("Sementes ISLA Alface", override=False, override_by="ana")
    assert (override.is_ours, override.source, override.reason) == (False, "override", "marked as a competitor by ana")
    assert RULES.classify("Feltrin Alface", override=True).is_ours is True


def test_invalid_patterns_are_rejected(tmp_path) -> None:
    with pytest.raises(ValueError, match="invalid pattern"):
        OwnershipConfig(brand_patterns=["(unclosed"])
    bad = tmp_path / "opportunities.yml"
    bad.write_text("ownership:\n  brand_patterns: []\n", encoding="utf-8")
    with pytest.raises(ConfigValidationError):
        load_opportunities_config(bad)


# -------------------------------------------------------------- web pages
from test_data_views import client  # noqa: E402,F401  (fixture)


def test_products_table_shows_ours_and_competitor(client) -> None:  # noqa: F811
    page = client.get("/data/products").get_data(as_text=True)
    assert page.count('class="badge competitor"') == 3  # no fixture title is ours


def test_marking_ownership_overrides_the_rules_and_can_be_undone(client) -> None:  # noqa: F811
    product = "/data/products/amazon/A1"
    assert "no brand or product line of ours" in client.get(product).get_data(as_text=True)

    page = client.post(f"{product}/ownership", data={"ownership": "ours"}, follow_redirects=True).get_data(as_text=True)
    assert "Marked as ours." in page and "marked as ours by ana" in page and "Use the title rules" in page

    page = client.post(f"{product}/ownership", data={"ownership": "rules"}, follow_redirects=True).get_data(as_text=True)
    assert "Back to the title rules." in page and "no brand or product line of ours" in page
    assert client.post(f"{product}/ownership", data={"ownership": "maybe"}).status_code == 400
    assert client.post("/data/products/amazon/NOPE/ownership", data={"ownership": "ours"}).status_code == 404


def test_ownership_changes_need_sign_in(client) -> None:  # noqa: F811
    client.post("/logout")
    assert client.post("/data/products/amazon/A1/ownership", data={"ownership": "ours"}).status_code == 302
