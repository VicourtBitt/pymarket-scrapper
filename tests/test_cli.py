"""Offline tests for the Typer entry point."""

import re

import pytest

from typer.testing import CliRunner

import main

_ANSI = re.compile(r"\x1b\[[0-9;]*m")


def _plain(text: str) -> str:
    """Help text without color codes (Rich forces color on CI runners)."""
    return _ANSI.sub("", text)
from pipeline import ExtractionMode


def test_cli_exposes_expected_options_without_starting_services() -> None:
    result = CliRunner().invoke(main.app, ["extract", "--help"], terminal_width=300)

    assert result.exit_code == 0
    for option in (
        "--extraction",
        "--search",
        "--limit",
        "--marketplace",
        "--database-url",
    ):
        assert option in _plain(result.stdout)


def test_cli_passes_defaults_and_mode_to_async_workflow(monkeypatch) -> None:
    received: dict[str, object] = {}

    async def fake_run(*args: object, **kwargs: object) -> None:
        received["args"] = args
        received["kwargs"] = kwargs

    monkeypatch.setattr(main, "_run_cli", fake_run)
    result = CliRunner().invoke(
        main.app,
        [
            "extract",
            "--database-url", "sqlite:///test.db", "--extraction", "vendor",
            "--search", "x", "--limit", "3", "--marketplace", "amazon",
            "--sort-strategy", "relevance", "--recursive-vendors",
            "--storefront-products", "--headless",
            "--product-title-contains", "  seeds  ",
        ],
    )

    assert result.exit_code == 0
    args = received["args"]
    assert args[0] is ExtractionMode.VENDOR
    assert args[1:4] == ("x", 3, "amazon")
    assert args[4:8] == ("relevance", True, True, True)
    assert args[9] == "  seeds  "
    assert received["kwargs"] == {"collect_related": False}


def test_cli_product_filter_is_unrestricted_when_environment_is_unset_or_empty(
    monkeypatch,
) -> None:
    monkeypatch.delenv("PRODUCT_TITLE_CONTAINS", raising=False)
    assert main._cli_product_filter().title_contains is None

    monkeypatch.setenv("PRODUCT_TITLE_CONTAINS", "  ")
    assert main._cli_product_filter().title_contains is None

    monkeypatch.setenv("PRODUCT_TITLE_CONTAINS", " seeds ")
    assert main._cli_product_filter().title_contains == "seeds"


def test_cli_product_filter_option_takes_precedence_over_environment(monkeypatch) -> None:
    monkeypatch.setenv("PRODUCT_TITLE_CONTAINS", "environment")

    assert main._cli_product_filter(" command-line ").title_contains == "command-line"
    assert main._cli_product_filter("   ").title_contains is None


def test_run_cli_wires_crawlers_and_workflow_options(monkeypatch) -> None:
    """_run_cli builds both crawlers and forwards CLI options to the workflow."""
    import asyncio
    import logging
    from typing import Any

    received: dict[str, Any] = {}

    class _Closeable:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            return None

        @classmethod
        def __class_getitem__(cls, item: object) -> type:
            return cls

        def close(self) -> None:
            received.setdefault("closed", 0)
            received["closed"] += 1

    class _Browser:
        async def new_context(self, **kwargs: Any) -> "_Browser":
            received["context"] = kwargs
            return self

        async def new_page(self) -> object:
            page = object()
            received.setdefault("pages", []).append(page)
            return page

        async def close(self) -> None:
            received["browser_closed"] = True

    class _Playwright:
        def __init__(self) -> None:
            self.chromium = self

        async def __aenter__(self) -> "_Playwright":
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        async def launch(self, **kwargs: Any) -> _Browser:
            received["headless"] = kwargs["headless"]
            received["launch_args"] = kwargs["args"]
            return _Browser()

    class _Workflow:
        def __init__(self, **kwargs: Any) -> None:
            received["components"] = sorted(kwargs)
            received["crawlers"] = kwargs

        async def run(self, mode: Any, search: str, **kwargs: Any) -> None:
            received["run"] = (mode, search, kwargs)

    monkeypatch.setattr(main, "configure_logging", lambda *a, **k: logging.getLogger("test.cli"))
    from types import SimpleNamespace

    from crawlers import CrawlerClasses
    from models.config import BrowserSettings, LocaleSettings, NetworkSettings

    config = SimpleNamespace(
        marketplace="amazon", locale=LocaleSettings(), browser=BrowserSettings(user_agent="UA"),
        network=NetworkSettings(stealth=False),
    )
    monkeypatch.setattr(main.MarketplaceConfig, "from_marketplace", staticmethod(lambda *a, **k: config))
    monkeypatch.setattr(main, "PostgreSQLSink", _Closeable)
    monkeypatch.setattr(main, "SQLFilter", _Closeable)
    monkeypatch.setattr(main, "async_playwright", _Playwright)
    monkeypatch.setattr(
        main,
        "crawler_classes",
        lambda cfg, name: CrawlerClasses(lambda *a: ("crawler", a[0]), lambda *a: ("vendor_crawler", a[0])),  # type: ignore[arg-type]
    )
    monkeypatch.setattr(main, "ExtractionWorkflow", _Workflow)

    asyncio.run(main._run_cli(
        ExtractionMode.VENDOR, "seeds", 3, "amazon", "relevance",
        True, False, True, "sqlite:///test.db",
    ))

    assert received["headless"] is True
    assert "--disable-blink-features=AutomationControlled" in received["launch_args"]
    assert received["context"] == {"viewport": {"width": 1280, "height": 720}, "user_agent": "UA"}
    assert received["components"] == [
        "collect_related", "crawler", "detail_crawler", "logger", "product_filter", "sink",
        "sql_filter", "vendor_crawler",
    ]
    search_page, detail_page = received["pages"]
    # Crawlers get managed pages (they survive proxy rotation) wrapping these.
    unwrap = lambda pair: (pair[0], pair[1]._page)  # noqa: E731
    assert unwrap(received["crawlers"]["crawler"]) == ("crawler", search_page)
    assert unwrap(received["crawlers"]["detail_crawler"]) == ("crawler", detail_page)
    assert unwrap(received["crawlers"]["vendor_crawler"]) == ("vendor_crawler", detail_page)
    assert received["run"] == (
        ExtractionMode.VENDOR,
        "seeds",
        {
            "limit": 3,
            "sort_strategy": "relevance",
            "storefront_products": False,
            "recursive_vendors": True,
            "run_request": received["run"][2]["run_request"],
        },
    )
    run_request = received["run"][2]["run_request"]
    assert run_request.marketplace == "amazon"
    assert run_request.source == "cli"
    assert run_request.metadata["extraction"] == "vendor"
    assert received["browser_closed"] is True
    assert received["closed"] == 2


