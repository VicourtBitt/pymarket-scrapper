from pydantic import BaseModel, ConfigDict, Field, model_validator
from pathlib import Path
from typing import Optional

class SortValues(BaseModel):
    # Allow extra fields in case other marketplaces have different sorting concepts
    model_config = ConfigDict(extra='allow')
    
    best_sellers: Optional[str] = None
    price_asc: Optional[str] = None
    price_desc: Optional[str] = None
    reviews: Optional[str] = None
    newest: Optional[str] = None
    relevance: Optional[str] = None

class QueryParameters(BaseModel):
    model_config = ConfigDict(extra='allow')
    search_key: str
    sort_key: str
    sort_values: SortValues


class ProductFilter(BaseModel):
    """Validated product-job filter; intentionally not an arbitrary SQL fragment."""

    title_contains: Optional[str] = None

    def matches(self, title: Optional[str]) -> bool:
        """Return whether a product title satisfies this configured filter."""
        if self.title_contains is None:
            return True
        if title is None:
            return False
        return self.title_contains.casefold() in title.casefold()

    def as_sql(self) -> tuple[str, list[str]]:
        """Return a parameterized clause matching ``matches()`` semantics.

        ``%``, ``_`` and ``\\`` in the value are escaped so they match
        literally, as in the in-memory filter.
        """
        if self.title_contains is None:
            return "TRUE", []
        escaped = (
            self.title_contains.replace("\\", "\\\\")
            .replace("%", "\\%")
            .replace("_", "\\_")
        )
        return "title ILIKE ? ESCAPE '\\'", [f"%{escaped}%"]

class SearchPageSelectors(BaseModel):
    model_config = ConfigDict(extra='allow')
    product_card: str
    sponsored_ad_tag: str
    title: str
    url: str
    price: str
    id_attribute: str
    next_page_button: str
    vendor_url: Optional[str] = None

class VendorPageSelectors(BaseModel):
    model_config = ConfigDict(extra='allow')
    name: Optional[str] = None
    rating: Optional[str] = None
    contact_info: Optional[str] = None
    # Regular expressions scanned over the seller-information rows and the
    # contact block, e.g. {"phones": "...", "emails": "..."}.
    contact_patterns: dict[str, str] = Field(default_factory=dict)
    storefront_href: Optional[str] = None
    seller_info_row: Optional[str] = None
    seller_info_key: Optional[str] = None
    seller_info_value: Optional[str] = None


class ProductPageSelectors(BaseModel):
    """Optional selectors used when a product detail page is configured."""

    model_config = ConfigDict(extra="allow")

    title: Optional[str] = None
    price: Optional[str] = None
    price_whole: Optional[str] = None
    price_decimal: Optional[str] = None
    price_fraction: Optional[str] = None
    # Element and attribute holding the SELLER ID directly (only if a layout has
    # one; never a product-ID attribute such as Amazon's data-csa-c-asin).
    merchant_vendor_id: Optional[str] = None
    merchant_vendor_id_attribute: Optional[str] = None
    # Seller links; alternatives are tried in order and the first link whose
    # URL carries a seller ID wins.
    merchant_vendor_link: Optional[str] = None
    # The "sold by / shipped by" block, read to explain a missing vendor.
    sold_by: Optional[str] = None
    # Patterns (on the unaccented, lower-case sold-by text) meaning the
    # marketplace itself is the seller, e.g. "vendido por amazon".
    marketplace_seller_patterns: list[str] = Field(default_factory=list)
    details_row: Optional[str] = None
    details_cell: Optional[str] = None
    description: Optional[str] = None
    features: Optional[str] = None
    reviews: Optional["ReviewPageSelectors"] = None
    # Recommendation carousels by relation type (e.g. "also_viewed").
    related: dict[str, "RelatedCarouselSelectors"] = Field(default_factory=dict)


class RelatedCarouselSelectors(BaseModel):
    """One recommendation carousel on a product page.

    Playwright selectors may use ``:has-text()`` to find a carousel by its
    heading. Cards matching ``sponsored`` (ads) are skipped.
    """

    model_config = ConfigDict(extra="forbid")

    container: str
    card: str
    id_attribute: str = "data-asin"
    title: Optional[str] = None
    url: Optional[str] = None
    price: Optional[str] = None
    sponsored: Optional[str] = None
    max_items: int = Field(default=20, ge=1, le=100)


