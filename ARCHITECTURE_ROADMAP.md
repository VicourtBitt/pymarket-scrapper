# Architectural Roadmap & Next Steps
**Target Audience:** Technical Leader Agent / Development Team
**Project:** Modular Asynchronous Web Scraping & ETL Framework
**Core Stack:** Async Python, Playwright, DuckDB, SQLAlchemy, Pydantic, Typer, Docker (PostgreSQL).

## 1. Project Philosophy & Constraints
To maintain a scalable, enterprise-grade framework, all code must adhere to the following principles:
- **Declarative Configuration:** NO hardcoded CSS/XPath selectors or URL parameters in Python code. All UI definitions must live in `configs/*.yaml` and be loaded dynamically via `MarketplaceConfig` (Pydantic).
- **Streaming ETL Pattern:** Use `AsyncIterator` (`yield`) to pass data through the pipeline. Do not load massive lists of dictionaries into memory.
- **Dependency Injection:** Inject utilities (like `LocalizedSanitization`, `MarketplaceConfig`, `Playwright Page`) into crawlers.
- **Single Responsibility:** A class should do one thing. Search extraction and Vendor extraction must be separated into distinct crawler classes.

---

## 2. Current State (What is already built)
- **Models (`models/`):** Pydantic contracts (`ProductItem`, `VendorProfile`, `MarketplaceConfig` with locale, browser and network sections) and SQLAlchemy tables managed by Alembic (migrations 0001-0009).
- **Extraction (`crawlers/`):** `BaseCrawler` (search + product detail + "also viewed" carousels) and `BaseVendorCrawler` (seller profile with contacts + paginated storefront) contracts, Amazon implementations, a marketplace registry, and the anti-block layer (`crawlers/page.py`, `crawlers/session.py`).
- **Transformation (`pipeline/`):** `Pipeline` with `Deduplicator`, title filter, detail enrichment and the DuckDB `SQLFilter`; `ExtractionWorkflow` drives every mode; `normalization` builds products and validated vendor profiles.
- **Loading (`pipeline/db_sink.py`):** `PostgreSQLSink` with marketplace-scoped upserts that keep vendor links, first-seen dates and earlier details, extraction runs/searches/observations, and product relations.
- **Identity resolution (`identity/`):** read-only, engine-agnostic matching against an external database, with the Flask review app (§6).
- **Web app (`review_app/`):** review queue, data browsing (products, vendors, runs, price history, also-viewed), jobs and schedules, users with run permission and sign-in lockout (§7).
- **Quality (§8):** labelled identity test set with a quality gate, PostgreSQL integration tests, CI on every push.

---

## 3. Immediate Next Steps (Sprint 1)

### 3.0 Extraction persistence schema (implemented)
SQLAlchemy declarative models now define extraction runs/searches, canonical
marketplace-scoped products, and immutable product observations. Identifiers
remain strings for compatibility with `ProductItem` and the existing sink;
schema evolution is managed by Alembic rather than
`Base.metadata.create_all()`. **Run lifecycle (implemented):** `PostgreSQLSink`
records each CLI job as an `ExtractionRun` with one `ExtractionSearch`, and
every product loaded by the search pipeline as a `ProductObservation`.

### 3.1. Delegated Vendor Extraction & Hashmap Deduplication
**Goal:** Extract vendor details without making duplicate HTTP requests for products sold by the same vendor.
*   **Architecture:**
    *   Create a specific `BaseVendorCrawler` and `AmazonVendorCrawler`.
    *   Implement an in-memory Hashmap (`vendor_cache = {}`) inside the orchestrator.
    *   **Flow:** Extract Product -> Check `vendor_id` in `vendor_cache`. If MISSING -> delegate `page` to `AmazonVendorCrawler.extract_profile(url)` -> UPSERT vendor -> Cache Vendor ID -> UPSERT Product.

    > **Implemented:** `AmazonVendorCrawler` extracts vendor info and storefront
    > catalogs; `pipeline.workflow.VendorResolver` holds the per-run vendor cache
    > shared by every mode. Vendor contacts are extracted with YAML
    > `contact_patterns` through `RegexExtractor` and normalized by the shared
    > `LocalizedSanitization` (E.164 phones); `VendorProfile` is the validated
    > vendor contract built by `normalize_vendor`.

