"""Typer entry point: build dependencies and run one ``ExtractionWorkflow``."""

import asyncio
import hashlib
import logging
import os
import signal
from pathlib import Path
from typing import TYPE_CHECKING, Optional

import typer
from playwright.async_api import async_playwright

from crawlers import crawler_classes
from crawlers.session import BrowserSession, proxies_from_env
from include import LocalizedSanitization, configure_logging, load_environment
from models import ExtractionRunRequest, ProductItem
from models.config import MarketplaceConfig, ProductFilter
from pipeline import ExtractionMode, ExtractionWorkflow, PostgreSQLSink, SQLFilter

if TYPE_CHECKING:
    from identity import SyncResult

app = typer.Typer(help="Extract marketplace products and vendors.")


def _cli_product_filter(product_title_contains: Optional[str] = None) -> ProductFilter:
    """Build the CLI title filter, preferring an explicitly supplied value."""
    configured_title = (
        product_title_contains
        if product_title_contains is not None
        else os.getenv("PRODUCT_TITLE_CONTAINS")
    )
    title_contains = configured_title.strip() if configured_title else None
    return ProductFilter(title_contains=title_contains or None)


def _configured_log_level() -> int:
    """Return the requested logging level, falling back safely to INFO."""
    configured = os.getenv("LOG_LEVEL", "INFO").strip().upper()
    level = getattr(logging, configured, logging.INFO)
    return level if isinstance(level, int) else logging.INFO


def _run_request(
    marketplace: str,
    config: MarketplaceConfig,
    extraction: ExtractionMode,
    storefront_products: bool,
    recursive_vendors: bool,
    product_filter: ProductFilter,
    source: str = "cli",
    requested_by: Optional[str] = None,
) -> ExtractionRunRequest:
    """Describe this job for the ``extraction_runs`` table."""
    config_json = config.model_dump_json() if hasattr(config, "model_dump_json") else ""
    return ExtractionRunRequest(
        marketplace=marketplace,
        source=source,
        requested_by=requested_by,
        config_hash=hashlib.sha256(config_json.encode("utf-8")).hexdigest(),
        metadata={
            "extraction": extraction.value,
            "storefront_products": storefront_products,
            "recursive_vendors": recursive_vendors,
            "product_title_contains": product_filter.title_contains,
        },
    )


async def _run_cli(
    extraction: ExtractionMode,
    search: str,
    limit: int,
    marketplace: str,
    sort_strategy: Optional[str],
    recursive_vendors: bool,
    storefront_products: bool,
    headless: bool,
    database_url: str,
    product_title_contains: Optional[str] = None,
    source: str = "cli",
    requested_by: Optional[str] = None,
    collect_related: bool = False,
) -> None:
    """Build the workflow dependencies and execute one extraction job.

    ``source`` is recorded on the extraction run (``job:<id>`` for jobs started
    from the interface, so the worker can link the run back to its job).
    """
    logger = configure_logging(
        os.getenv("LOG_DIRECTORY", "logs"), level=_configured_log_level()
    )
    config = MarketplaceConfig.from_marketplace(
        marketplace, Path(os.getenv("MARKETPLACE_CONFIG_DIR", "configs"))
    )
    classes = crawler_classes(config, marketplace)
    sink = PostgreSQLSink(database_url, marketplace=marketplace)
    product_filter = _cli_product_filter(product_title_contains)
    sql_filter = SQLFilter[ProductItem](model_class=ProductItem, filters=product_filter)
    try:
        async with async_playwright() as playwright:
            # Proxies (SCRAPER_PROXIES), stealth and rotation on blocks.
            browser = BrowserSession(
                playwright, config.browser, config.network, headless=headless,
                proxies=proxies_from_env(),
            )
            await browser.start()
            try:
                # Search pagination keeps its own page; detail and vendor
                # requests navigate a second page while the search is paused.
                search_page = await browser.new_page()
                detail_page = await browser.new_page()
                sanitizer = LocalizedSanitization.from_locale(config.locale)
                workflow = ExtractionWorkflow(
                    crawler=classes.crawler(search_page, sanitizer, config),
                    detail_crawler=classes.crawler(detail_page, sanitizer, config),
                    vendor_crawler=classes.vendor_crawler(detail_page, sanitizer, config),
                    sink=sink,
                    sql_filter=sql_filter,
                    product_filter=product_filter,
                    logger=logger,
                    collect_related=collect_related,
                )
                await workflow.run(
                    extraction,
                    search,
                    limit=limit,
                    sort_strategy=sort_strategy,
                    storefront_products=storefront_products,
                    recursive_vendors=recursive_vendors,
                    run_request=_run_request(
                        marketplace, config, extraction, storefront_products,
                        recursive_vendors, product_filter, source, requested_by,
                    ),
                )
                logger.info("CLI workflow complete; beginning browser cleanup")
            finally:
                await browser.close()
    finally:
        sql_filter.close()
        sink.close()


