"""Seller lookup on Amazon-shaped product pages, in a real browser.

The page HTML is served by Playwright routing (no network), and the shipped
``configs/amazon.yml`` selectors are used, so a selector that picks the wrong
link, or reads the product's own ASIN as the seller, fails here.
"""

import asyncio
import os
from pathlib import Path

import pytest

pytest.importorskip("playwright")

from playwright.async_api import async_playwright

from crawlers.amazon import AmazonCrawler
from include import LocalizedSanitization
from models.config import MarketplaceConfig

ASIN = "B0C3HYKFNG"
SELLER = "A1RZY52AGFFK82"
SELLER_HREF = f"/gp/help/seller/at-a-glance.html/ref=dp_merchant_link?ie=UTF8&seller={SELLER}&asin={ASIN}"

PAGES = {
    # Current layout: the "Vendido por" row with #sellerProfileTriggerId,
    # after other links (returns policy) in the same block.
    "offer_display": f"""
      <div id="offer-display-features">
        <a href="/gp/help/customer/display.html?nodeId=201819090">Política de devolução</a>
        <div class="offer-display-feature-text">Enviado por <span>Amazon</span></div>
        <div>Vendido por <a id="sellerProfileTriggerId" href="{SELLER_HREF}">Loja Exemplo</a></div>
      </div>""",
    # Older layout: the block carries data-csa-c-asin (the PRODUCT id) and the
    # first link is not the seller.
    "merchant_info": f"""
      <div id="merchantInfoFeature_feature_div" data-csa-c-asin="{ASIN}">
        <a href="/gp/prime">Prime</a>
        Vendido por <a href="{SELLER_HREF}">Loja Exemplo</a> e enviado pela Amazon.
      </div>""",
    "sold_by_amazon": f"""
      <div id="offer-display-features">
        <div>Enviado por</div><div>Amazon.com.br</div>
        <div>Vendido por</div><div>Amazon.com.br</div>
      </div>
      <div id="merchantInfoFeature_feature_div" data-csa-c-asin="{ASIN}"></div>""",
    "no_seller": """<div id="offer-display-features"><div>Indisponível no momento.</div></div>""",
}


async def _lookup(body: str) -> dict:
    config = MarketplaceConfig.from_marketplace("amazon", Path("configs"))
    config.network.max_delay_seconds = 0
    config.network.min_delay_seconds = 0
    async with async_playwright() as playwright:
        try:
            browser = await playwright.chromium.launch(
                executable_path=os.environ.get("CHROMIUM_EXECUTABLE") or None
            )
        except Exception as exc:  # no browser installed (e.g. CI without browsers)
            pytest.skip(f"Chromium is not available: {exc}")
        try:
            page = await browser.new_page()

            async def serve(route):
                html = f"<html><head><meta charset='utf-8'><title>Produto</title></head><body><span id='productTitle'>Produto</span>{body}</body></html>"
                await route.fulfill(status=200, content_type="text/html; charset=utf-8", body=html)

            await page.route("**/*", serve)
            crawler = AmazonCrawler(page, LocalizedSanitization(decimal_separator=",", thousands_separator="."), config)
            return await crawler.extract_product_info(f"/dp/{ASIN}")
        finally:
            await browser.close()


@pytest.mark.parametrize("layout", ["offer_display", "merchant_info"])
def test_finds_the_seller_id_not_the_product_asin(layout) -> None:
    product = asyncio.run(_lookup(PAGES[layout]))
    assert product["vendor_id"] == SELLER
    assert f"seller={SELLER}" in product["vendor_url"]
    assert product["vendor_lookup"]["status"] == "found"


def test_sold_by_amazon_is_explained_not_guessed() -> None:
    product = asyncio.run(_lookup(PAGES["sold_by_amazon"]))
    assert product["vendor_id"] is None  # never the ASIN from data-csa-c-asin
    assert product["vendor_lookup"]["status"] == "sold_by_marketplace"
    assert "Vendido por Amazon.com.br" in product["vendor_lookup"]["sold_by_text"]


def test_a_page_without_a_seller_link_says_so() -> None:
    product = asyncio.run(_lookup(PAGES["no_seller"]))
    assert product["vendor_id"] is None
    assert product["vendor_lookup"]["status"] == "no_seller_link"
