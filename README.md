# PyMarket-Scrapper

[![Tests](https://github.com/VicourtBitt/pymarket-scrapper/actions/workflows/tests.yml/badge.svg)](https://github.com/VicourtBitt/pymarket-scrapper/actions/workflows/tests.yml)

PyMarket-Scrapper is a proof-of-concept, configuration-driven framework for
marketplace web scraping and ETL. It separates extraction, transformation, and
loading so marketplace-specific crawlers can stream typed product records into
reusable pipeline stages and a database sink. The current executable workflow
is Amazon-focused and is not presented as production-ready.

## Capabilities

- Async Playwright extraction for Amazon search results, product details and
  "customers also viewed" recommendations (`AmazonCrawler`), and for seller
  profiles with phones/emails and paginated storefront catalogs
  (`AmazonVendorCrawler`).
- An anti-block layer: polite random delays, retries with exponential
  backoff, robot-check detection, proxy rotation and `playwright-stealth`.
- YAML configuration for marketplace URLs, selectors, sort values, number
  locale, browser context and network behaviour.
- Pydantic models for extracted product and vendor data.
- Streaming async pipeline stages for deduplication and DuckDB-backed SQL
  filtering.
- SQLAlchemy persistence with PostgreSQL upserts through `PostgreSQLSink`.
- Alembic migrations for extraction runs, searches, products, vendors, and
  product observations; every CLI job is recorded as an extraction run.
- Sphinx API and architecture documentation under `docs/`.

Mercado Livre crawlers are registered placeholders that raise
`NotImplementedError`; they do not provide a live workflow yet.

## Architecture and workflow

`main.py` only wires dependencies; `pipeline.workflow.ExtractionWorkflow`
runs the job:

1. Load and validate `configs/<marketplace>.yml`, then pick the crawler pair
   for its `marketplace` family from `crawlers.registry`.
2. Open an extraction run and search in the database (`PostgreSQLSink`).
3. Stream search results from the product crawler through `Pipeline` stages:
   title filter, `Deduplicator`, detail-page enrichment, and `SQLFilter`.
   Detail and vendor pages use a second browser page so search pagination is
   never navigated away.
4. Resolve each vendor once per run through `VendorResolver` (shared by every
   mode), upserting vendors and products and recording one observation per
   loaded search product.
5. Optionally scan resolved vendor storefronts and upsert unique catalog
   products, then close the run with its counters.

The crawler and pipeline stages use async iterators, so the complete result set
does not need to be held in memory. See the [architecture guide](docs/architecture.rst)
and [API reference](docs/api.rst) for the module-level details.

## Repository layout

| Path | Purpose |
| --- | --- |
| `main.py` | Typer CLI and dependency wiring |
| `crawlers/` | Product/vendor crawler contracts, implementations, and the marketplace registry |
| `pipeline/` | Pipeline engine, stages, workflow orchestration, normalization, and the PostgreSQL sink |
| `models/` | Pydantic contracts, configuration loading, and SQLAlchemy models |
| `configs/` | Marketplace YAML configuration, including Amazon selectors |
| `alembic/` | Database migration configuration and revisions |
| `identity/` | Identity resolution: external source, scoring, sync and review actions |
| `jobs/` | Job queue, schedules and the worker for runs started from the interface |
| `review_app/` | Flask app: identity review (queue, comparison, history, users) and data browsing (products, vendors, runs) |
| `db_init/` | PostgreSQL container init script creating the application role |
| `tests/` | Unit and workflow tests |
| `docs/` | Sphinx setup, architecture, setup, and API documentation |

## Prerequisites

- Python 3.10 or newer.
- A PostgreSQL database reachable through a SQLAlchemy connection URL for a
  live run.
- Chromium browser binaries for Playwright. The Sphinx build and unit tests do
  not require a live browser, network access, or a database connection.

## Installation

From the repository root, create an environment and install the pinned project
dependencies:

```bash
python -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
python -m playwright install chromium
```

On a system where Playwright reports missing operating-system libraries, use
the platform-specific browser dependency instructions from Playwright.

## Configuration

The canonical marketplace configuration filename is
`configs/<marketplace>.yml`. Selectors, the base URL, and query/sort parameter
names belong in YAML rather than crawler code:

```python
from pathlib import Path
from models.config import MarketplaceConfig

config = MarketplaceConfig.from_marketplace("amazon", Path("configs"))
```

The application loads a local `.env` file when present and does not override
environment variables that are already set.

| Variable | Default | Description |
| --- | --- | --- |
| `MARKETPLACE` | `amazon` | Marketplace key used to select the YAML file |
| `MARKETPLACE_CONFIG_DIR` | `configs` | Directory containing marketplace YAML files |
| `DATABASE_URL` | none | Required SQLAlchemy connection URL |
| `PRODUCT_TITLE_CONTAINS` | none | Optional case-insensitive title substring. Product and vendor/all detail workflows filter search results before opening product pages; product-only search results are preserved. |
| `LOG_DIRECTORY` | `logs` | Directory used by application logging |
| `LOG_LEVEL` | `INFO` | Python logging level used by the CLI, such as `DEBUG`, `INFO`, or `WARNING` |

Per-marketplace number formats and browser settings live in the YAML too:

```yaml
locale:
  decimal_separator: ","
  thousands_separator: "."
  currency_fallback: BRL
browser:
  user_agent: "Mozilla/5.0 ..."
  viewport_width: 1280
  viewport_height: 720
```

### Diagnostic logs

The CLI configures the `pymarket_scrapper` logger and writes normal output and
rotating diagnostic files under `LOG_DIRECTORY` (default: `logs`). Set the
standard `LOG_LEVEL` environment variable when a more or less detailed run is
needed, for example:

```bash
LOG_LEVEL=DEBUG LOG_DIRECTORY=logs python main.py \
  --extraction vendor --search "garden seeds" --headless
```

Vendor and product detail stage messages identify navigation, selector
inspection, extracted-field presence, normalization, and persistence. Sensitive
seller values such as CNPJ, phone numbers, and email addresses are intentionally
not written to the logs; marketplace page URLs may be included to identify the
page where processing stopped.

## Database and migrations

For local development, `docker compose up -d postgres` starts only PostgreSQL 16
(see "Run the web app and a worker" for the whole stack). On the
first start (empty volume) `db_init/01-create-app-role.sh` creates the
`APP_DB_USER` role (default `pymarket_scrapper`), a non-superuser that owns the
`DB_NAME` database; point `DATABASE_URL` at that role. `DB_USER`/`DB_PASS` are
the administrative superuser and are only needed for initialization. See
`.env.example`.

The persistence layer targets PostgreSQL through SQLAlchemy. Apply the checked-in
Alembic revision after setting `DATABASE_URL` (or `DB_USER`, `DB_PASS`, and
`DB_NAME`) in the environment:

```bash
alembic upgrade head
```

The revisions create vendor, product, extraction-run, extraction-search,
and product-observation tables. Products and vendors are identified per
marketplace configuration (`(marketplace, product_id)` and
`(marketplace, vendor_id)`), so `amazon_br.yml` and `amazon_us.yml` can store
the same ASIN or seller ID independently.

Upgrading an existing database to revision `0004_marketplace_scoped_identity`
assigns each vendor the marketplace of the products that reference it (copying
vendors shared by several marketplaces). If unreferenced vendors exist and the
database holds more than one marketplace, name their marketplace explicitly:

```bash
alembic -x default_marketplace=amazon upgrade head
```\n\nReview `alembic.ini` and `alembic/env.py` for
the repository's migration connection behavior before running it against a
shared database.

## Run the application

The executable is a Typer CLI. Set a SQLAlchemy PostgreSQL URL (or pass
`--database-url`) and execute it from the repository root:

```bash
export DATABASE_URL='postgresql+psycopg2://user:password@localhost:5432/database'
python main.py --search "sementes para plantar" --limit 50 --headless
```

This command performs live marketplace requests and writes data to the
configured database. The default `product` extraction persists deduplicated
search products without opening product or vendor detail pages. Use
`--extraction vendor` to persist only vendors,
or `--extraction all` to additionally crawl storefront catalog products.
`--storefront-products` enables catalog processing for vendor/all modes and is
ignored by product mode, and
`--recursive-vendors` backfills persisted products whose `vendor_id` is NULL.
Other options include `--marketplace`, `--sort-strategy`, `--limit`,
`--product-title-contains`, and `--no-headless`. The title filter defaults to
`PRODUCT_TITLE_CONTAINS`; an explicitly supplied CLI value takes precedence,
and an empty or whitespace-only value disables filtering.

```bash
python main.py --extraction all --search "garden seeds" --storefront-products
python main.py --extraction all --search "garden seeds" --similar-products
python main.py --recursive-vendors --database-url "$DATABASE_URL"
```

`--similar-products` (only with `--extraction all`) also saves each product's
"customers also viewed" recommendations, skipping sponsored items; they appear
on the product's page in the web app.

### Avoiding blocks

Every page load waits a random delay, is retried with growing waits on network
errors, and is checked against the marketplace's robot-check patterns (the
`network:` section of `configs/<marketplace>.yml`). A robot check that
persists after the configured attempts stops the run with a clear message.
To spread load over several addresses, set proxies in the environment (never
in YAML); with two or more, a robot check switches to the next one:

```bash
export SCRAPER_PROXIES='http://user:pass@proxy1:3128,http://user:pass@proxy2:3128'
```

Unit tests drive `ExtractionWorkflow` with fake crawlers and sinks, without
launching a browser or connecting to a database.

## Identity resolution and review

Scraped vendors and products can be linked to records in an external database
(for example an ERP), filling `vendors.external_id` and
`products.external_product_id`. The external target table, column mapping,
scoring signals and thresholds are configured in `configs/identity/*.yml`; the
examples there must be adapted to your tables. The external database is only
read, so give `EXTERNAL_DATABASE_URL` read-only credentials.

```bash
alembic upgrade head
python main.py sync-identities --entity vendor --dry-run   # preview scores
python main.py sync-identities --entity vendor
```

Clear matches (by default ≥ 95%, a clear lead over the runner-up, and a CNPJ
on both sides) are linked automatically; the rest wait for an analyst. A sync
never changes a decision made by a person.

The review interface is a Flask app:

```bash
python main.py create-user --username admin --admin       # first account
export REVIEW_SECRET_KEY="$(python -c 'import secrets; print(secrets.token_hex(32))')"
flask --app review_app run                                # local; use HTTPS + gunicorn in production
```

The same app also has a read-only **data section**: searchable product and
vendor tables (with "no price" / "no vendor" filters and CSV export), a page
per product with its details and price-history chart, a page per vendor with
its products, and the recent extraction runs and identity syncs.

Users with the run permission can also **start extractions and ERP matching
from the Runs page** and set up **daily or weekly schedules**, without the
terminal. The web app only queues these jobs; a worker process runs them:

```bash
python main.py worker
```

### Run the web app and a worker

**With Docker** (PostgreSQL, migrations, the web app and one worker):

```bash
cp .env.example .env    # set DB_PASS, APP_DB_PASS and REVIEW_SECRET_KEY
docker compose up -d --build
docker compose run --rm web python main.py create-user --username admin --admin
```

The app is then on <http://localhost:8000>. Inside the stack the database
URL is built from `APP_DB_USER`, `APP_DB_PASS` and `DB_NAME` (the `DATABASE_URL`
in `.env` is for running from the host), so URL-encode characters such as
`@ : / %` in `APP_DB_PASS`, or avoid them. Ports are bound to this machine
only; set `WEB_BIND=0.0.0.0` (and `WEB_PORT`) to serve other machines, ideally
behind HTTPS. To use plain HTTP from another machine, set
`REVIEW_SECURE_COOKIES=false`. Logs go to the `logs` volume
(`docker compose logs -f worker` also shows them).

**Without Docker** (Python, the requirements and Chromium installed, the
database reachable):

```bash
scripts/run_stack.sh
```

It applies pending migrations, then starts the web app (gunicorn on
`127.0.0.1:8000`; `WEB_BIND`/`WEB_PORT` change it) and one worker, reading
`.env`. Ctrl-C stops both, and if either one exits the other is stopped too.

Stopping the worker (`docker compose stop`, Ctrl-C) records the job it was
running as stopped, so it can be started again from the Runs page.

Administrators grant the permission on the Users page. See the "Running
extractions from the interface" page of the Sphinx docs for limits and
details.

Set `REVIEW_SECURE_COOKIES=false` only for local HTTP testing. Analysts compare
each scraped record with its candidates field by field, accept one, reject
candidates or mark "none of these"; admins manage accounts. Every decision is
recorded in the history.

## Test

Run the test suite from the repository root:

```bash
python -m pytest
```

The tests include crawler, configuration, pipeline, persistence, logging,
workflow, identity-resolution, web-app and job coverage. Live marketplace
scripts under `scripts/` may require network access and browser setup; they
are separate from the standard test suite.

**PostgreSQL integration tests** (migrations match the models, sink upserts,
a sync through a select-only login, read-only external connections, concurrent
reviews and job claims) run when `TEST_DATABASE_URL` points at a PostgreSQL
server where the user may create databases and roles; otherwise they are
skipped:

```bash
TEST_DATABASE_URL=postgresql://postgres:postgres@localhost:5432/postgres python -m pytest
```

**Identity-resolution quality** is measured on a labelled test set
(`tests/fixtures/identity_golden`: ERP suppliers and scraped vendors with the
known right answer, including traps such as homonyms, branch offices and
formatting differences). The report shows wrong links, automation and recall,
and compares threshold settings:

```bash
python scripts/evaluate_identity.py                                # reference configuration
python scripts/evaluate_identity.py --config-dir configs/identity  # the vendor configuration (generic example)
```

GitHub Actions (`.github/workflows/tests.yml`) runs all tests against a
PostgreSQL 16 service on every push and pull request, publishes the quality
report on the run's summary page, and fails on any wrong automatic link.

## Build the documentation

Build the local Sphinx HTML site with warnings treated as errors:

```bash
python -m sphinx -W -b html docs docs/_build/html
```

Open `docs/_build/html/index.html` to view it. The documentation build imports
project modules but does not launch a browser, access the network, or connect
to a database. The detailed guides are [Setup](docs/setup.rst),
[Architecture](docs/architecture.rst), and [API](docs/api.rst).

## Current status and limitations

This repository is an evolving POC. The Amazon path is the only live
workflow; Mercado Livre extraction remains planned. Marketplace selectors and
robot-check patterns can change independently of this codebase, so live
extraction may require YAML updates; the robot-check, "also viewed" and
contact selectors in particular still need confirming on live pages. See
section 9 of `ARCHITECTURE_ROADMAP.md` for what remains.

## License

Released under the [MIT License](LICENSE). The license covers this code only:
anyone running the scraper remains responsible for following each
marketplace's terms of use.