@app.command("extract")
def cli(
    extraction: ExtractionMode = typer.Option(ExtractionMode.PRODUCT, "--extraction"),
    search: str = typer.Option("sementes multi", "--search"),
    limit: int = typer.Option(50, "--limit", min=1),
    marketplace: str = typer.Option("amazon", "--marketplace", envvar="MARKETPLACE"),
    sort_strategy: Optional[str] = typer.Option(None, "--sort-strategy"),
    recursive_vendors: bool = typer.Option(False, "--recursive-vendors"),
    storefront_products: bool = typer.Option(False, "--storefront-products"),
    headless: bool = typer.Option(False, "--headless/--no-headless"),
    database_url: Optional[str] = typer.Option(
        None, "--database-url", envvar="DATABASE_URL"
    ),
    similar_products: bool = typer.Option(
        False, "--similar-products",
        help="Also save the 'customers also viewed' products of each product (with --extraction all).",
    ),
    product_title_contains: Optional[str] = typer.Option(
        None,
        "--product-title-contains",
        help=(
            "Filter products by a case-insensitive title substring. "
            "Defaults to PRODUCT_TITLE_CONTAINS; an empty value disables filtering."
        ),
    ),
) -> None:
    """Run an extraction job; all network and database work is deferred to execution."""
    if not database_url:
        raise typer.BadParameter("DATABASE_URL or --database-url is required")
    if similar_products and extraction is not ExtractionMode.ALL:
        raise typer.BadParameter("--similar-products needs --extraction all (it reads product pages)")
    try:
        asyncio.run(_run_cli(
            extraction, search, limit, marketplace, sort_strategy,
            recursive_vendors, storefront_products, headless, database_url,
            product_title_contains, collect_related=similar_products,
        ))
    except Exception as exc:
        logging.getLogger("pymarket_scrapper.cli").exception("CLI extraction failed")
        raise typer.Exit(code=1) from exc


def _identity_sync(
    entity: str,
    marketplace: Optional[str],
    limit: Optional[int],
    dry_run: bool,
    force: bool,
    database_url: str,
    config_dir: Path,
) -> "SyncResult":
    from identity import ExternalSource, IdentitySync, load_identity_config
    from identity.sync import session_factory_for

    config = load_identity_config(entity, config_dir)
    external_url = os.getenv(config.connection_env)
    if not external_url:
        raise typer.BadParameter(
            f"{config.connection_env} must hold the external database URL (read-only credentials)"
        )
    source = ExternalSource(config, external_url)
    try:
        return IdentitySync(session_factory_for(database_url), config, source).run(
            marketplace=marketplace, limit=limit, dry_run=dry_run, force=force
        )
    finally:
        source.close()


