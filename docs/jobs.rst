Running extractions from the interface
======================================

Users with permission can start extractions and ERP matching from the
**Runs** page, and set up **Schedules** that run them automatically. Nothing
runs inside the web app: it only queues a *job*, and a separate **worker**
process does the work, so a long browser session never blocks or times out a
web request.

.. contents:: On this page
   :local:
   :depth: 1

Starting the worker
-------------------

Run the worker next to the web app, on a machine that can reach the database
and has Chromium installed for Playwright:

.. code-block:: bash

   python main.py worker                 # runs until stopped (Ctrl+C)
   python main.py worker --once          # one job, then exit (e.g. from cron)

It polls every 10 seconds (``--poll-seconds``), runs one job at a time, and
queues schedules that are due. Several workers may share one database: a job
is claimed with a conditional ``UPDATE``, so two workers never take the same
job, and only one job per marketplace runs at a time. Jobs always run with an
invisible (headless) browser.

Run it under a process manager (systemd, supervisor, a container restart
policy) so it starts again after a reboot. Two ready-made ways start the web
app and one worker together:

.. code-block:: bash

   docker compose up -d --build     # PostgreSQL, migrations, web app, worker
   scripts/run_stack.sh             # without Docker: migrations, web app, worker

Stopping a worker normally (Ctrl+C, ``SIGTERM``, ``docker compose stop``)
records its running job as stopped. If a worker is killed outright, its job is
marked as failed after ``JOBS_STALE_HOURS`` (default 6).

Who can start runs
------------------

Administrators always can. Other users need the **Allow starting runs**
permission, granted on the **Users** page. Everyone who is signed in can see
the jobs, their results and the schedules.

Starting a run
--------------

On **Runs**, open **Start an extraction**:

* **Marketplace** and **Order** come from the marketplace YAML files.
* **What to search for**, **How many results** (at most ``JOBS_MAX_RESULTS``,
  default 200) and an optional **Only keep titles containing** filter.
* **What to collect**: *Products only* (fastest), *Products' vendors* (opens
  each product to save its seller), or *Everything* (products with details
  and vendors, plus each vendor's storefront products; slowest). With
  *Products only* no product gets a vendor: sellers are read from the product
  page. A product page without a vendor says why (sold by the marketplace
  itself, no seller link on the page, or a seller page that could not be saved)
  and quotes the "sold by" text it saw.
* **Also collect similar products** (only with *Everything*): saves each
  product's "customers also viewed" recommendations, ads excluded.

**Update ERP matches** queues an identity sync for vendors or products (see
:doc:`identity`).

The job list shows each job's status (queued, running, succeeded, failed,
cancelled), who or which schedule started it, how long it took and a
plain-language result such as "12 products found, 12 saved." or "The
marketplace took too long to respond…". The technical error is under
**Technical details**. While jobs are active the page refreshes itself every
15 seconds, except while a form is open or a field is being edited. Waiting
jobs can be cancelled by the person who started them or by an administrator.

Schedules
---------

A schedule is a saved extraction or ERP-matching job with a time: **every
day** or **on selected weekdays**, at a time of day in a time zone (default
``SCHEDULE_TIMEZONE``, ``America/Sao_Paulo``). The worker queues it when due.
Missed slots are not caught up: if the worker was off, the schedule simply
runs at its next time. **Run now** queues it immediately; schedules can be
edited, paused, resumed and deleted by their creator or an administrator.
Scheduled jobs run even if the creator later loses the run permission, and
do not count towards anyone's daily limit.

Limits
------

``JOBS_MAX_RESULTS`` (default 200)
   Most results one run may request.
``JOBS_MAX_QUEUED`` (default 20)
   Most jobs waiting at once; new requests and due schedules are refused
   while the queue is full.
``JOBS_DAILY_LIMIT_PER_USER`` (default 20)
   Runs one user may start from the interface in 24 hours.
``JOBS_STALE_HOURS`` (default 6)
   When a job left running by a stopped worker is marked as failed.
``SCHEDULE_TIMEZONE`` (default ``America/Sao_Paulo``)
   Time zone suggested for new schedules.

Every run sends real requests to the marketplace. Keep the limits modest and
prefer a few schedules over frequent manual runs: many runs from one address
make it more likely the marketplace starts blocking the scraper.

Data model
----------

``jobs``
   One row per requested job: kind, parameters, status, who or which
   schedule requested it, timings, the worker that ran it, the linked
   extraction run or identity sync, and the plain and technical outcome.
``extraction_schedules``
   Saved jobs with their frequency, time, weekdays, time zone, next run and
   creator.
``users.can_run_jobs``
   The run permission.

Extraction runs started by a job are recorded with ``source`` set to
``job:<job id>``.
