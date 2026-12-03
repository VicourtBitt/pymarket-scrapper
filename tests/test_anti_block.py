"""Anti-block layer: retries, backoff, throttling, block detection, proxies."""

import asyncio
from typing import Any

import pytest

pytest.importorskip("playwright")

from playwright.async_api import Error as PlaywrightError

from crawlers.page import PageHelpers
from crawlers.session import AUTOMATION_ARGS, BlockedError, BrowserSession, ManagedPage, Proxy, proxies_from_env
from jobs.worker import explain
from models.config import BlockDetection, BrowserSettings, NetworkSettings


# ------------------------------------------------------------------ fakes
class _Locator:
    def __init__(self, count: int = 0, text: str = "") -> None:
        self._count, self._text = count, text

    @property
    def first(self) -> "_Locator":
        return self

    async def count(self) -> int:
        return self._count

    async def inner_text(self) -> str:
        return self._text


class ScriptedPage:
    """``goto`` follows a script: 'ok', 'net' (network error) or 'captcha'."""

    def __init__(self, script: list[str]) -> None:
        self.script = list(script)
        self.url = "about:blank"
        self.visits: list[str] = []
        self._captcha = False

    async def goto(self, url: str, **kwargs: Any) -> None:
        self.visits.append(url)
        step = self.script.pop(0) if self.script else "ok"
        if step == "net":
            raise PlaywrightError("net::ERR_CONNECTION_RESET")
        self._captcha = step == "captcha"
        self.url = "https://shop.test/errors/validateCaptcha" if self._captcha else url

    async def title(self) -> str:
        return "Robot Check" if self._captcha else "Shop"

    def locator(self, selector: str) -> _Locator:
        if selector == "body":
            return _Locator(1, "Enter the characters you see below" if self._captcha else "products")
        return _Locator(1 if self._captcha and selector == "#captchacharacters" else 0)


class Crawler(PageHelpers):
    def __init__(self, page: Any, network: NetworkSettings) -> None:
        import logging

        self.page = page
        self.config = type("Config", (), {"network": network})()
        self.logger = logging.getLogger("test.anti_block")
        self.sleeps: list[float] = []

        async def fake_sleep(seconds: float) -> None:
            self.sleeps.append(seconds)

        self._sleep = fake_sleep  # type: ignore[assignment]


DETECTION = BlockDetection(url_contains=["/errors/validateCaptcha"], selectors=["#captchacharacters"],
                           title_contains=["robot check"], text_contains=["characters you see below"])


def _network(**overrides: Any) -> NetworkSettings:
    return NetworkSettings(**{"max_attempts": 3, "backoff_seconds": 2, "backoff_max_seconds": 60,
                              "block_detection": DETECTION, **overrides})


# -------------------------------------------------------------- navigation
def test_network_errors_are_retried_with_growing_backoff() -> None:
    crawler = Crawler(ScriptedPage(["net", "net", "ok"]), _network())
    asyncio.run(crawler._navigate("https://shop.test/p/1"))
    assert crawler.page.visits == ["https://shop.test/p/1"] * 3
    first, second = crawler.sleeps
    assert 2 <= first <= 4 and 4 <= second <= 6  # 2s then 4s, each plus up to 2s jitter


def test_persistent_network_errors_are_raised_after_max_attempts() -> None:
    crawler = Crawler(ScriptedPage(["net"] * 5), _network(max_attempts=2))
    with pytest.raises(PlaywrightError, match="ERR_CONNECTION_RESET"):
        asyncio.run(crawler._navigate("https://shop.test/p/1"))
    assert len(crawler.page.visits) == 2


@pytest.mark.parametrize("detection", [
    BlockDetection(url_contains=["/errors/validateCaptcha"]),
    BlockDetection(selectors=["#captchacharacters"]),
    BlockDetection(title_contains=["ROBOT CHECK"]),
    BlockDetection(text_contains=["characters you see below"]),
])
def test_each_kind_of_block_detection_works(detection) -> None:
    crawler = Crawler(ScriptedPage(["captcha", "ok"]), _network(block_detection=detection))
    asyncio.run(crawler._navigate("https://shop.test/s?k=seeds"))
    assert len(crawler.page.visits) == 2 and len(crawler.sleeps) == 1


def test_a_persistent_robot_check_raises_blocked_error() -> None:
    crawler = Crawler(ScriptedPage(["captcha"] * 5), _network(max_attempts=3))
    with pytest.raises(BlockedError, match="robot check .* after 3 attempts"):
        asyncio.run(crawler._navigate("https://shop.test/s?k=seeds"))


def test_no_detection_configured_means_never_blocked() -> None:
    crawler = Crawler(ScriptedPage(["captcha"]), _network(block_detection=BlockDetection()))
    asyncio.run(crawler._navigate("https://shop.test/s"))
    assert len(crawler.page.visits) == 1


def test_polite_delay_is_random_within_the_configured_range() -> None:
    crawler = Crawler(ScriptedPage(["ok"] * 20), _network(min_delay_seconds=1.5, max_delay_seconds=4))
    for index in range(20):
        asyncio.run(crawler._navigate(f"https://shop.test/p/{index}"))
    assert len(crawler.sleeps) == 20 and all(1.5 <= s <= 4 for s in crawler.sleeps)
    assert len(set(crawler.sleeps)) > 1