### 3.2. Formalize the Pipeline Interface
**Goal:** Replace the manual chaining in `main.py` with a declarative pipeline engine.
*   **Architecture:** 
    *   Create a `Pipeline` class in `pipeline/engine.py`.
    *   Allow adding stages: `pipeline.add_step(Deduplicator).add_step(SQLFilter).set_sink(PostgreSQLSink)`.
    *   Implement an `async def run(stream)` method to automatically pipe generators through the registered steps.

    > **Implemented:** `Pipeline` accepts `Stage` objects or async-generator
    > functions and returns `PipelineStats`; `ExtractionWorkflow` composes it
    > for every CLI mode and `main.py` only wires dependencies.

---

## 4. Medium-Term Roadmap (Sprint 2)

### 4.1. CLI Orchestration via Typer
**Goal:** Run the framework natively from the terminal without editing Python scripts.
*   **Architecture:**
    *   Integrate `Typer` into `main.py`.
    *   Define arguments: `--search`, `--limit`, `--marketplace` (e.g., "amazon"), `--sort-strategy` (e.g., "best_sellers").
    *   Map the `--marketplace` argument to `MarketplaceConfig.from_marketplace(name)` using the Factory Method pattern.

    > **Implemented:** `--marketplace` loads `configs/<name>.yml`, and the YAML
    > `marketplace` family selects the crawler classes from `crawlers.registry`.

### 4.2. Database Production Readiness
**Goal:** Make the PostgreSQL persistence layer safe for production evolution.
*   **Architecture:**
    *   Remove `Base.metadata.create_all()` from `db_sink.py`.
    *   Initialize **Alembic** (`alembic init`) to manage database schema migrations.
    *   Implement Docker Init Scripts (`db_init/init.sql`) to strictly define the `pymarket_scrapper` user role and database creation.

    > **Implemented** as `db_init/01-create-app-role.sh` (a shell script so the
    > password comes from `APP_DB_PASS` instead of being committed).
    > Product and vendor identities are scoped to the marketplace
    > (`(marketplace, product_id)` / `(marketplace, vendor_id)`, migration 0004),
    > so several marketplace configurations can share IDs such as ASINs.

---

## 5. Long-Term Roadmap (Sprint 3)

### 5.1. Network Middleware (Anti-Bot Resilience)
**Goal:** Prevent IP bans when scaling the scraper.
*   **Architecture:**
    *   Implement a proxy rotation middleware injected into the Playwright context setup.
    *   Implement automatic retries with exponential backoff for failed network requests or captchas.
    *   Integrate `playwright-stealth`.

    > **Implemented:** every page load goes through `PageHelpers._navigate`
    > (random polite delay, retries with exponential backoff and jitter,
    > YAML-configured robot-check detection, `BlockedError` when retries run
    > out). `BrowserSession` launches Chromium with the anti-automation flag,
    > applies `playwright-stealth`, rotates user agents and proxies
    > (`SCRAPER_PROXIES`) and switches proxy on a robot check; crawlers get
    > `ManagedPage` handles that survive the switch. Pagination navigates by
    > URL so blocked pages can be retried. Still open: confirm the Amazon
    > robot-check patterns and selectors on live pages, and a real proxy pool.

---

## 6. Identity Resolution & Review (Sprint 4)

> **Implemented** (steps 1-3 of §6.6): `identity/`, `review_app/`, migration
> 0005, `sync-identities` and `create-user`. Differences from the design below:
> the review screens use plain forms with redirect-after-post (each decision
> opens the next record) instead of htmx; names use the stricter `fuzzy_name`
> comparer; automatic links also need `min_auto_evidence` (by default the CNPJ
> on both sides), so name-only matches always go to review; and once a person
> has acted on a record, a sync never decides it automatically.

**Goal:** Link scraped vendors and products to their records in an external
database (for example the ERP), filling `vendors.external_id` and
`products.external_product_id`. Matches are scored with a confidence
percentage. Clear matches are linked automatically; uncertain or ambiguous ones
go to a review queue where an analyst decides in a Flask web interface.

### 6.0. Principles
- **Read-only on the external database.** The resolver only runs `SELECT`s,
  with credentials that cannot write. Nothing is ever written to the ERP.
