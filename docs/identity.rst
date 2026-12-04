Identity resolution and review
==============================

Identity resolution links scraped vendors and products to the matching records
of an external database (for example an ERP), filling ``vendors.external_id``
and ``products.external_product_id``. Every possible match receives a
confidence score from 0 to 100%. Clear matches are linked automatically; the
others wait in a review queue, where an analyst decides in a web interface.

.. contents:: On this page
   :local:
   :depth: 1

How it works
------------

#. ``python main.py sync-identities`` reads local vendors or products from our
   database.
#. For each record, ``identity.source.ExternalSource`` queries the external
   target table for a short list of possible matches. The external database is
   only read.
#. ``identity.scoring`` scores each candidate and decides whether the record is
   linked automatically, queued for review, or recorded as having no match.
#. The result is stored in our database: one *resolution* per local record
   (the queue), its *candidates*, and an audit *event* for every change.
#. Analysts review the queue in the Flask app (``review_app``). Accepting a
   candidate writes the external ID on the local record in the same
   transaction as the decision.

Rules the sync always follows:

* A decision made by a person is never changed by a sync.
* A rejected candidate is never offered again for that record.
* Once a person has acted on a record (for example rejected one candidate),
  a sync refreshes its candidates but never decides it automatically.
* Automatic decisions are re-evaluated only when the local data used for
  matching changed, or when ``--force`` is given. Records waiting for review
  are refreshed on every sync.

Configuration
-------------

Each entity has its own file, ``configs/identity/vendor.yml`` and
``configs/identity/product.yml``. Table and column names live only in these
files, never in Python. ``vendor.yml`` links vendors to our **customers** in
an ERP table that holds customers and suppliers (see :ref:`composite-keys`);
``product.yml`` is an example to adapt. Both use **placeholder** table and
column names; the example below shows every option.

Keep the configuration that names your real ERP tables out of the
repository: copy both files to a private directory and point
``IDENTITY_CONFIG_DIR`` at it (in the environment or ``.env``). The CLI, the
worker and the web app's sync jobs all read it. With Docker, mount that
directory into the ``web`` and ``worker`` services and set the variable to the
mounted path.

