"""Configuration-driven Amazon product crawler (search and detail pages)."""

import re
from typing import Any, AsyncIterator, Optional
from urllib.parse import urlencode, urljoin

from playwright.async_api import Page

from crawlers.base import BaseCrawler
from identity.normalize import casefold_unaccent
from include import LocalizedSanitization
from models import ProductItem
from models.config import MarketplaceConfig


class AmazonCrawler(BaseCrawler):
    """Extract configured Amazon search results and product detail pages.

    Vendor profiles and storefront catalogs are handled by
    ``crawlers.amazon_vendor.AmazonVendorCrawler``.
    """

    def __init__(self, page: Page, sanitizer: LocalizedSanitization, config: MarketplaceConfig) -> None:
        super().__init__(page, sanitizer, config, "pymarket_scrapper.crawlers.amazon")

    def _normalize_product_url(self, product_url: str) -> str:
        """Return an absolute product URL using the configured base URL."""
        if not self.config.base_url:
            raise ValueError("Amazon marketplace configuration must define base_url")
        return urljoin(self.config.base_url, product_url)

    async def extract_product_info(self, product_url: str, related: bool = False) -> dict[str, Any]:
        """Extract configured product details from an Amazon product page.

        Args:
            product_url: Relative or absolute product URL.

        Returns:
            Raw detail fields normalized for the workflow, including price,
            vendor, description, features, and reviews.

        Raises:
            ValueError: If ``product_page`` is absent from the configuration.
        """
        selectors = self.config.product_page
        if selectors is None:
            raise ValueError("Amazon marketplace configuration must define product_page")

        normalized_product_url = self._normalize_product_url(product_url)
        self.logger.info("product detail starts url=%s", normalized_product_url)
        await self._navigate(normalized_product_url)
        title = await self._optional_text(selectors.title)
        price_text = await self._price_text(selectors)
        vendor_id, vendor_url, vendor_lookup = await self._find_seller(selectors, normalized_product_url)

        details: dict[str, str] = {}
        if selectors.details_row:
            rows = await self.page.locator(selectors.details_row).all()
            for row in rows:
                cells = await row.locator(selectors.details_cell or "td").all()
                if len(cells) >= 2:
                    key = (await cells[0].inner_text()).strip()
                    value = (await cells[1].inner_text()).strip()
                    if key:
                        details[key] = value

        description = await self._optional_html_text(selectors.description)
        features = await self._all_text(selectors.features)
        reviews = await self._extract_reviews(selectors.reviews)
        price = self.sanitizer.try_parse_price(price_text)
        result = {
            "url": normalized_product_url,
            "title": title,
            # None (not 0) when unreadable, so it never overwrites the search price.
            "price": price,
            # Likewise, no price on the page means no currency to report.
            "currency": (
                self.sanitizer.extract_currency_symbol(price_text)
                or self.sanitizer.default_currency_fallback
            ) if price is not None else None,
            "vendor_id": vendor_id,
            "vendor_url": vendor_url,
            "vendor_lookup": vendor_lookup,
            "details": details,
            "description": description,
            "features": features,
            "reviews": reviews,
            "related": await self._extract_related(selectors) if related else [],
        }
        self.logger.info(
            "product detail completes url=%s vendor_id_present=%s vendor_url_present=%s",
            normalized_product_url,
            bool(vendor_id),
            bool(vendor_url),
        )
        self.logger.info(
            "extracted vendor fields vendor_id=%s vendor_url=%s",
            vendor_id,
            vendor_url,
        )
        return result

    async def _extract_reviews(self, selectors: object) -> list[dict[str, str]]:
        if selectors is None or not getattr(selectors, "review_card", None):
            return []
        reviews = []
        for card in await self.page.locator(selectors.review_card).all():
            review: dict[str, str] = {}
            for field in ("title", "rating", "text"):
                value = await self._optional_text_from(card, getattr(selectors, field, None))
                if value:
                    review[field] = value
            if review:
                reviews.append(review)
        return reviews

    async def _price_text(self, selectors: object) -> str:
        """The product page's current price as text, e.g. ``R$ 39,90``.

        The complete price (``price``, e.g. Amazon's screen-reader text) is
        preferred. Otherwise the visible parts are combined: Amazon nests the
        decimal separator inside the whole part (``39<span>,</span>``), so the
        separator is never read from the page; the whole part's digits and
        thousands separators are kept and the locale's decimal separator is
        inserted before the fraction.
        """
        full = await self._optional_text(getattr(selectors, "price", None))
        if full and re.search(r"\d", full):
            return full
        whole = await self._optional_text(getattr(selectors, "price_whole", None))
        if not whole:
            return full or ""
        decimal = self.sanitizer.decimal_separator
        whole = re.sub(r"[^\d" + re.escape(self.sanitizer.thousands_separator) + r"]", "", whole)
        whole = whole.rstrip(self.sanitizer.thousands_separator)
        fraction = re.sub(r"\D", "", await self._optional_text(getattr(selectors, "price_fraction", None)) or "")
        return f"{whole}{decimal}{fraction}" if fraction else whole

    async def _find_seller(self, selectors: Any, page_url: str) -> tuple[Optional[str], Optional[str], dict[str, Any]]:
        """The seller's ID and page, plus how the lookup went (for diagnostics).

        Each ``merchant_vendor_link`` alternative is tried in order, and every
        matching link is checked: the first whose URL carries a seller ID
        wins. ``vendor_lookup["status"]`` is ``found``, ``sold_by_marketplace``
        (the marketplace itself sells it, so there is no seller link),
        ``link_without_seller_id`` or ``no_seller_link``.
        """
        tried: list[str] = []
        first_link: Optional[str] = None
        for selector in self._selector_alternatives(selectors.merchant_vendor_link):
            tried.append(selector)
            try:
                links = await self.page.locator(selector).all()
            except Exception as exc:
                self.logger.warning("seller selector failed %s: %s", selector, exc)
                continue
            for link in links[:10]:
                href = await link.get_attribute("href")
                if not href:
                    continue
                url = urljoin(page_url, href)
                if not self._is_navigable_http_url(url):
                    continue
                seller_id = self.extract_vendor_id(url)
                if seller_id:
                    return seller_id, url, {"status": "found", "vendor_id": seller_id, "selector": selector}
                first_link = first_link or url

        if selectors.merchant_vendor_id and selectors.merchant_vendor_id_attribute:
            holder = self.page.locator(selectors.merchant_vendor_id).first
            if await holder.count() > 0:
                seller_id = await holder.get_attribute(selectors.merchant_vendor_id_attribute)
                if seller_id:
                    return seller_id, first_link, {"status": "found", "vendor_id": seller_id,
                                                   "selector": selectors.merchant_vendor_id}

        sold_by = await self._optional_text(getattr(selectors, "sold_by", None))
        sold_by_text = " ".join(sold_by.split())[:300] if sold_by else None
        normalized = casefold_unaccent(sold_by_text) or ""
        if any(re.search(pattern, normalized) for pattern in getattr(selectors, "marketplace_seller_patterns", [])):
            status = "sold_by_marketplace"
        elif first_link:
            status = "link_without_seller_id"
        else:
            status = "no_seller_link"
        lookup = {"status": status, "sold_by_text": sold_by_text, "tried": tried}
        if first_link:
            lookup["link"] = first_link
        self.logger.info("no seller ID on %s: %s (sold by: %s)", page_url, status, sold_by_text or "-")
        return None, None, lookup

    async def _scroll_page(self, steps: int = 8) -> None:
        """Scroll down in steps so lazily loaded carousels render."""
        if not hasattr(self.page, "evaluate"):
            return
        for _ in range(steps):
            await self.page.evaluate("window.scrollBy(0, Math.max(window.innerHeight, 800))")
            await self.page.wait_for_timeout(250)

    async def _extract_related(self, selectors: Any) -> list[dict[str, Any]]:
        """Read every configured recommendation carousel, skipping ads."""
        carousels = getattr(selectors, "related", None) or {}
        if not carousels:
            return []
        await self._scroll_page()
        items: list[dict[str, Any]] = []
        for relation, carousel in carousels.items():
            container = self.page.locator(carousel.container).first
            try:
                if await container.count() == 0:
                    self.logger.info("related carousel %s not found", relation)
                    continue
                cards = await container.locator(carousel.card).all()
            except Exception as exc:  # a stale selector must not lose the product
                self.logger.warning("related carousel %s unreadable: %s", relation, exc)
                continue
            position = skipped = 0
            for card in cards:
                if position >= carousel.max_items:
                    break
                if carousel.sponsored and await card.locator(carousel.sponsored).count() > 0:
                    skipped += 1
                    continue
                product_id = await card.get_attribute(carousel.id_attribute)
                if not product_id:
                    # The ID often sits on an inner element of the card.
                    inner = card.locator(f"[{carousel.id_attribute}]").first
                    product_id = await inner.get_attribute(carousel.id_attribute) if await inner.count() else None
                if not product_id or any(i["product_id"] == product_id and i["relation"] == relation for i in items):
                    continue
                position += 1
                href = await self._optional_attribute_from(card, carousel.url, "href")
                price_text = await self._optional_text_from(card, carousel.price) or ""
                items.append({
                    "relation": relation,
                    "product_id": product_id,
                    "position": position,
                    "title": await self._optional_text_from(card, carousel.title),
                    "url": self._normalize_product_url(href) if href else None,
                    "price": self.sanitizer.parse_price(price_text) if price_text else None,
                    "currency": (self.sanitizer.extract_currency_symbol(price_text)
                                 or self.sanitizer.default_currency_fallback) if price_text else None,
                })
            self.logger.info("related carousel %s items=%d sponsored_skipped=%d", relation, position, skipped)
        return items

    async def extract_search_items(
        self, search_term: str, limit: int = 50,
        sort_strategy: Optional[str] = None
    ) -> AsyncIterator[ProductItem]:
        """Yield products from configured Amazon search result pages.

        Args:
            search_term: Marketplace search query.
            limit: Maximum number of eligible products to yield.
            sort_strategy: A ``query_parameters.sort_values`` key.

        Yields:
            Product records with normalized URLs, prices, currencies, and IDs.

        Raises:
            ValueError: If the base URL or requested sort is not configured.
        """
        self.logger.info(f"Initializing the extraction of {search_term} from Amazon")

        if not self.config.base_url:
            raise ValueError("Amazon marketplace configuration must define base_url")
        query = {self.config.query_parameters.search_key: search_term}
        if sort_strategy:
            sort_name = str(sort_strategy).lower()
            configured_sort = getattr(self.config.query_parameters.sort_values, sort_name, None)
            if configured_sort is None:
                raise ValueError(f"Sort filter is not configured: {sort_name}")
            query[self.config.query_parameters.sort_key] = configured_sort
            self.logger.info("Applying sort filter: %s", sort_name)
        search_url = f"{self.config.base_url.rstrip('/')}?{urlencode(query)}"

        # Going into our search page
        await self._navigate(search_url)
        items_found: int = 0
        while items_found < limit:
            selectors = self.config.search_page
            try:
                await self.page.wait_for_selector(selectors.product_card)
            except Exception as exc:
                self.logger.warning("Product cards unavailable: %s", exc)
                break

            # Extract the items/eligible products that have been loaded
            products = await self.page.locator(selectors.product_card).all()
            if not products:
                self.logger.info("No more products in that page.")
                break

            for card in products:
                if items_found >= limit:
                    self.logger.info("The limit has been achieved. Breaking the extraction loop.")
                    break

                sponsored_tag = card.locator(selectors.sponsored_ad_tag).first
                if await sponsored_tag.count() > 0:
                    self.logger.info(f"Skipping sponsored/advertising product.")
                    continue

                try:
                    title_element = card.locator(selectors.title).first
                    title = await title_element.inner_text()

                    link_element = card.locator(selectors.url).first
                    url_path = await link_element.get_attribute("href")

                    product_id = await card.get_attribute(selectors.id_attribute)
                    if not product_id:
                        self.logger.warning(
                            "Skipping search card without %s", selectors.id_attribute
                        )
                        continue

                    price = 0.0
                    currency = None
                    price_element = card.locator(selectors.price).first

                    if await price_element.count() > 0:
                        price_text = await price_element.inner_text()
                        currency = self.sanitizer.extract_currency_symbol(price_text)
                        price = self.sanitizer.parse_price(price_text)

                except Exception as e:
                    self.logger.exception(
                        "Exception while extracting %s", search_term
                    )
                    continue

                product = ProductItem(
                    product_id=product_id,
                    title=title,
                    url=(self._normalize_product_url(url_path) if url_path else None),
                    price=price,
                    currency=currency or self.sanitizer.default_currency_fallback,
                    vendor_id=None
                )

                yield product
                items_found += 1

            if items_found < limit:
                next_button = self.page.locator(selectors.next_page_button).first
                if await next_button.count() > 0 and await next_button.is_visible():
                    href = await next_button.get_attribute("href")
                    next_url = urljoin(self.page.url, href) if href else None
                    if next_url and self._is_navigable_http_url(next_url):
                        # Navigating by URL (not by clicking) lets the anti-block
                        # layer retry the page or reload it through a new proxy.
                        self.logger.info("Navigating to next page...")
                        await self._navigate(next_url)
                    else:
                        self.logger.info("Navigating to next page (click)...")
                        await next_button.click()
                        await self.page.wait_for_timeout(2000)
                else:
                    break