- **Engine-agnostic.** The external database is a SQLAlchemy URL
  (`postgresql://`, `mssql+pyodbc://`, `oracle+oracledb://`, `mysql+pymysql://`).
  Queries use only portable constructs; engine-specific speedups are optional
  plug-ins with a portable fallback.
- **Declarative.** Target tables, column mappings, signals, weights and
  thresholds live in YAML (no table or column names in Python), following §1.
- **People have the last word.** A person's decision is never overwritten by
  a later sync, and rejected candidates are never offered again.
- **Traceable.** Every link records how it was made (automatic or by a
  person), by whom, when, and with which score and signals.

### 6.1. Configuration (`configs/identity/<entity>.yml`)
One target table per entity (each entity has a single `external_id` column).

```yaml
entity: vendor                       # vendor | product
connection_env: EXTERNAL_DATABASE_URL
target:
  schema: erp
  table: suppliers
  key: supplier_code                 # becomes vendors.external_id
  fields:                            # local field -> external column
    cnpj: tax_id
    name: legal_name
    trade_name: trade_name
    phone: phone
narrowing:                           # run in order until max_candidates
  - {strategy: exact, field: cnpj, normalize: digits, variants: [raw, formatted_cnpj]}
  - {strategy: prefix, field: name, normalize: casefold_unaccent, length: 6}
  - {strategy: tokens, field: name, normalize: casefold_unaccent, min_token_length: 4}
signals:                             # field comparers and weights (0-1 each)
  cnpj:  {comparer: exact, normalize: digits, weight: 0.6, decisive: true}
  name:  {comparer: fuzzy_token_set, weight: 0.3}
  phone: {comparer: exact, normalize: digits, weight: 0.1}
thresholds:
  auto_accept: 95                    # % needed to link without review
  review_floor: 60                   # candidates below this are discarded
  ambiguity_margin: 10               # top must beat the runner-up by this to auto-link
max_candidates: 5
```

Products follow the same format (for example EAN/GTIN from the detail-page
table as a decisive signal, then brand/model, title similarity, price proximity).

### 6.2. Resolver components (`identity/`)
- **`ExternalSource`**: read-only engine built from `connection_env`; reflects
  the target table at runtime (no model per ERP) and runs narrowing queries.
- **Normalizers**: `digits`, `casefold`, `casefold_unaccent`, whitespace
  collapse. They run in Python so results do not depend on the engine.
- **Narrowing strategies**: produce a bounded shortlist, never a table scan.
  - `exact`: equality on the column; `variants` query several stored
    formats (we cannot add a normalized column to the ERP).
  - `prefix` / `tokens`: `lower(column) LIKE :pattern` with escaped values.
  - Optional plug-in `pg_trgm` (PostgreSQL `similarity()` with the GIN index):
    used only when the dialect is PostgreSQL and the extension is enabled.
- **Scorers**: `exact`, `fuzzy_token_set` (rapidfuzz), `numeric_proximity`.
  The score is the weighted mean of the signals that both sides have, as a
  percentage, with a per-signal breakdown stored for the UI. A `decisive`
  signal that matches exactly sets the score to 100; a decisive signal that
  conflicts (both present, different) caps it below `auto_accept`.
- **Decision policy**:
  - top ≥ `auto_accept` and top − runner-up ≥ `ambiguity_margin` → linked (automatic);
  - top ≥ `review_floor` → pending review, keeping every candidate ≥ `review_floor`;
  - otherwise → no match (kept, so it is not re-queued until the local data changes).

### 6.3. Data model (our database, Alembic)
- **`identity_resolutions`**: one row per local record and entity (the queue).
  `resolution_id`, `entity`, `marketplace`, `local_id`, `state`
  (`pending_review` | `linked` | `no_match`), `method` (`auto` | `human`),
  `external_key`, `local_fingerprint` (hash of the matched local fields),
  `decided_by`, `decided_at`, `version` (for concurrent reviews).
  Unique (`entity`, `marketplace`, `local_id`).
- **`identity_candidates`**: the options for a resolution.
  `candidate_id`, `resolution_id`, `external_key`, `score` (numeric 5,2),
  `signals` (JSON breakdown), `external_snapshot` (JSON copy of the external
  row at sync time), `status` (`open` | `accepted` | `rejected`), `sync_run_id`.
  Unique (`resolution_id`, `external_key`).
