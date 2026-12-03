"""Configuration-driven Amazon vendor crawler (seller profile and storefront)."""

from typing import Any, AsyncIterator
from urllib.parse import urljoin

from playwright.async_api import Page

from crawlers.base import BaseVendorCrawler
from pipeline.regex_engine import RegexExtractor
from include import LocalizedSanitization
from models import ProductItem
from models.config import MarketplaceConfig


class AmazonVendorCrawler(BaseVendorCrawler):
    """Extract Amazon seller identity, seller-info rows and storefront products."""

    def __init__(self, page: Page, sanitizer: LocalizedSanitization, config: MarketplaceConfig) -> None:
        super().__init__(
            page, sanitizer, config, "pymarket_scrapper.crawlers.amazon.vendor"
        )

    async def extract_vendor_info(self, vendor_url: str) -> dict[str, Any]:
        """Extract configured seller identity, storefront, and seller fields.

        Args:
            vendor_url: Vendor page URL to navigate to.

        Returns:
            Raw vendor fields including ``vendor_url``, ``name``,
            ``storefront_url``, and ``seller_info``.
        """
        selectors = self.config.vendor_page
        self.logger.info("vendor extraction starts url=%s", vendor_url)
        await self._navigate(vendor_url)

        storefront_url = None
        for storefront_selector in self._selector_alternatives(selectors.storefront_href):
            self.logger.debug(
                "storefront selector inspected selector=%s", storefront_selector
            )
            try:
                storefront = self.page.locator(storefront_selector).first
                if await storefront.count() == 0:
                    self.logger.debug(
                        "storefront selector href result selector=%s found=false",
                        storefront_selector,
                    )
                    continue
                href = await storefront.get_attribute("href")
                if not href:
                    self.logger.debug(
                        "storefront selector href result selector=%s found=true href_present=false",
                        storefront_selector,
                    )
                    continue
                candidate = urljoin(vendor_url, href.strip())
                self.logger.debug(
                    "storefront selector href result selector=%s found=true "
                    "href_present=true href=%s",
                    storefront_selector,
                    candidate,
                )
                if self._is_navigable_http_url(candidate):
                    storefront_url = candidate
                    break
                self.logger.debug(
                    "Ignoring non-navigable Amazon storefront URL from %s: %s",
                    storefront_selector,
                    candidate,
                )
            except Exception as exc:
                # A stale or malformed optional selector must not prevent the
                # seller identity and other seller fields from being extracted.
                self.logger.warning(
                    "Unable to inspect Amazon storefront selector %s: %s",
                    storefront_selector,
                    exc,
                )

        name = await self._optional_text(selectors.name)
        seller_info: dict[str, str] = {}
        if selectors.seller_info_row:
            rows = await self.page.locator(selectors.seller_info_row).all()
            self.logger.info("seller rows count=%d", len(rows))
            for row in rows:
                key = await self._optional_text_from(row, selectors.seller_info_key)
                value = await self._optional_text_from(row, selectors.seller_info_value)
                self.logger.debug(
                    "seller row extracted key_present=%s value_present=%s",
                    bool(key),
                    bool(value),
                )
                if key and value:
                    seller_info[key] = value

        phones, emails = await self._contacts(selectors, seller_info)
        result = {
            "vendor_url": vendor_url,
            "name": name,
            "storefront_url": storefront_url,
            "seller_info": seller_info,
            "phones": phones,
            "emails": emails,
        }
        self.logger.info(
            "vendor extraction completes url=%s storefront_present=%s seller_fields=%d "
            "phones=%d emails=%d",
            vendor_url,
            bool(storefront_url),
            len(seller_info),
            len(phones),
            len(emails),
        )
        return result

    async def extract_vendor_catalog(
        self, catalog_url: str, limit: int = 50
    ) -> AsyncIterator[ProductItem]:
        """Yield products listed on a configured vendor catalog page.

        Args:
            catalog_url: Catalog or storefront URL to navigate to.
            limit: Maximum number of catalog cards to inspect.

        Yields:
            Product records parsed from configured catalog cards.

        Raises:
            ValueError: If the catalog page or product-card selector is absent.
        """
        selectors = self.config.vendor_catalog_page
        if selectors is None or not selectors.product_card:
            raise ValueError(
                "Amazon marketplace configuration must define vendor_catalog_page"
            )
        self.logger.info("catalog extraction starts url=%s", catalog_url)
        next_selector = selectors.next_page_button or self.config.search_page.next_page_button
        id_attribute = selectors.product_id_attribute or self.config.search_page.id_attribute
        found, page_url, pages = 0, catalog_url, 0
        while page_url and found < limit and pages < selectors.max_pages:
            await self._navigate(page_url)
            pages += 1
            cards = await self.page.locator(selectors.product_card).all()
            self.logger.info("catalog page %d cards=%d", pages, len(cards))
            for card in cards:
                if found >= limit:
                    break
                product_id = await card.get_attribute(id_attribute)
                if not product_id:
                    self.logger.warning("Skipping vendor catalog card without product ID")
                    continue
                title = await self._optional_text_from(card, self.config.search_page.title)
                href = await self._optional_attribute_from(card, self.config.search_page.url, "href")
                price_text = await self._optional_text_from(card, self.config.search_page.price)
                found += 1
                yield ProductItem(
                    product_id=product_id,
                    title=title or product_id,
                    # Absolute link: relative hrefs made the "open page" link useless.
                    url=urljoin(page_url, href) if href else page_url,
                    price=self.sanitizer.parse_price(price_text or ""),
                    currency=(
                        self.sanitizer.extract_currency_symbol(price_text or "")
                        or self.sanitizer.default_currency_fallback
                    ),
                    vendor_id=self.extract_vendor_id(catalog_url),
                )
            page_url = await self._next_page_url(next_selector, page_url) if found < limit else None
        self.logger.info("catalog extraction completes products=%d pages=%d", found, pages)

    async def _next_page_url(self, selector: str | None, current: str) -> str | None:
        """Absolute URL of the "next page" link, or None on the last page."""
        if not selector:
            return None
        link = self.page.locator(selector).first
        if await link.count() == 0:
            return None
        href = await link.get_attribute("href")
        target = urljoin(current, href) if href else None
        return target if target and target != current and self._is_navigable_http_url(target) else None

    async def _contacts(self, selectors: Any, seller_info: dict[str, str]) -> tuple[list[str], list[str]]:
        """Phones and emails found by the configured patterns, normalized.

        Scans the seller-information values and the optional ``contact_info``
        block; the injected sanitizer formats phones (E.164) and emails.
        """
        patterns = getattr(selectors, "contact_patterns", None) or {}
        if not patterns:
            return [], []
        texts = list(seller_info.values())
        contact = await self._optional_text(getattr(selectors, "contact_info", None))
        if contact:
            texts.append(contact)
        found = RegexExtractor(patterns).extract("\n".join(texts))
        phones = [p for p in (self.sanitizer.normalize_phone(v) for v in found.get("phones", [])) if p]
        emails = [e for e in (self.sanitizer.normalize_email(v) for v in found.get("emails", [])) if e]
        return list(dict.fromkeys(phones)), list(dict.fromkeys(emails))