@app.command("sync-identities")
def sync_identities(
    entity: str = typer.Option(..., "--entity", help="vendor or product"),
    marketplace: Optional[str] = typer.Option(None, "--marketplace"),
    limit: Optional[int] = typer.Option(None, "--limit", min=1),
    dry_run: bool = typer.Option(False, "--dry-run", help="Score and print; write nothing."),
    force: bool = typer.Option(
        False, "--force", help="Re-score automatic decisions even when local data is unchanged."
    ),
    database_url: Optional[str] = typer.Option(None, "--database-url", envvar="DATABASE_URL"),
    config_dir: Path = typer.Option(
        Path("configs/identity"), "--config-dir", envvar="IDENTITY_CONFIG_DIR"
    ),
) -> None:
    """Match local records against the external database (read-only)."""
    if not database_url:
        raise typer.BadParameter("DATABASE_URL or --database-url is required")
    configure_logging(os.getenv("LOG_DIRECTORY", "logs"), level=_configured_log_level())
    try:
        result = _identity_sync(entity, marketplace, limit, dry_run, force, database_url, config_dir)
    except typer.BadParameter:
        raise
    except Exception as exc:
        logging.getLogger("pymarket_scrapper.cli").exception("Identity sync failed")
        raise typer.Exit(code=1) from exc
    for preview in result.previews:
        top = ", ".join(f"{key} ({score:.1f}%)" for key, score in preview.top) or "-"
        typer.echo(f"{preview.marketplace}/{preview.local_id}: {preview.state}  {top}")
    summary = ", ".join(f"{name}={count}" for name, count in sorted(result.counts.items()))
    typer.echo(f"{'[dry run] ' if dry_run else ''}{entity}: {summary or 'nothing to do'}")


@app.command("create-user")
def create_user_command(
    username: str = typer.Option(..., "--username"),
    admin: bool = typer.Option(False, "--admin"),
    password: str = typer.Option(
        ..., "--password", prompt=True, hide_input=True, confirmation_prompt=True,
        envvar="REVIEW_USER_PASSWORD",
    ),
    database_url: Optional[str] = typer.Option(None, "--database-url", envvar="DATABASE_URL"),
) -> None:
    """Create a review-application account (the first one should be --admin)."""
    from identity.sync import session_factory_for
    from identity.users import UserError, create_user

    if not database_url:
        raise typer.BadParameter("DATABASE_URL or --database-url is required")
    with session_factory_for(database_url)() as session:
        try:
            user = create_user(session, username, password, is_admin=admin)
        except UserError as exc:
            raise typer.BadParameter(str(exc)) from exc
    typer.echo(f"Created {'admin ' if user.is_admin else ''}user {user.username}")


def _stop_on_sigterm(signum: int, frame: object) -> None:
    raise KeyboardInterrupt


@app.command("worker")
def worker_command(
    once: bool = typer.Option(False, "--once", help="Run at most one job, then exit."),
    poll_seconds: float = typer.Option(10.0, "--poll-seconds", min=1),
    database_url: Optional[str] = typer.Option(None, "--database-url", envvar="DATABASE_URL"),
) -> None:
    """Run jobs started from the web interface and queue due schedules."""
    from identity.sync import session_factory_for
    from jobs.worker import Worker

    if not database_url:
        raise typer.BadParameter("DATABASE_URL or --database-url is required")
    configure_logging(os.getenv("LOG_DIRECTORY", "logs"), level=_configured_log_level())
    worker = Worker(session_factory_for(database_url), database_url)
    # `docker stop`, systemd and the start script send SIGTERM: treat it like
    # Ctrl-C, so the running job is recorded as stopped instead of left running.
    signal.signal(signal.SIGTERM, _stop_on_sigterm)
    if once:
        ran = worker.tick()
        typer.echo("Ran one job." if ran else "No job waiting.")
        return
    try:
        worker.run_forever(poll_seconds)
    except KeyboardInterrupt:
        typer.echo("Worker stopped.")


_TOP_LEVEL_FLAGS = {"--help", "-h", "--install-completion", "--show-completion"}


def main() -> None:
    """Entry point; ``python main.py --search ...`` still runs ``extract``."""
    import sys

    load_environment()
    arguments = sys.argv[1:]
    if arguments and arguments[0].startswith("-") and arguments[0] not in _TOP_LEVEL_FLAGS:
        arguments = ["extract", *arguments]
    app(args=arguments)


if __name__ == "__main__":
    main()