- **`identity_review_events`**: append-only audit log. `event_id`,
  `resolution_id`, `candidate_id`, `user_id`, `action` (accept, reject,
  none_of_these, reopen, auto_link), `from_state`, `to_state`, `note`, `at`.
- **`identity_sync_runs`**: one row per sync, with counts per outcome and the
  configuration hash (same idea as `extraction_runs`).
- **`users`**: `user_id`, `username` (unique), `password_hash`, `is_admin`,
  `is_active`, `created_at`, `last_login_at`.

Accepting a candidate (automatically or by a person) sets
`vendors.external_id` / `products.external_product_id` in the same
transaction as the resolution update and the audit event.

### 6.4. Sync command
```bash
python main.py sync-identities --entity vendor [--marketplace amazon] [--limit 500] [--dry-run]
```
- Streams local records that have no resolution, or whose `local_fingerprint`
  changed (for example a CNPJ was extracted after the last sync).
- Never changes a resolution decided by a person. Refreshes candidates of
  `pending_review` resolutions, keeping `rejected` ones rejected.
- `--dry-run` prints the outcome counts and the top candidates without writing.

### 6.5. Review interface (Flask, `review_app/`)
- **Stack:** Flask app factory, Flask-Login for sessions, Flask-WTF for CSRF,
  Jinja templates with htmx (no separate frontend build). Served with gunicorn.
- **Access:** the first admin is created with
  `python main.py create-user --admin`; admins manage other users in the app.
  Passwords are hashed with Werkzeug's default (scrypt); `SECRET_KEY` comes
  from the environment.
- **No ERP connection.** The app reads only our database; candidates carry
  an `external_snapshot`, so analysts never need ERP credentials.
- **Screens:**
  1. *Login.*
  2. *Queue:* pending resolutions filtered by entity, marketplace and score
     band, sorted by top score or ambiguity, with counts per state.
  3. *Comparison:* the local record next to each candidate, field by field,
     with matching or conflicting fields highlighted, score and signal
     breakdown. Actions: accept a candidate (rejects the others), reject one,
     "none of these", skip; optional note.
  4. *History:* the audit log, filterable by user, action and date; a decided
     resolution can be reopened from here.
  5. *Users* (admins only).
- **Concurrency:** each decision is saved only if `version` is unchanged;
  otherwise the analyst sees "already reviewed by <user>" and the current state.

### 6.6. Delivery steps
1. Configuration models, `ExternalSource`, normalizers, narrowing, scorers and
   the decision policy, plus the tables and `sync-identities` (with
   `--dry-run`). Tests use SQLite as the "external" database; a live check
   runs against PostgreSQL.
2. `users`, `create-user`, the Flask app skeleton with login.
3. Queue, comparison and decisions with audit events and optimistic locking.
4. Optional: `pg_trgm` plug-in, product signals (EAN/GTIN), Flask-Admin for
   raw tables, threshold tuning from reviewed decisions.

New dependencies: `rapidfuzz`, `flask`, `flask-login`, `flask-wtf`
(plus the driver of each external engine, for example `psycopg2-binary`).

### 6.7. Open questions
- `products` has a unique (`marketplace`, `external_product_id`) constraint, so
  two scraped products (for example variants) cannot link to the same ERP
  product. Keep it, or allow many-to-one?
- Starting thresholds (95 / 60 / 10) are guesses; tune them once there are
  reviewed decisions to measure against.
- Exact target tables and columns in the ERP for vendors and products.
- Expected volumes and number of analysts (affects batch sizes and paging).

## 7. Web App: Data, Jobs and Schedules (implemented)

- **Data pages:** searchable product and vendor tables (trigram indexes on
  PostgreSQL), CSV export with formula neutralization, a page per product
  (details, vendor, ERP status, price-history chart, "customers also viewed")
  and per vendor (seller info, contacts, products), and recent runs.
- **Jobs:** extractions and ERP matching started from the Runs page are queued
  (`jobs` table) and run by `python main.py worker`, never inside a web
  request. Limits per user and queue, one job per marketplace at a time,
  plain-language results.
- **Schedules:** daily or weekly saved jobs in a time zone; missed slots are
  not caught up.
