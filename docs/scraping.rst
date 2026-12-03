Scraping politely and avoiding blocks
=====================================

Marketplaces block traffic that looks automated. Every page load therefore
goes through one navigation helper (``PageHelpers._navigate``) and the browser
is managed by ``crawlers.session.BrowserSession``. All settings live in the
``network:`` section of ``configs/<marketplace>.yml``:

.. code-block:: yaml

   network:
     max_attempts: 3            # tries per page
     backoff_seconds: 5         # waits 5 s, then 10 s, ... (plus random jitter)
     backoff_max_seconds: 60
     min_delay_seconds: 1.5     # random pause before every page load
     max_delay_seconds: 4
     navigation_timeout_seconds: 30
     rotate_proxy_on_block: true
     stealth: true
     block_detection:           # any match counts as a robot check
       url_contains: ["/errors/validateCaptcha"]
       selectors: ["form[action*='validateCaptcha']", "#captchacharacters"]
       title_contains: ["Robot Check"]
       text_contains: ["Enter the characters you see below"]

What happens on each page load
------------------------------

#. Wait a random delay between ``min_delay_seconds`` and ``max_delay_seconds``.
#. Load the page. A navigation timeout is tolerated (the page is usually
   usable); a network error is retried.
#. Check the page against ``block_detection``. A robot check is retried; if
   the session has two or more proxies, it first switches to the next one
   (new browser context, next user agent if a pool is configured).
#. Between attempts wait ``backoff_seconds × 2^(attempt-1)`` plus jitter, up to
   ``backoff_max_seconds``.
#. After ``max_attempts`` a persistent robot check raises ``BlockedError``.
   Jobs started from the web app then show: "The marketplace is blocking
   automated access right now…".

Search and storefront pagination load the next page by its URL (not by
clicking), so a blocked page can be retried or reloaded through another proxy.

Browser and proxies
-------------------

* Chromium is launched without the ``AutomationControlled`` flag, and
  ``playwright-stealth`` hides other automation fingerprints in every context.
* ``browser.locale`` and ``browser.timezone_id`` should match the marketplace
  (``pt-BR`` and ``America/Sao_Paulo`` for Amazon Brazil). Avoid a fixed old
  ``user_agent``: a version that contradicts the real browser is itself a bot
  signal. ``browser.user_agents`` may list current agents to rotate.
* Proxies are secrets and come only from the ``SCRAPER_PROXIES`` environment
  variable (comma-separated ``http://user:pass@host:port``); credentials are
  never logged.

The robot-check patterns and selectors shipped for Amazon reflect its known
pages and must be confirmed against live pages with the scripts in
``scripts/``.
