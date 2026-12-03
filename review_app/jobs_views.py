"""Starting, cancelling and scheduling jobs from the interface."""

from typing import Any, Optional

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required
from pydantic import ValidationError
from sqlalchemy import select

from jobs import schedule as schedule_rules
from jobs.params import (
    ENTITY_LABELS,
    MODES,
    ExtractionJobParams,
    IdentitySyncJobParams,
    available_marketplaces,
    max_results,
    sort_options,
)
from jobs.queue import QueueError, can_run, cancel, enqueue
from models.config_reader import ConfigReaderError
from models.jobs import (
    FREQUENCY_DAILY,
    FREQUENCY_WEEKLY,
    JOB_EXTRACTION,
    JOB_IDENTITY_SYNC,
    ExtractionSchedule,
)
from review_app import db

bp = Blueprint("jobs", __name__)


def _require_runner() -> None:
    if not can_run(current_user.row):
        abort(403)


def _first_error(exc: Exception) -> str:
    if isinstance(exc, ValidationError):
        error = exc.errors()[0]
        field = ".".join(str(part) for part in error.get("loc", ())) or "value"
        return f"{field.replace('_', ' ').capitalize()}: {error['msg'].removeprefix('Value error, ')}"
    return str(exc)


def form_options() -> dict[str, Any]:
    """Every choice the forms offer, derived from the YAML configuration."""
    marketplaces = available_marketplaces()
    sorts: dict[str, list[tuple[str, str]]] = {}
    for marketplace in marketplaces:
        try:
            sorts[marketplace] = sort_options(marketplace)
        except ConfigReaderError:
            sorts[marketplace] = []
    all_sorts = list(dict.fromkeys(option for options in sorts.values() for option in options))
    return {
        "marketplaces": marketplaces, "sorts": all_sorts, "modes": MODES,
        "entities": ENTITY_LABELS, "max_results": max_results(),
        "weekdays": schedule_rules.WEEKDAY_NAMES, "default_timezone": schedule_rules.default_timezone(),
    }


def _extraction_params(form: Any) -> ExtractionJobParams:
    return ExtractionJobParams(
        marketplace=form.get("marketplace", ""), search=form.get("search", ""),
        mode=form.get("mode", "product"), limit=form.get("limit") or 50,
        sort_strategy=form.get("sort_strategy") or None, title_contains=form.get("title_contains") or None,
        storefront_products=form.get("storefront_products") == "1",
        similar_products=form.get("similar_products") == "1",
    )


def _sync_params(form: Any) -> IdentitySyncJobParams:
    return IdentitySyncJobParams(entity=form.get("sync_entity", "vendor"),
                                 marketplace=form.get("sync_marketplace") or None)


@bp.route("/jobs", methods=["POST"])
@login_required
def start():
    """Queue an extraction or an ERP-matching job."""
    _require_runner()
    kind = request.form.get("kind", JOB_EXTRACTION)
    try:
        params = _extraction_params(request.form) if kind == JOB_EXTRACTION else _sync_params(request.form)
        enqueue(db(), params, current_user.row)
    except (ValidationError, ValueError, QueueError) as exc:
        db().rollback()
        flash(f"Not started. {_first_error(exc)}", "error")
        return redirect(url_for("data.runs", open="extraction" if kind == JOB_EXTRACTION else "sync"))
    flash(f"Queued: {params.describe()}. It starts as soon as the worker is free.", "success")
    return redirect(url_for("data.runs"))


@bp.route("/jobs/<job_id>/cancel", methods=["POST"])
@login_required
def cancel_job(job_id: str):
    """Cancel a job that is still waiting."""
    try:
        cancel(db(), job_id, current_user.row)
        flash("Job cancelled.", "success")
    except QueueError as exc:
        flash(str(exc), "error")
    return redirect(url_for("data.runs"))


# ---------------------------------------------------------------- schedules
def _schedule_fields(form: Any) -> dict[str, Any]:
    kind = form.get("kind", JOB_EXTRACTION)
    params = _extraction_params(form) if kind == JOB_EXTRACTION else _sync_params(form)
    params.check_choices()
    name = " ".join((form.get("name") or "").split())[:200]
    if not name:
        raise ValueError("Give the schedule a name")
    frequency = form.get("frequency", FREQUENCY_DAILY)
    zone = (form.get("timezone") or schedule_rules.default_timezone()).strip()
    time_of_day, weekdays = schedule_rules.validate(
        frequency, form.get("time_of_day", ""), [int(d) for d in form.getlist("weekdays") if d.isdigit()], zone,
    )
    return {"name": name, "kind": kind, "params": params.model_dump(), "frequency": frequency,
            "time_of_day": time_of_day, "weekdays": weekdays, "timezone": zone}