class ReviewPageSelectors(BaseModel):
    """Optional selectors for the review section of a product page."""

    model_config = ConfigDict(extra="allow")

    review_card: Optional[str] = None
    title: Optional[str] = None
    rating: Optional[str] = None
    text: Optional[str] = None


class VendorCatalogPageSelectors(BaseModel):
    """Optional selectors used when crawling a vendor's product catalog."""

    model_config = ConfigDict(extra="allow")

    product_card: Optional[str] = None
    product_id_attribute: Optional[str] = None
    # Defaults to search_page.next_page_button (storefronts are search pages on Amazon).
    next_page_button: Optional[str] = None
    max_pages: int = Field(default=20, ge=1, le=200)


class LocaleSettings(BaseModel):
    """Number and currency conventions used by ``LocalizedSanitization``."""

    decimal_separator: str = "."
    thousands_separator: str = ","
    currency_fallback: str = ""
    # Country calling code used to store national phone numbers in E.164 (e.g. "55").
    phone_country_code: Optional[str] = None


class BrowserSettings(BaseModel):
    """Playwright browser-context settings for one marketplace."""

    user_agent: Optional[str] = None
    # Optional pool; each new browser context (start, proxy rotation) takes the next one.
    user_agents: list[str] = Field(default_factory=list)
    viewport_width: int = 1280
    viewport_height: int = 720
    locale: Optional[str] = None
    timezone_id: Optional[str] = None

    def context_options(self, user_agent: Optional[str] = None) -> dict:
        """Keyword arguments for ``Browser.new_context``."""
        options: dict = {
            "viewport": {"width": self.viewport_width, "height": self.viewport_height}
        }
        agent = user_agent or self.user_agent
        if agent:
            options["user_agent"] = agent
        if self.locale:
            options["locale"] = self.locale
        if self.timezone_id:
            options["timezone_id"] = self.timezone_id
        return options


class BlockDetection(BaseModel):
    """How to recognize a robot check or block page (any match counts)."""

    model_config = ConfigDict(extra="forbid")

    url_contains: list[str] = Field(default_factory=list)
    title_contains: list[str] = Field(default_factory=list)
    text_contains: list[str] = Field(default_factory=list)
    selectors: list[str] = Field(default_factory=list)

    @property
    def enabled(self) -> bool:
        return bool(self.url_contains or self.title_contains or self.text_contains or self.selectors)


class NetworkSettings(BaseModel):
    """Politeness and resilience for page loads (anti-block layer).

    Proxy addresses are secrets and come from the ``SCRAPER_PROXIES``
    environment variable, never from YAML.
    """

    model_config = ConfigDict(extra="forbid")

    max_attempts: int = Field(default=3, ge=1, le=10)
    backoff_seconds: float = Field(default=2.0, ge=0)
    backoff_max_seconds: float = Field(default=60.0, ge=0)
    min_delay_seconds: float = Field(default=0.0, ge=0)
    max_delay_seconds: float = Field(default=0.0, ge=0)
    navigation_timeout_seconds: float = Field(default=30.0, gt=0)
    rotate_proxy_on_block: bool = True
    stealth: bool = True
    block_detection: BlockDetection = Field(default_factory=BlockDetection)

    @model_validator(mode="after")
    def _ordered(self) -> "NetworkSettings":
        if self.max_delay_seconds < self.min_delay_seconds:
            raise ValueError("max_delay_seconds must not be below min_delay_seconds")
        return self


class MarketplaceConfig(BaseModel):
    """
    The master configuration model for any marketplace.
    Validates the JSON configuration file perfectly.
    """
    # These fields have defaults so existing configuration files remain valid.
    marketplace: Optional[str] = None
    base_url: Optional[str] = None
    query_parameters: QueryParameters
    search_page: SearchPageSelectors
    vendor_page: VendorPageSelectors
    product_page: Optional[ProductPageSelectors] = None
    vendor_catalog_page: Optional[VendorCatalogPageSelectors] = None
    locale: LocaleSettings = Field(default_factory=LocaleSettings)
    browser: BrowserSettings = Field(default_factory=BrowserSettings)
    network: NetworkSettings = Field(default_factory=NetworkSettings)

    @classmethod
    def from_marketplace(
        cls, marketplace: str, configs_dir: Path
    ) -> "MarketplaceConfig":
        """Load ``<marketplace>.yml`` from an explicitly supplied directory."""
        from models.config_reader import MarketplaceConfigFactory

        return MarketplaceConfigFactory.from_marketplace(
            marketplace=marketplace, configs_dir=configs_dir
        )