.. code-block:: bash

   mkdir -p ~/pymarket-identity && cp configs/identity/*.yml ~/pymarket-identity/
   export IDENTITY_CONFIG_DIR=~/pymarket-identity   # then edit the copies

.. code-block:: yaml

   entity: vendor
   connection_env: EXTERNAL_DATABASE_URL   # env var with read-only credentials

   target:
     schema: erp
     table: suppliers
     key: supplier_code                    # stored in vendors.external_id
     fields:                               # local field -> external column
       cnpj: tax_id
       name: legal_name
       trade_name: trade_name
       phone: phone

   narrowing:
     - {strategy: exact, field: cnpj, normalize: digits, variants: [raw, normalized, formatted_cnpj]}
     - {strategy: prefix, field: name, normalize: casefold_unaccent, length: 6}
     - {strategy: tokens, field: name, normalize: casefold_unaccent, min_token_length: 4}

   signals:
     cnpj:  {comparer: exact, normalize: digits, weight: 0.6, decisive: true}
     name:  {comparer: fuzzy_name, normalize: casefold_unaccent, weight: 0.25}
     phone: {comparer: exact, normalize: digits, weight: 0.1}

   thresholds:
     auto_accept: 95
     review_floor: 60
     ambiguity_margin: 10
     min_auto_evidence: 0.5

   max_candidates: 5

.. _composite-keys:

Composite keys and row filters
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

``key`` may list several columns; their values, trimmed of the spaces that
``CHAR`` columns add, are joined with ``key_separator`` (default: nothing)
into the external ID. ``where`` adds fixed conditions to every query (a list
means "one of"), so a table holding several kinds of records can be read as
one kind. The vendor example uses both:

.. code-block:: yaml

   target:
     table: partners
     key: [party_code, party_type]   # "1001" + "C" -> "1001C"
     where: {party_type: C}          # customers only (F = supplier)
     fields: {cnpj: tax_id, name: legal_name}

A company registered only as a supplier is then never a candidate.

Local fields
~~~~~~~~~~~~

The keys of ``target.fields`` must be fields our side provides:

======== =================================================================
Entity   Fields
======== =================================================================
vendor   ``name``, ``trade_name`` (from the seller information), ``cnpj``,
         ``phone`` (extracted phones and seller-information phone rows),
         ``email``
product  ``title``, ``price``, ``currency``, ``ean`` and ``brand`` (from the
         detail-page table, when present)
======== =================================================================

Narrowing strategies
~~~~~~~~~~~~~~~~~~~~

Steps run in order and stop once enough rows are found (``max_candidates``
times four), so the external table is never scanned in full.

``exact``
   Equality on the column. ``variants`` lists the stored formats to try:
   ``raw`` (the local value as is), ``normalized`` (after ``normalize``) and
   ``formatted_cnpj`` (``12.345.678/0001-90``). Several variants are needed
   because the external column cannot be normalized by a read-only query.
``prefix``
   ``lower(column) LIKE 'value%'`` on the first ``length`` characters, with
   and without accents.
``tokens``
   ``lower(column) LIKE '%token%'`` for the longest words of at least
   ``min_token_length`` characters (up to ``max_tokens`` words, each tried
   with and without accents).
``pg_trgm``
   PostgreSQL trigram similarity above ``threshold`` (default 0.3). Used only
   on PostgreSQL with the ``pg_trgm`` extension installed, and skipped
   elsewhere. Create a trigram index on the column for large tables.

All values are passed as bound parameters and ``LIKE`` wildcards are escaped,
so the same configuration works on PostgreSQL, SQL Server, Oracle or MySQL;
only the SQLAlchemy driver changes.

Normalizers
~~~~~~~~~~~

``none``, ``digits`` (keeps digits only), ``casefold``,
``casefold_unaccent`` (also removes accents and punctuation), ``cnpj`` (the 14
digits only when the check digits are valid, so a mistyped CNPJ counts as
unknown rather than as a different company) and ``phone`` (the last 10
digits, so ``+55 31 3333-4444`` equals ``(31) 3333-4444``). They run in
Python, so results do not depend on the database engine or its collation.

Comparing with several external fields
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Signals and narrowing steps accept ``also_against``: a list of other mapped
fields to compare or search as well, the best match counting. The example
vendor configuration compares the scraped store name with both the ERP legal
name and the trade name.

Scoring
~~~~~~~

Each signal compares one field and contributes its ``weight``:

``exact``
   100% when the normalized values are equal, otherwise 0%.
``fuzzy_name``
   Word order does not matter, but extra or missing words lower the score
   ("Agro" against "Agro Verde Comercio" scores about 67%). Use it for names
   and titles.
``fuzzy_token_set``
   More generous: a name contained in a longer one scores 100%.
``numeric_proximity``
   100% for equal numbers, falling to 0% at a relative difference of
   ``tolerance`` (default 0.1, that is 10%).

The score is the weighted mean of the signals that **both** sides have; a
missing value does not count against a candidate. A ``decisive`` signal that
matches exactly sets the score to 100%; a decisive ``exact`` signal that
differs caps the score just below ``auto_accept``.

Decision policy
~~~~~~~~~~~~~~~

Candidates below ``review_floor`` are discarded and at most
``max_candidates`` are kept. Then:

* **Linked automatically** when the top score is at least ``auto_accept``,
  it beats the runner-up by at least ``ambiguity_margin``, and the signals
  present on both sides cover at least ``min_auto_evidence`` of the total
  weight. With the example vendor weights, that last rule means the CNPJ must
  be known on both sides: a name-only match is never linked automatically.
* **Waiting for review** when any candidate remains.
* **No match** otherwise. The record is not queued again until its local data
  changes.

A product whose best candidate is already linked to another product of the
same marketplace goes to review instead, because ``products`` allows each
external ID only once per marketplace.

The default thresholds are starting points. Once analysts have decided at
least 30 records, ``python scripts/identity_tuning_report.py --entity vendor``
replays the policy over those decisions for other ``auto_accept`` and
``min_auto_evidence`` values, showing how many would have been linked
automatically, correctly or wrongly.

Running a sync
--------------

Apply the migrations and set the external connection, then preview before
writing:

.. code-block:: bash

   alembic upgrade head
   export EXTERNAL_DATABASE_URL='postgresql://erp_reader:...@erp-host:5432/erp'
   python main.py sync-identities --entity vendor --dry-run
   python main.py sync-identities --entity vendor

Options:

``--entity``
   ``vendor`` or ``product`` (required).
``--marketplace``
   Only records of one marketplace configuration.
``--limit``
   Stop after this many local records.
``--dry-run``
   Print each record's outcome and top candidates; write nothing.
``--force``
   Re-score automatic decisions even when the local data is unchanged.
``--config-dir``
   Directory of the identity YAML files (``IDENTITY_CONFIG_DIR``, default
   ``configs/identity``).

Each sync is recorded in ``identity_sync_runs`` with its counts per outcome.
On PostgreSQL the external connection is also opened in read-only mode, but the
credentials themselves should only allow ``SELECT``.

The review interface
--------------------

``review_app`` is a Flask application. It reads and writes only our database:
candidates store a snapshot of the external row, so analysts never need ERP
credentials.

Create the first administrator, then start the app:

.. code-block:: bash

   python main.py create-user --username admin --admin
   export REVIEW_SECRET_KEY="$(python -c 'import secrets; print(secrets.token_hex(32))')"
   flask --app review_app run

``create-user`` asks for the password (at least 10 characters), or reads it
from ``REVIEW_USER_PASSWORD``. In production, serve ``review_app:create_app()``
with gunicorn behind HTTPS. Settings:

========================== ==================================================
Variable                   Meaning
========================== ==================================================
``DATABASE_URL``           Our database (required).
``REVIEW_SECRET_KEY``      Long random value that signs sessions (required;
                           the app refuses to start without it).
``REVIEW_SECURE_COOKIES``  ``true`` by default; set ``false`` only for local
                           HTTP testing.
``REVIEW_SESSION_HOURS``   Session lifetime, default 10.
========================== ==================================================

Screens:

Queue
   Records filtered by state, entity, marketplace and score range, sorted by
   score or age, with the number of records in each state.
Comparison
   The scraped record next to each candidate, field by field. Each cell is
   marked *match*, *partial*, *conflict* or *missing on one side*, with its
   similarity. Actions: **Accept** a candidate (rejects the others),
   **Reject** one, **None of these**, **Skip**, and **Reopen** for decided
   records, each with an optional note. After a decision the next record in
   the queue opens.
History
   Every automatic and human decision, filterable by user and action.
Users
   Administrators create accounts, activate or deactivate them, and set
   passwords. An administrator cannot deactivate their own account.

If two analysts open the same record, the second one to decide is told who
changed it instead of overwriting the decision.

Browsing extracted data
~~~~~~~~~~~~~~~~~~~~~~~

The same app has a read-only data section for every signed-in user. Clicking
anywhere on a row opens that record's own page.

Products
   Search by title (literal text) or exact product ID; filter by
   marketplace, vendor ID, price range and ERP link; show only products
   **without a price** or **without a vendor**, which is usually the first
   sign of a broken selector; sort by update time, title or price. **Export
   CSV** downloads the filtered list (up to 50,000 rows; cells that look like
   spreadsheet formulas are neutralized).
Product page
   Current price, vendor (with CNPJ), ERP match status with a link to the
   review screen, description, features, detail-page table and reviews, and
   the **price history**: a line chart of every observed price, with a hover
   tooltip, above the full table of observations (date, price, position,
   search term, vendor).
Vendors
   Search by name, vendor ID or CNPJ (with or without punctuation); filter by
   marketplace, ERP link or missing CNPJ; product count per vendor.
Vendor page
   Identity, seller information, contacts, ERP match status and its products.
Runs
   The last 50 extraction runs with their searches, counts, duration and
   error, and the last 50 identity syncs with their outcomes.

Security measures: password hashing (Werkzeug scrypt), a new session on
sign-in, CSRF tokens on every form, no redirects to other sites after sign-in,
a Content-Security-Policy without inline scripts or styles, and no framing.
There is no limit on repeated sign-in attempts yet; put the app behind a
proxy or VPN that provides one.

Measuring match quality
-----------------------

``tests/fixtures/identity_golden`` is a labelled test set: an ERP supplier
table and scraped vendors whose correct supplier (or absence from the ERP) is
known. It covers the cases that matter in practice: CNPJs stored with and
without punctuation, a branch office sharing the head office's legal name, a
CNPJ that contradicts the closest name, accents, abbreviations and reordered
words, name-only vendors, vendors that are not in the ERP, and homonyms (a
different company with exactly the same legal name).

``python scripts/evaluate_identity.py`` runs the real sync over that set with
the reference configuration ``tests/fixtures/identity_golden/vendor.yml`` (a
rich supplier table: CNPJ, legal and trade name, phone) and reports the items
below. Add ``--config-dir configs/identity`` (or your private
``IDENTITY_CONFIG_DIR``) to measure that configuration instead; the test set is laid out in that configuration's
columns, so composite keys and filters are covered too.

* **wrong automatic links** (the number that must stay at zero);
* the share of vendors in the ERP **linked automatically**;
* the share **found**: linked, or with the right supplier offered for review;
* how many records go to review;
* a comparison of ``auto_accept`` and ``min_auto_evidence`` settings, which
  shows that without the evidence rule the homonym is linked to the wrong
  supplier.

``tests/test_identity_evaluation.py`` turns this into a quality gate: the
build fails if any vendor is linked to the wrong supplier or if recall drops.
With the shipped configuration: 0 wrong links, 12 of 25 vendors in the ERP
linked automatically, and all 25 linked or offered for review (including the
mistyped-CNPJ case).

Read-only guarantee
~~~~~~~~~~~~~~~~~~~

Two kinds of tests check that the external database is never changed:

* On every engine, a full sync is recorded statement by statement and must
  only contain reads, and the external table must be byte-for-byte unchanged.
* On PostgreSQL, a sync runs through a login that only has ``SELECT`` on the
  external table, and a connection opened with full-access credentials still
  refuses writes, because the resolver opens it in read-only mode.

Data model
----------

All tables are in our database (migration ``0005_identity_resolution``).

``identity_resolutions``
   One row per local record and entity: state (``pending_review``,
   ``linked``, ``no_match``), method (``auto`` or ``human``), linked external
   key, top score, a fingerprint and snapshot of the matched local fields,
   who decided and when, and a version number used to detect concurrent
   reviews.
``identity_candidates``
   The proposed external records: key, score, per-signal breakdown, a
   snapshot of the external row, and status (``open``, ``accepted``,
   ``rejected``).
``identity_review_events``
   Append-only history of every change, with user, action, states and note.
``identity_sync_runs``
   One row per sync with its counts and configuration hash.
``users``
   Review-app accounts.