def _can_manage(item: ExtractionSchedule) -> bool:
    return current_user.is_admin or item.created_by == current_user.user_id


@bp.route("/schedules", methods=["GET", "POST"])
@login_required
def schedules():
    """List schedules; create one (users who can run jobs)."""
    session = db()
    if request.method == "POST":
        _require_runner()
        try:
            fields = _schedule_fields(request.form)
        except (ValidationError, ValueError) as exc:
            flash(f"Not saved. {_first_error(exc)}", "error")
            return render_template("jobs/schedules.html", items=_all_schedules(), form=request.form,
                                   editing=None, **form_options()), 400
        item = ExtractionSchedule(**fields, created_by=current_user.user_id, enabled=True)
        item.next_run_at = schedule_rules.next_run(item.frequency, item.time_of_day, item.weekdays, item.timezone)
        session.add(item)
        session.commit()
        flash(f"Schedule “{item.name}” saved. Next run: {_local(item)}.", "success")
        return redirect(url_for("jobs.schedules"))
    return render_template("jobs/schedules.html", items=_all_schedules(), form={}, editing=None, **form_options())


@bp.route("/schedules/<schedule_id>", methods=["GET", "POST"])
@login_required
def schedule(schedule_id: str):
    """Edit, pause/resume, run now or delete a schedule."""
    session = db()
    item = session.get(ExtractionSchedule, schedule_id) or abort(404)
    if request.method == "GET":
        if not _can_manage(item):
            abort(403)
        form = {"name": item.name, "kind": item.kind, "frequency": item.frequency,
                "time_of_day": item.time_of_day, "weekdays": item.weekdays, "timezone": item.timezone}
        if item.kind == JOB_EXTRACTION:
            form.update(item.params)
        else:
            form.update(sync_entity=item.params.get("entity"), sync_marketplace=item.params.get("marketplace"))
        return render_template("jobs/schedules.html", items=_all_schedules(), form=form, editing=item,
                               **form_options())
    _require_runner()
    if not _can_manage(item):
        abort(403)
    operation = request.form.get("operation")
    if operation == "save":
        try:
            fields = _schedule_fields(request.form)
        except (ValidationError, ValueError) as exc:
            flash(f"Not saved. {_first_error(exc)}", "error")
            return redirect(url_for("jobs.schedule", schedule_id=schedule_id))
        for key, value in fields.items():
            setattr(item, key, value)
        item.next_run_at = schedule_rules.next_run(item.frequency, item.time_of_day, item.weekdays, item.timezone)
        flash(f"Schedule “{item.name}” updated. Next run: {_local(item)}.", "success")
    elif operation == "toggle":
        item.enabled = not item.enabled
        if item.enabled:
            item.next_run_at = schedule_rules.next_run(item.frequency, item.time_of_day, item.weekdays, item.timezone)
        flash(f"Schedule “{item.name}” {'resumed' if item.enabled else 'paused'}.", "success")
    elif operation == "run_now":
        from jobs.params import parse_params

        try:
            enqueue(session, parse_params(item.kind, item.params), current_user.row)
            flash(f"Queued a run of “{item.name}” now.", "success")
        except (ValidationError, ValueError, QueueError) as exc:
            session.rollback()
            flash(f"Not started. {_first_error(exc)}", "error")
        return redirect(url_for("data.runs"))
    elif operation == "delete":
        session.delete(item)
        flash(f"Schedule “{item.name}” deleted.", "success")
    else:
        abort(400)
    session.commit()
    return redirect(url_for("jobs.schedules"))


def _all_schedules() -> list[ExtractionSchedule]:
    return db().scalars(select(ExtractionSchedule).order_by(ExtractionSchedule.name)).all()


def _local(item: ExtractionSchedule) -> str:
    from zoneinfo import ZoneInfo

    when = schedule_rules.as_utc(item.next_run_at)
    return when.astimezone(ZoneInfo(item.timezone)).strftime("%Y-%m-%d %H:%M") if when else "—"


def schedule_helpers() -> dict[str, Any]:
    """Template helpers shared by the runs and schedules pages."""
    from jobs.params import parse_params

    def describe_params(kind: str, params: dict) -> str:
        try:
            return parse_params(kind, params).describe()
        except (ValidationError, ValueError):
            return "invalid parameters"

    return {
        "describe_params": describe_params,
        "describe_schedule": lambda item: schedule_rules.describe(item.frequency, item.time_of_day, item.weekdays, item.timezone),
        "next_local": _local,
        "can_manage_schedule": _can_manage,
        "user_can_run": lambda: can_run(current_user.row) if current_user.is_authenticated else False,
        "JOB_EXTRACTION": JOB_EXTRACTION, "JOB_IDENTITY_SYNC": JOB_IDENTITY_SYNC,
    }