- **Accounts:** run permission granted by admins; accounts lock after
  repeated failed sign-ins (`LOGIN_MAX_FAILURES`, `LOGIN_LOCK_MINUTES`).

## 8. Quality and Testing (implemented)

- **Identity quality gate:** `tests/fixtures/identity_golden` (26 ERP
  suppliers, 31 scraped vendors with known answers, including homonyms and a
  mistyped CNPJ). Current result: 0 wrong links, 48% linked automatically,
  100% linked or offered for review. `scripts/evaluate_identity.py` prints the
  report and a threshold comparison; `scripts/identity_tuning_report.py`
  replays the policy over analysts' real decisions.
- **Read-only guarantee:** every statement a sync sends to the external
  database must be a read; on PostgreSQL a SELECT-only login works and a
  full-access login still cannot write.
- **CI:** `.github/workflows/tests.yml` runs everything against PostgreSQL 16
  and fails on any wrong automatic link.

## 9. What Remains

- **Confirm against live Amazon pages** (with `scripts/test_live_amazon_*.py`):
  robot-check patterns, "also viewed" carousel and contact selectors.
- **Proxy pool:** choose a provider; the rotation is in place.
- **Currencies:** prices with a symbol store it (`R$`) while others store the
  configured code (`BRL`); normalize to ISO codes.
- **Open identity questions (§6.7):** variants sharing one ERP product; real
  ERP tables and columns; a larger labelled set from real data.
- **Scale:** keyset paging for very large tables.
- **More engines in CI:** run the identity tests on MySQL and SQL Server.
- **Mercado Libre crawler** (placeholder today) and a read-only "viewer" role.
- **Python versions:** CI uses 3.13 only; the README's 3.10+ is untested.

## 10. Sale Opportunities for Marketing (Sprint 6) — design, not implemented

**Goal:** Find companies that **buy from us** and that, in their marketplace
store, **sell products from other companies for which we have a similar
product**. Each such case is a *sale opportunity* the marketing team can use
in campaigns ("you sell brand X tomato seeds; we have an equivalent").

### 10.0. Definitions
- **Customer:** a scraped vendor linked to the ERP customer table `ftclcr00`
  (*faturamento cliente credor*) by identity resolution.
- **Our product:** a product whose title matches our ownership rules (the brand
  ISLA or one of our product lines), or one an analyst marked as ours.
- **Competitor product:** a product in a customer's storefront that is not ours.
- **Opportunity:** (customer, competitor product, our most similar product),
  with a similarity score and the reasons for it.

### 10.1. Linking vendors to customers
Vendor identity resolution points at the customer table (vendors are matched
to customers, not suppliers):

```yaml
# configs/identity/vendor.yml (target section)
target:
  table: ftclcr00
  key: codigo_contribuinte_alfa          # or a customer code column, if one exists
  fields:
    cnpj: codigo_contribuinte_alfa
    name: razao_social
```

Everything else (read-only access, scoring, review queue) is unchanged. A
vendor linked to `ftclcr00` is a customer; its storefront products are scanned.

### 10.2. Recognizing our products (`configs/opportunities.yml`)
```yaml
ownership:
  brand_patterns: ['\bisla\b']                       # always ours
  line_patterns: ['\bpratipak\b', '\bpratipelet\b']  # distinctive line names: ours
  weak_line_patterns: ['\bsuper\b', '\bpro\b', '\bmulti\b']
  weak_requires: ['\bisla\b', '\bsementes?\b']       # generic words only count with this context
```
"Super", "Pro" and "Multi" are common words in competitors' titles too ("Adubo
Super Fosfato"). Treating them alone as ours would hide real opportunities, so
they only count together with context. Analysts can override any product
("ours" / "not ours") in the web app; overrides win over rules.

### 10.3. Our catalog
1. **v1, no ERP dependency:** our products as seen on the marketplace (scraped
   products matching the ownership rules), with title, price and link.
2. **Later:** the ERP item table through YAML (same read-only, engine-agnostic
   access as identity resolution), for products we sell but that are not listed.

### 10.4. Similarity
Similarity here means *equivalent product* (same species or product type,
comparable size), not *same product*, and a person reviews before anything is
used. Titles are first cleaned: brand and line words, units, packaging and
filler words ("sementes", "pacote", "kit") are removed, quantities ("50 g",
"100 sementes") are kept as a separate signal.

