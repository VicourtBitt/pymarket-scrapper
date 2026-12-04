"""Playwright page helpers shared by every configuration-driven crawler.

The helpers only ever receive selectors from ``MarketplaceConfig``; they hold
no marketplace knowledge of their own.
"""

import asyncio
import logging
import random
from html.parser import HTMLParser
from typing import Any, Awaitable, Callable, Optional
from urllib.parse import urlparse

from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Page, TimeoutError as PlaywrightTimeoutError

from crawlers.session import BlockedError
from models.config import NetworkSettings


class _HtmlText(HTMLParser):
    """Convert configured HTML content to plain text without script/style content."""

    def __init__(self, value: str) -> None:
        super().__init__()
        self._ignored = 0
        self._parts: list[str] = []
        self.feed(value)
        self.text = " ".join("".join(self._parts).split()) or None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, Optional[str]]]) -> None:
        if tag in {"script", "style"}:
            self._ignored += 1

    def handle_endtag(self, tag: str) -> None:
        if tag in {"script", "style"} and self._ignored:
            self._ignored -= 1

    def handle_data(self, data: str) -> None:
        if not self._ignored:
            self._parts.append(data)


class PageHelpers:
    """Mixin with tolerant locator queries over an injected Playwright page.

    Subclasses must set ``self.page`` and ``self.logger``.
    """

    page: Page
    logger: logging.Logger
    config: Any
    # Injectable for tests; production waits really sleep.
    _sleep: Callable[[float], Awaitable[None]] = staticmethod(asyncio.sleep)
    _random: random.Random = random.Random()

    @staticmethod
    def _is_navigable_http_url(url: str) -> bool:
        """Return whether a resolved URL can safely be opened by Playwright."""
        parsed = urlparse(url)
        return parsed.scheme.casefold() in {"http", "https"} and bool(parsed.netloc)

    @staticmethod
    def _selector_alternatives(selector: Optional[str]) -> list[str]:
        """Return non-empty CSS selector alternatives in configuration order."""
        if not selector:
            return []
        return [candidate.strip() for candidate in selector.split(",") if candidate.strip()]

    def _network(self) -> NetworkSettings:
        return getattr(self.config, "network", None) or NetworkSettings()

    async def _throttle(self, network: NetworkSettings) -> None:
        """Wait a random, polite delay before each page load."""
        if network.max_delay_seconds > 0:
            await self._sleep(self._random.uniform(network.min_delay_seconds, network.max_delay_seconds))

    def _backoff(self, network: NetworkSettings, attempt: int) -> float:
        """Exponential backoff with jitter: base * 2^(attempt-1), capped."""
        base = network.backoff_seconds * (2 ** (attempt - 1))
        return min(network.backoff_max_seconds, base + self._random.uniform(0, network.backoff_seconds))

    async def _blocked_reason(self, network: NetworkSettings) -> Optional[str]:
        """Return why the current page looks like a robot check, if it does."""
        detection = network.block_detection
        if not detection.enabled:
            return None
        url = str(getattr(self.page, "url", "") or "")
        for fragment in detection.url_contains:
            if fragment in url:
                return f"url contains {fragment!r}"
        if detection.title_contains and hasattr(self.page, "title"):
            try:
                title = await self.page.title()
            except Exception:
                title = ""
            for fragment in detection.title_contains:
                if fragment.casefold() in (title or "").casefold():
                    return f"title contains {fragment!r}"
        for selector in detection.selectors:
            try:
                if await self.page.locator(selector).count() > 0:
                    return f"page has {selector!r}"
            except Exception:
                continue
        if detection.text_contains:
            try:
                text = (await self.page.locator("body").first.inner_text())[:20_000].casefold()
            except Exception:
                text = ""
            for fragment in detection.text_contains:
                if fragment.casefold() in text:
                    return f"text contains {fragment!r}"
        return None

    async def _navigate(self, url: str) -> None:
        """Load ``url`` politely, retrying blocks and network errors.

        * waits a random delay first (``min/max_delay_seconds``);
        * a navigation timeout is tolerated (the DOM is often usable);
        * a robot-check page or a network error is retried with exponential
          backoff, switching proxy on blocks when the session can rotate;
        * after ``max_attempts`` a ``BlockedError`` (or the network error) is raised.
        """
        network = self._network()
        attempt = 0
        while True:
            attempt += 1
            await self._throttle(network)
            self.logger.info("page navigation starts url=%s attempt=%d", url, attempt)
            failure: Optional[BaseException] = None
            blocked: Optional[str] = None
            try:
                await self.page.goto(
                    url, wait_until="domcontentloaded",
                    timeout=network.navigation_timeout_seconds * 1000,
                )
            except PlaywrightTimeoutError:
                self.logger.warning(
                    "Navigation timed out after DOM-ready wait; continuing extraction: %s", url
                )
            except PlaywrightError as exc:
                failure = exc
            if failure is None:
                blocked = await self._blocked_reason(network)
                if blocked is None:
                    self.logger.info("page navigation completes url=%s", url)
                    return
            reason = f"blocked ({blocked})" if blocked else f"network error ({failure})"
            if attempt >= network.max_attempts:
                self.logger.error("giving up on %s after %d attempts: %s", url, attempt, reason)
                if blocked:
                    raise BlockedError(
                        f"The marketplace showed a robot check for {url} after {attempt} attempts ({blocked})"
                    )
                raise failure  # type: ignore[misc]
            session = getattr(self.page, "session", None)
            if blocked and session is not None and session.can_rotate:
                await session.rotate()
            wait = self._backoff(network, attempt)
            self.logger.warning("%s on %s; retrying in %.1fs", reason, url, wait)
            await self._sleep(wait)

    async def _optional_text(self, selector: Optional[str]) -> Optional[str]:
        if not selector:
            return None
        return await self._optional_text_from(self.page, selector)

    async def _optional_text_from(self, owner: Any, selector: Optional[str]) -> Optional[str]:
        if not selector:
            return None
        locator = owner.locator(selector).first
        if await locator.count() == 0:
            return None
        value = (await locator.inner_text()).strip()
        if not value and hasattr(locator, "text_content"):
            # innerText is empty for some visually hidden elements (e.g. text
            # kept only for screen readers); textContent still has it.
            value = ((await locator.text_content()) or "").strip()
        return value or None

    async def _optional_attribute_from(
        self, owner: Any, selector: Optional[str], attribute: str
    ) -> Optional[str]:
        if not selector:
            return None
        locator = owner.locator(selector).first
        if await locator.count() == 0:
            return None
        return await locator.get_attribute(attribute)

    async def _optional_html_text(self, selector: Optional[str]) -> Optional[str]:
        if not selector:
            return None
        locator = self.page.locator(selector).first
        if await locator.count() == 0:
            return None
        if hasattr(locator, "inner_html"):
            return _HtmlText(await locator.inner_html()).text
        return (await locator.inner_text()).strip() or None

    async def _all_text(self, selector: Optional[str]) -> list[str]:
        if not selector:
            return []
        return [
            value
            for value in [
                (await item.inner_text()).strip()
                for item in await self.page.locator(selector).all()
            ]
            if value
        ]
