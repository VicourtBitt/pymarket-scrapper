Setup
=====

Install the project dependencies from the repository root::

   python -m pip install -r requirements.txt

The Amazon workflow reads marketplace configuration from ``configs/`` by
default. Set ``DATABASE_URL`` before running ``main.py``. A live run also
requires Playwright's browser binaries, but the documentation build does not
open a browser or connect to a database.

Database
--------

``docker compose up -d`` starts PostgreSQL 16. On the first start,
``db_init/01-create-app-role.sh`` creates the application role
(``APP_DB_USER``, default ``pymarket_scrapper``), a non-superuser that owns the
database; point ``DATABASE_URL`` at it. Then create the schema::

   alembic upgrade head

Configuration
-------------

Marketplace configuration is loaded with
``MarketplaceConfig.from_marketplace(name, config_directory)``. The canonical
file name is ``configs/<marketplace>.yml``. The application boundary accepts
these environment variables:

* ``MARKETPLACE``: marketplace key, defaulting to ``amazon``.
* ``MARKETPLACE_CONFIG_DIR``: configuration directory, defaulting to
  ``configs``.
* ``DATABASE_URL``: SQLAlchemy connection URL required by the workflow.
* ``PRODUCT_TITLE_CONTAINS``: optional title filter value.
* ``LOG_DIRECTORY`` and ``LOG_LEVEL``: where and how much the CLI logs.
* ``SCRAPER_PROXIES``: optional comma-separated proxies; see :doc:`scraping`.
* ``LOGIN_MAX_FAILURES`` and ``LOGIN_LOCK_MINUTES``: web-app sign-in lockout.

Identity resolution and the review app also use:

* ``EXTERNAL_DATABASE_URL``: read-only connection to the external database
  (the variable name is set by ``connection_env`` in the identity YAML).
* ``IDENTITY_CONFIG_DIR``: directory of the identity YAML files, defaulting to
  ``configs/identity``.
* ``REVIEW_SECRET_KEY``, ``REVIEW_SECURE_COOKIES`` and
  ``REVIEW_SESSION_HOURS``: review-app settings, see :doc:`identity`.

``.env.example`` lists every variable with example values.

Commands
--------

``main.py`` is a Typer CLI with four commands:

``extract``
   Run a marketplace extraction (the default, so ``python main.py --search
   ...`` works without the command name).
``sync-identities``
   Match local vendors or products against the external database; see
   :doc:`identity`.
``create-user``
   Create a review-app account.
``worker``
   Run jobs started from the web interface and scheduled searches; see
   :doc:`jobs`.

Run ``python main.py <command> --help`` for the options of each command.

Build the documentation
-----------------------

From the repository root, install Sphinx if it is not already available and
build the HTML site::

   python -m pip install Sphinx
   python -m sphinx -W -b html docs docs/_build/html

Open ``docs/_build/html/index.html`` in a browser to view the generated site.
