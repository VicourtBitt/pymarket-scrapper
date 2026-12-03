"""Shared setup for manual Amazon extraction checks."""

import os
from pathlib import Path
import sys

from playwright.async_api import Playwright

# Support direct execution such as ``python scripts/test_live_amazon_product.py``.
PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from crawlers.amazon import AmazonCrawler
from crawlers.session import BrowserSession, ManagedPage, proxies_from_env
from crawlers.amazon_vendor import AmazonVendorCrawler
from include import LocalizedSanitization, load_environment
from models.config import MarketplaceConfig


def required_url(name: str) -> str:
    value = os.getenv(name)
    if not value:
        raise RuntimeError(f"Set {name} to the Amazon URL to test")
    return value


async def create_crawler(
    playwright: Playwright,
) -> tuple[BrowserSession, ManagedPage, AmazonCrawler, AmazonVendorCrawler]:
    load_environment()
    config = MarketplaceConfig.from_marketplace(
        os.getenv("MARKETPLACE", "amazon"),
        Path(os.getenv("MARKETPLACE_CONFIG_DIR", "configs")),
    )
    sanitizer = LocalizedSanitization.from_locale(config.locale)
    # Same anti-block layer as real runs: proxies, stealth, retries.
    browser = await BrowserSession(
        playwright, config.browser, config.network,
        headless=os.getenv("HEADLESS", "false").lower() == "true",
        proxies=proxies_from_env(),
    ).start()
    page = await browser.new_page()
    return (
        browser,
        page,
        AmazonCrawler(page, sanitizer, config),
        AmazonVendorCrawler(page, sanitizer, config),
    )