def test_main_keeps_extract_as_the_default_command(monkeypatch) -> None:
    received: list[list[str]] = []
    monkeypatch.setattr(main, "load_environment", lambda: None)
    monkeypatch.setattr(main, "app", lambda args: received.append(args))

    for argv in (["--search", "x"], ["sync-identities", "--entity", "vendor"], ["--help"]):
        monkeypatch.setattr("sys.argv", ["main.py", *argv])
        main.main()

    assert received == [
        ["extract", "--search", "x"],
        ["sync-identities", "--entity", "vendor"],
        ["--help"],
    ]


def test_top_level_help_lists_identity_commands() -> None:
    result = CliRunner().invoke(main.app, ["--help"], terminal_width=300)

    assert result.exit_code == 0
    for command in ("extract", "sync-identities", "create-user"):
        assert command in _plain(result.stdout)


def test_similar_products_needs_the_full_extraction(monkeypatch) -> None:
    received: dict[str, object] = {}

    async def fake_run(*args: object, **kwargs: object) -> None:
        received.update(kwargs)

    monkeypatch.setattr(main, "_run_cli", fake_run)
    base = ["extract", "--database-url", "sqlite:///test.db", "--similar-products"]
    refused = CliRunner().invoke(main.app, base + ["--extraction", "product"])
    assert refused.exit_code != 0 and "--extraction all" in _plain(refused.output)
    accepted = CliRunner().invoke(main.app, base + ["--extraction", "all"])
    assert accepted.exit_code == 0 and received == {"collect_related": True}


def test_worker_treats_sigterm_like_ctrl_c(monkeypatch) -> None:
    """`docker stop` sends SIGTERM: the worker must stop as on Ctrl-C, so the
    running job is recorded as stopped (Worker.execute handles KeyboardInterrupt)."""
    import signal

    import main

    with pytest.raises(KeyboardInterrupt):
        main._stop_on_sigterm(signal.SIGTERM, None)

    installed = {}
    monkeypatch.setattr(main.signal, "signal", lambda signum, handler: installed.setdefault(signum, handler))

    class _Worker:
        def __init__(self, *args) -> None:
            pass

        def run_forever(self, poll_seconds: float) -> None:
            installed[signal.SIGTERM](signal.SIGTERM, None)

    import jobs.worker
    import identity.sync

    monkeypatch.setattr(jobs.worker, "Worker", _Worker)
    monkeypatch.setattr(identity.sync, "session_factory_for", lambda url: None)
    monkeypatch.setattr(main, "configure_logging", lambda *a, **k: None)
    result = CliRunner().invoke(main.app, ["worker", "--database-url", "sqlite://"])
    assert result.exit_code == 0 and "Worker stopped." in result.output