def test_backoff_is_capped() -> None:
    crawler = Crawler(ScriptedPage([]), _network(backoff_seconds=10, backoff_max_seconds=15))
    assert crawler._backoff(crawler._network(), 5) == 15


def test_blocked_error_is_explained_in_plain_words() -> None:
    assert "blocking automated access" in explain(BlockedError("robot check"))


# ----------------------------------------------------------------- proxies
def test_proxy_urls_are_parsed_and_credentials_never_printed() -> None:
    proxy = Proxy.parse("http://user%40corp:p%3Ass@10.0.0.1:3128")
    assert proxy.playwright() == {"server": "http://10.0.0.1:3128", "username": "user@corp", "password": "p:ss"}
    assert str(proxy) == "http://10.0.0.1:3128"
    assert proxies_from_env(" http://a:1 , ,socks5://b:2") == [Proxy("http://a:1"), Proxy("socks5://b:2")]
    with pytest.raises(ValueError):
        Proxy.parse("not a proxy")


class FakeContext:
    def __init__(self, options: dict) -> None:
        self.options, self.closed, self.pages = options, False, []

    async def new_page(self) -> object:
        page = object()
        self.pages.append(page)
        return page

    async def close(self) -> None:
        self.closed = True


class FakeBrowser:
    def __init__(self) -> None:
        self.contexts: list[FakeContext] = []

    async def new_context(self, **options: Any) -> FakeContext:
        self.contexts.append(FakeContext(options))
        return self.contexts[-1]

    async def close(self) -> None:
        return None


class FakePlaywright:
    def __init__(self) -> None:
        self.browser = FakeBrowser()
        self.launch_options: dict = {}
        self.chromium = self

    async def launch(self, **options: Any) -> FakeBrowser:
        self.launch_options = options
        return self.browser


class FakeStealth:
    def __init__(self) -> None:
        self.applied: list[Any] = []

    async def apply_stealth_async(self, context: Any) -> None:
        self.applied.append(context)


def test_session_rotates_proxies_and_agents_and_keeps_pages_usable() -> None:
    playwright, stealth = FakePlaywright(), FakeStealth()
    session = BrowserSession(
        playwright, BrowserSettings(user_agents=["UA-1", "UA-2"], locale="pt-BR"), NetworkSettings(),
        proxies=[Proxy.parse("http://u:p@one:1"), Proxy.parse("http://two:2")], stealth=stealth,
    )

    async def scenario() -> tuple[ManagedPage, object, object]:
        await session.start()
        page = await session.new_page()
        before = page._page
        await session.rotate()
        return page, before, page._page

    page, before, after = asyncio.run(scenario())
    first, second = playwright.browser.contexts
    assert playwright.launch_options["args"] == AUTOMATION_ARGS
    assert playwright.launch_options["proxy"] == {"server": "http://per-context"}
    assert first.options["proxy"] == {"server": "http://one:1", "username": "u", "password": "p"}
    assert second.options["proxy"] == {"server": "http://two:2"}
    assert (first.options["user_agent"], second.options["user_agent"]) == ("UA-1", "UA-2")
    assert first.options["locale"] == "pt-BR"
    assert first.closed and not second.closed
    assert before is not after and after in second.pages  # same handle, new underlying page
    assert stealth.applied == [first, second]
    assert session.can_rotate and session.rotations == 1


def test_a_block_rotates_the_proxy_before_retrying() -> None:
    page = ScriptedPage(["captcha", "ok"])
    session = BrowserSession(FakePlaywright(), BrowserSettings(), NetworkSettings(),
                             proxies=[Proxy("http://a:1"), Proxy("http://b:2")], stealth=FakeStealth())
    rotations: list[int] = []

    async def fake_rotate() -> None:
        rotations.append(1)

    session.rotate = fake_rotate  # type: ignore[method-assign]
    managed = ManagedPage(session, page)
    crawler = Crawler(managed, _network())
    asyncio.run(crawler._navigate("https://shop.test/s"))
    assert rotations == [1] and len(page.visits) == 2


def test_without_proxies_there_is_nothing_to_rotate() -> None:
    session = BrowserSession(FakePlaywright(), BrowserSettings(), NetworkSettings(), proxies=[])
    assert not session.can_rotate
    one = BrowserSession(FakePlaywright(), BrowserSettings(), NetworkSettings(), proxies=[Proxy("http://a:1")])
    assert not one.can_rotate
    no_rotation = BrowserSession(FakePlaywright(), BrowserSettings(), NetworkSettings(rotate_proxy_on_block=False),
                                 proxies=[Proxy("http://a:1"), Proxy("http://b:2")])
    assert not no_rotation.can_rotate


def test_stealth_can_be_disabled() -> None:
    playwright, stealth = FakePlaywright(), FakeStealth()
    session = BrowserSession(playwright, BrowserSettings(), NetworkSettings(stealth=False), stealth=stealth)
    asyncio.run(session.start())
    assert stealth.applied == [] and "proxy" not in playwright.launch_options


def test_delay_range_is_validated() -> None:
    with pytest.raises(ValueError, match="max_delay_seconds"):
        NetworkSettings(min_delay_seconds=5, max_delay_seconds=1)
