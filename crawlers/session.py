"""Browser lifecycle for crawls: proxies, stealth and rotation on blocks.

Crawlers receive ``ManagedPage`` objects. A managed page behaves like a
Playwright ``Page`` (every attribute is forwarded) but survives a proxy
rotation: ``BrowserSession.rotate()`` replaces the browser context and swaps
the underlying page of every managed page, so crawler code keeps working.
"""

import logging
import os
from dataclasses import dataclass
from itertools import cycle
from typing import Any, Iterator, Optional
from urllib.parse import unquote, urlsplit

from models.config import BrowserSettings, NetworkSettings

logger = logging.getLogger("pymarket_scrapper.crawlers.session")

# Hides the most common automation fingerprint (navigator.webdriver).
AUTOMATION_ARGS = ["--disable-blink-features=AutomationControlled"]


class BlockedError(RuntimeError):
    """The marketplace showed a robot check / block page and retries ran out."""


@dataclass(frozen=True)
class Proxy:
    """One proxy from ``SCRAPER_PROXIES``; printing it never shows credentials."""

    server: str
    username: Optional[str] = None
    password: Optional[str] = None

    @classmethod
    def parse(cls, url: str) -> "Proxy":
        """``http://user:pass@host:port`` -> Playwright proxy fields."""
        parts = urlsplit(url.strip())
        if parts.scheme not in {"http", "https", "socks5"} or not parts.hostname:
            raise ValueError("Proxy must look like http://[user:pass@]host:port")
        server = f"{parts.scheme}://{parts.hostname}" + (f":{parts.port}" if parts.port else "")
        return cls(server, unquote(parts.username) if parts.username else None,
                   unquote(parts.password) if parts.password else None)

    def playwright(self) -> dict:
        """Playwright ``proxy`` option for ``Browser.new_context``."""
        options = {"server": self.server}
        if self.username:
            options["username"] = self.username
        if self.password:
            options["password"] = self.password
        return options

    def __str__(self) -> str:  # never log credentials
        return self.server


def proxies_from_env(value: Optional[str] = None) -> list[Proxy]:
    """Parse ``SCRAPER_PROXIES`` (comma-separated proxy URLs)."""
    raw = os.getenv("SCRAPER_PROXIES", "") if value is None else value
    return [Proxy.parse(item) for item in raw.split(",") if item.strip()]


class ManagedPage:
    """A Playwright page handle that follows proxy rotations."""

    def __init__(self, session: "BrowserSession", page: Any) -> None:
        self._session = session
        self._page = page

    @property
    def session(self) -> "BrowserSession":
        """The session that owns this page (used to rotate on a block)."""
        return self._session

    def __getattr__(self, name: str) -> Any:
        return getattr(self._page, name)


class BrowserSession:
    """Owns one browser, its current context and the managed pages."""

    def __init__(
        self,
        playwright: Any,
        browser: BrowserSettings,
        network: NetworkSettings,
        headless: bool = True,
        proxies: Optional[list[Proxy]] = None,
        stealth: Any = None,
    ) -> None:
        self.playwright = playwright
        self.browser_settings = browser
        self.network = network
        self.headless = headless
        self.proxies = list(proxies or [])
        self._proxy_cycle: Optional[Iterator[Proxy]] = cycle(self.proxies) if self.proxies else None
        self._agent_cycle: Optional[Iterator[str]] = (
            cycle(browser.user_agents) if browser.user_agents else None
        )
        self._stealth = stealth
        self.browser: Any = None
        self.context: Any = None
        self.pages: list[ManagedPage] = []
        self.current_proxy: Optional[Proxy] = None
        self.rotations = 0

    @property
    def can_rotate(self) -> bool:
        """Rotation needs it enabled and at least two proxies."""
        return bool(self.network.rotate_proxy_on_block and len(self.proxies) > 1)

    async def start(self) -> "BrowserSession":
        """Launch Chromium and open the first context."""
        launch: dict[str, Any] = {"headless": self.headless, "args": list(AUTOMATION_ARGS)}
        if self.proxies:
            # Chromium needs a launch-level proxy for per-context proxies to apply.
            launch["proxy"] = {"server": "http://per-context"}
        self.browser = await self.playwright.chromium.launch(**launch)
        await self._open_context()
        return self

    async def _open_context(self) -> None:
        agent = next(self._agent_cycle) if self._agent_cycle else None
        options = self.browser_settings.context_options(agent)
        self.current_proxy = next(self._proxy_cycle) if self._proxy_cycle else None
        if self.current_proxy:
            options["proxy"] = self.current_proxy.playwright()
        self.context = await self.browser.new_context(**options)
        if self.network.stealth:
            await self._apply_stealth(self.context)
        logger.info("browser context opened proxy=%s", self.current_proxy or "none")

    async def _apply_stealth(self, context: Any) -> None:
        stealth = self._stealth
        if stealth is None:
            try:
                from playwright_stealth import Stealth
            except ImportError:  # optional dependency
                logger.warning("playwright-stealth is not installed; only basic hardening applied")
                return
            locale = self.browser_settings.locale or "en-US"
            stealth = Stealth(navigator_languages_override=(locale, locale.split("-")[0]))
        await stealth.apply_stealth_async(context)

    async def new_page(self) -> ManagedPage:
        """A page in the current context that follows future rotations."""
        managed = ManagedPage(self, await self.context.new_page())
        self.pages.append(managed)
        return managed

    async def rotate(self) -> None:
        """Switch to the next proxy (and user agent) with a fresh context."""
        old = self.context
        await self._open_context()
        for managed in self.pages:
            managed._page = await self.context.new_page()
        self.rotations += 1
        try:
            await old.close()
        except Exception:  # an already-broken context must not stop the run
            logger.debug("closing the previous browser context failed", exc_info=True)
        logger.warning("rotated to proxy %s after a block", self.current_proxy)

    async def close(self) -> None:
        """Close the browser and every context."""
        if self.browser is not None:
            await self.browser.close()