The engine is a pluggable `SimilarityBackend` (`index(catalog)`,
`search(text, k)` → items with score and reasons):

- **v1, PostgreSQL (no new infrastructure):** full-text search with Portuguese
  stemming (`to_tsvector('portuguese', unaccent(title))`) plus the existing
  trigram index to shortlist, then re-scored in Python: species/name tokens
  (rapidfuzz), optional species dictionary, quantity and price band.
- **Elasticsearch (optional):** the same interface backed by BM25 with the
  Brazilian analyzer, synonyms and fuzziness. Worth it with a large catalog,
  many synonyms, or if the company already runs Elasticsearch. Selected in YAML;
  the synonym list (e.g. "alface americana" = "alface iceberg") is shared.

### 10.5. Data model
- **`opportunities`:** marketplace, customer vendor and its ERP customer code,
  competitor product, our suggested product, score, reasons (JSON), status
  (`new`, `in_campaign`, `dismissed`), dismiss reason, campaign tag, notes,
  `first_found_at`, `last_seen_at`, `still_listed` (the customer still sells
  it). Unique (marketplace, vendor, competitor product, our product); a
  dismissed pair is never suggested again.
- **`product_ownership_overrides`:** product, ours / not ours, who and when.

### 10.6. Finding opportunities
`python main.py find-opportunities [--marketplace amazon] [--min-score 60]`,
also from the Runs page and schedules:
1. Optionally refresh the storefronts of linked customers (extraction job).
2. Classify each storefront product as ours / competitor.
3. For each competitor product, search our catalog; keep the best matches above
   the minimum score.
4. Upsert opportunities; mark those whose product is no longer listed.

### 10.7. Marketing screens
- **Opportunities by customer:** customer name, CNPJ, ERP code, number of
  opportunities, top species; filters by species, our product line, score,
  status and campaign.
- **Opportunity detail:** competitor product and our product side by side with
  the reasons; actions: add to a campaign, dismiss (not similar / not
  relevant), mark a product as ours / not ours.
- **Insights:** species and competitor brands most sold by our customers.
- **Export:** CSV per campaign (customer, CNPJ, competitor products, our
  suggestions, links).

### 10.8. Quality
A labelled set of title pairs (equivalent / not equivalent, including tricky
species and sizes) with an evaluation report and quality gate, as for identity
resolution: the right product of ours in the top suggestion, few
non-equivalent suggestions.

### 10.9. Delivery steps
1. Vendor → `ftclcr00` link, ownership rules and overrides, "ours /
   competitor" shown on product pages.
2. Title cleaning, PostgreSQL similarity backend, labelled set and report.
3. `opportunities` table and `find-opportunities` job (CLI, Runs, schedules).
4. Marketing screens and CSV export.
5. Optional: ERP item catalog, Elasticsearch backend.

### 10.10. Open questions
- Database engine and schema of `ftclcr00`; is there a customer code column
  besides `codigo_contribuinte_alfa`, and is the CNPJ stored with punctuation?
  Does the column also hold CPFs (individuals)?
- Are "Super", "Pro" and "Multi" always ours inside a seed title, or can
  competitors use them too?
- Is there a species list (or category) for our products, and does the company
  already run Elasticsearch?
- How does marketing define a campaign (a name and date range is assumed)?

## Tech Lead Directives (For AI Agents)
*   **When working on sale opportunities:** Keep ownership words, synonyms and similarity settings in `configs/opportunities.yml`, never in Python; never suggest a product that the ownership rules or an analyst override mark as ours; never re-suggest a dismissed pair.
*   **When working on identity resolution:** Reject table or column names hardcoded in Python (they belong in `configs/identity/*.yml`), any write to the external database, and any sync logic that overwrites a decision made by a person.
*   **When evaluating requests:** Check this roadmap first. If a Developer agent attempts to hardcode a selector to extract a vendor page, reject it and demand they add the selector to the YAML configuration.
*   **When designing the Vendor Crawler:** Ensure it receives the same `LocalizedSanitization` instance to handle varied phone number and email formatting globally.
*   **When adding page loads:** Use `PageHelpers._navigate` (never `page.goto` directly) so throttling, retries and block detection apply; navigate by URL rather than by clicking where possible.