from pathlib import Path

import pytest

from models.config_reader import (
    ConfigFileError,
    ConfigParseError,
    ConfigValidationError,
    MarketplaceConfigReader,
    MarketplaceConfigFactory,
)


VALID_CONFIG = """
query_parameters:
  search_key: q
  sort_key: sort
  sort_values:
    best_sellers: best
search_page:
  product_card: ".product"
  sponsored_ad_tag: ".sponsored"
  title: ".title"
  url: "a"
  price: ".price"
  id_attribute: "data-id"
  next_page_button: ".next"
vendor_page:
  name: ".vendor-name"
"""


def write_config(tmp_path: Path, content: str) -> Path:
    path = tmp_path / "marketplace.yaml"
    path.write_text(content, encoding="utf-8")
    return path


def test_reads_valid_yaml(tmp_path: Path) -> None:
    config = MarketplaceConfigReader(write_config(tmp_path, VALID_CONFIG)).read()

    assert config.query_parameters.search_key == "q"
    assert config.search_page.product_card == ".product"
    assert config.vendor_page.name == ".vendor-name"


def test_missing_path_raises_config_file_error(tmp_path: Path) -> None:
    with pytest.raises(ConfigFileError, match="does not exist"):
        MarketplaceConfigReader(tmp_path / "missing.yaml").read()


def test_directory_path_raises_config_file_error(tmp_path: Path) -> None:
    with pytest.raises(ConfigFileError, match="not a file"):
        MarketplaceConfigReader(tmp_path).read()


def test_malformed_yaml_raises_config_parse_error(tmp_path: Path) -> None:
    path = write_config(tmp_path, "query_parameters: [")

    with pytest.raises(ConfigParseError, match="Invalid YAML"):
        MarketplaceConfigReader(path).read()


def test_schema_failure_raises_config_validation_error(tmp_path: Path) -> None:
    path = write_config(
        tmp_path,
        """
query_parameters:
  search_key: q
""",
    )

    with pytest.raises(ConfigValidationError, match="schema validation"):
        MarketplaceConfigReader(path).read()


def test_loads_marketplace_by_key_from_yml_directory(tmp_path: Path) -> None:
    (tmp_path / "amazon.yml").write_text(VALID_CONFIG, encoding="utf-8")

    config = MarketplaceConfigFactory.from_marketplace("amazon", tmp_path)

    assert config.query_parameters.search_key == "q"


def test_marketplace_loader_requires_canonical_yml_file(tmp_path: Path) -> None:
    (tmp_path / "amazon.yaml").write_text(VALID_CONFIG, encoding="utf-8")

    with pytest.raises(ConfigFileError, match="does not exist"):
        MarketplaceConfigFactory.from_marketplace("amazon", tmp_path)


@pytest.mark.parametrize("marketplace", ["../amazon", "amazon/secret", "", "a.b"])
def test_marketplace_loader_rejects_path_traversal_or_unsafe_keys(
    tmp_path: Path, marketplace: str
) -> None:
    with pytest.raises(ConfigFileError, match="Invalid marketplace key"):
        MarketplaceConfigFactory.from_marketplace(marketplace, tmp_path)


def test_marketplace_loader_rejects_config_symlink_outside_root(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "amazon.yml").write_text(VALID_CONFIG, encoding="utf-8")
    link = tmp_path / "configs"
    link.mkdir()
    try:
        (link / "amazon.yml").symlink_to(outside / "amazon.yml")
    except OSError:
        pytest.skip("symbolic links are not supported on this platform")

    with pytest.raises(ConfigFileError, match="inside the configured directory"):
        MarketplaceConfigFactory.from_marketplace("amazon", link)


def test_amazon_config_exposes_detail_and_vendor_selectors() -> None:
    config = MarketplaceConfigFactory.from_marketplace("amazon", Path("configs"))

    assert config.product_page is not None
    assert config.product_page.title == "#productTitle"
    # Prices come from the buy box only, never from struck-through list prices.
    page = config.product_page
    assert page.price.startswith("#corePriceDisplay_desktop_feature_div") and ".a-offscreen" in page.price
    for selector in (page.price, page.price_whole, page.price_fraction, config.search_page.price):
        assert all(":not(.a-text-price)" in part for part in selector.split(",") if "a-price" in part)
    # data-csa-c-asin is the PRODUCT's ASIN: it must never be read as a seller ID.
    assert config.product_page.merchant_vendor_id is None
    seller_links = [part.strip() for part in page.merchant_vendor_link.split(",")]
    assert seller_links[0] == "a#sellerProfileTriggerId"
    assert all("seller=" in part for part in seller_links[1:])
    assert page.sold_by and "vendido por amazon" in page.marketplace_seller_patterns
    assert config.product_page.details_row == ".prodDetTable tr"
    assert config.product_page.details_cell == ".prodDetTable tr td"
    assert config.product_page.description == "#productDescription"

    assert (
        config.vendor_page.storefront_href
        == "#seller-info-storefront-link a, #seller_info_storefront_link a"
    )
    assert (
        config.vendor_page.seller_info_row
        == "#page-section-detail-seller-info .a-box-inner > div.a-row.a-spacing-none"
    )
    assert config.vendor_page.seller_info_key == "span.a-text-bold"
    assert config.vendor_page.seller_info_value == "span:not(.a-text-bold)"

    assert config.vendor_catalog_page is not None
    assert (
        config.vendor_catalog_page.product_card
        == 'div[role="list_item"][data-asin]'
    )
    assert config.vendor_catalog_page.product_id_attribute == "data-asin"


def test_repository_amazon_config_declares_locale_browser_and_crawlers() -> None:
    from pathlib import Path

    from crawlers import AmazonCrawler, AmazonVendorCrawler, crawler_classes
    from include import LocalizedSanitization
    from models.config import MarketplaceConfig

    config = MarketplaceConfig.from_marketplace("amazon", Path(__file__).parents[1] / "configs")

    assert config.locale.decimal_separator == ","
    options = config.browser.context_options()
    assert (options["locale"], options["timezone_id"]) == ("pt-BR", "America/Sao_Paulo")
    assert "user_agent" not in options  # no stale fixed agent (bot fingerprint)
    assert config.network.max_attempts >= 2 and config.network.block_detection.enabled
    assert config.network.min_delay_seconds > 0
    assert LocalizedSanitization.from_locale(config.locale).parse_price("R$ 1.234,50") == 1234.5
    assert crawler_classes(config, "amazon") == (AmazonCrawler, AmazonVendorCrawler)


def test_unknown_marketplace_family_is_rejected() -> None:
    import pytest

    from crawlers import crawler_classes
    from models.config import MarketplaceConfig

    config = MarketplaceConfig.model_construct(marketplace="unknown")
    with pytest.raises(ValueError, match="No crawler registered"):
        crawler_classes(config, "unknown")
