"""Queue, comparison/decision, history and user administration."""

from decimal import Decimal, InvalidOperation
from typing import Any, Optional

from flask import Blueprint, abort, current_app, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required
from sqlalchemy import func, select

from identity import review
from identity.users import UserError, create_user, is_locked, set_password, unlock
from models.database import ProductRecord, VendorRecord
from models.identity import (
    CANDIDATE_OPEN,
    ENTITIES,
    ENTITY_VENDOR,
    PENDING_REVIEW,
    RESOLUTION_STATES,
    IdentityResolution,
    IdentityReviewEvent,
    User,
)
from review_app import db
from review_app.auth import admin_required

bp = Blueprint("views", __name__)

REVIEW_ACTIONS = ("accept", "reject", "none_of_these", "reopen", "auto_link", "auto_no_match", "queued")


# ------------------------------------------------------------------ filters
def _filters() -> dict[str, Any]:
    args = request.values

    def score(name: str) -> Optional[Decimal]:
        try:
            value = Decimal(args.get(name, ""))
        except (InvalidOperation, ValueError):
            return None
        return value if 0 <= value <= 100 else None

    entity = args.get("entity") if args.get("entity") in ENTITIES else None
    state = args.get("state", PENDING_REVIEW)
    return {
        "entity": entity,
        "state": state if state in RESOLUTION_STATES else None,
        "marketplace": (args.get("marketplace") or "").strip() or None,
        "min_score": score("min_score"),
        "max_score": score("max_score"),
        "sort": args.get("sort") if args.get("sort") in ("score_desc", "score_asc", "oldest") else "score_desc",
    }


def _query(filters: dict[str, Any]):
    statement = select(IdentityResolution)
    if filters["entity"]:
        statement = statement.where(IdentityResolution.entity == filters["entity"])
    if filters["state"]:
        statement = statement.where(IdentityResolution.state == filters["state"])
    if filters["marketplace"]:
        statement = statement.where(IdentityResolution.marketplace == filters["marketplace"])
    if filters["min_score"] is not None:
        statement = statement.where(IdentityResolution.top_score >= filters["min_score"])
    if filters["max_score"] is not None:
        statement = statement.where(IdentityResolution.top_score <= filters["max_score"])
    order = {
        "score_desc": (IdentityResolution.top_score.desc().nulls_last(), IdentityResolution.resolution_id),
        "score_asc": (IdentityResolution.top_score.asc().nulls_first(), IdentityResolution.resolution_id),
        "oldest": (IdentityResolution.created_at, IdentityResolution.resolution_id),
    }[filters["sort"]]
    return statement.order_by(*order)


def _filter_args(filters: dict[str, Any]) -> dict[str, str]:
    args = {key: str(value) for key, value in filters.items() if value is not None}
    if filters["state"] is None:
        args["state"] = "all"  # an absent state means "pending" by default
    return args


# -------------------------------------------------------------------- queue
@bp.route("/")
@login_required
def queue():
    """Paged review queue with state, entity, marketplace and score filters."""
    filters = _filters()
    page = max(1, request.args.get("page", 1, type=int))
    size = current_app.config["QUEUE_PAGE_SIZE"]
    session = db()
    total = session.scalar(select(func.count()).select_from(_query(filters).order_by(None).subquery()))
    rows = session.scalars(_query(filters).limit(size).offset((page - 1) * size)).all()
    counts = dict(session.execute(
        select(IdentityResolution.state, func.count()).group_by(IdentityResolution.state)
    ).all())
    marketplaces = session.scalars(
        select(IdentityResolution.marketplace).distinct().order_by(IdentityResolution.marketplace)
    ).all()
    return render_template(
        "queue.html", rows=rows, filters=filters, filter_args=_filter_args(filters),
        page=page, pages=max(1, -(-total // size)), total=total, counts=counts,
        marketplaces=marketplaces, entities=ENTITIES, states=RESOLUTION_STATES,
    )


# --------------------------------------------------------------- comparison
def _local_record(resolution: IdentityResolution) -> Optional[Any]:
    model = VendorRecord if resolution.entity == ENTITY_VENDOR else ProductRecord
    return db().get(model, (resolution.marketplace, resolution.local_id))


def _field_rows(resolution: IdentityResolution) -> list[dict[str, Any]]:
    """One row per matched field: local value and each candidate's value + verdict."""
    names = list(resolution.local_snapshot or {})
    for candidate in resolution.candidates:
        for name in (candidate.signals or {}):
            if name not in names:
                names.append(name)
    rows = []
    for name in names:
        cells = []
        for candidate in resolution.candidates:
            signal = (candidate.signals or {}).get(name) or {}
            similarity = signal.get("similarity")
            external = (candidate.external_snapshot or {}).get(name)
            if similarity is None:
                verdict = "missing"
            elif similarity >= 99:
                verdict = "match"
            elif similarity >= 60:
                verdict = "partial"
            else:
                verdict = "conflict"
            cells.append({"value": external, "similarity": similarity, "verdict": verdict,
                          "decisive": signal.get("decisive", False)})
        rows.append({"name": name, "local": (resolution.local_snapshot or {}).get(name), "cells": cells})
    return rows


@bp.route("/resolutions/<resolution_id>")
@login_required
def resolution(resolution_id: str):
    """Field-by-field comparison of a local record and its candidates."""
    item = db().get(IdentityResolution, resolution_id)
    if item is None:
        abort(404)
    events = db().scalars(
        select(IdentityReviewEvent)
        .where(IdentityReviewEvent.resolution_id == resolution_id)
        .order_by(IdentityReviewEvent.at.desc())
    ).all()
    filters = _filters()
    return render_template(
        "resolution.html", item=item, local=_local_record(item), fields=_field_rows(item),
        events=events, filter_args=_filter_args(filters), open_status=CANDIDATE_OPEN,
        pending=item.state == PENDING_REVIEW,
    )


def _next_pending(current: IdentityResolution, filters: dict[str, Any]) -> Optional[str]:
    filters = {**filters, "state": PENDING_REVIEW}
    return db().scalar(
        _query(filters).where(IdentityResolution.resolution_id != current.resolution_id)
        .with_only_columns(IdentityResolution.resolution_id).limit(1)
    )


@bp.route("/resolutions/<resolution_id>/decide", methods=["POST"])
@login_required
def decide(resolution_id: str):
    """Apply accept / reject / none_of_these / reopen / skip, then open the next record."""
    session = db()
    action, _, candidate_id = request.form.get("action", "").partition(":")
    version = request.form.get("version", type=int)
    note = request.form.get("note")
    filters = _filters()
    back = url_for("views.resolution", resolution_id=resolution_id, **_filter_args(filters))
    if version is None:
        abort(400)
    if action == "skip":
        current = session.get(IdentityResolution, resolution_id) or abort(404)
        following = _next_pending(current, filters)
        return redirect(
            url_for("views.resolution", resolution_id=following, **_filter_args(filters))
            if following else url_for("views.queue", **_filter_args(filters))
        )
    handlers = {
        "accept": lambda: review.accept(session, resolution_id, version, candidate_id, current_user.user_id, note),
        "reject": lambda: review.reject(session, resolution_id, version, candidate_id, current_user.user_id, note),
        "none_of_these": lambda: review.none_of_these(session, resolution_id, version, current_user.user_id, note),
        "reopen": lambda: review.reopen(session, resolution_id, version, current_user.user_id, note),
    }
    if action not in handlers:
        abort(400)
    try:
        item = handlers[action]()
    except review.ReviewError as exc:
        session.rollback()
        flash(str(exc), "error")
        return redirect(back)

    messages = {
        "accept": f"Linked to {item.external_key}.",
        "reject": "Candidate rejected." if item.state == PENDING_REVIEW else "All candidates rejected: no match.",
        "none_of_these": "Marked as no match.",
        "reopen": "Sent back to the review queue.",
    }
    flash(messages[action], "success")
    if item.state == PENDING_REVIEW:
        return redirect(back)
    following = _next_pending(item, filters)
    if following:
        return redirect(url_for("views.resolution", resolution_id=following, **_filter_args(filters)))
    flash("The queue is empty for these filters.", "info")
    return redirect(url_for("views.queue", **_filter_args(filters)))


# ------------------------------------------------------------------ history
@bp.route("/history")
@login_required
def history():
    """Audit log of automatic and human decisions, filterable by user and action."""
    session = db()
    statement = select(IdentityReviewEvent).order_by(IdentityReviewEvent.at.desc())
    username = (request.args.get("user") or "").strip()
    action = request.args.get("action")
    if username:
        statement = statement.join(User, User.user_id == IdentityReviewEvent.user_id).where(
            func.lower(User.username) == username.lower()
        )
    if action in REVIEW_ACTIONS:
        statement = statement.where(IdentityReviewEvent.action == action)
    page = max(1, request.args.get("page", 1, type=int))
    size = current_app.config["QUEUE_PAGE_SIZE"]
    events = session.scalars(statement.limit(size + 1).offset((page - 1) * size)).all()
    return render_template(
        "history.html", events=events[:size], has_more=len(events) > size, page=page,
        username=username, action=action, actions=REVIEW_ACTIONS,
    )


# -------------------------------------------------------------------- users
@bp.route("/users", methods=["GET", "POST"])
@admin_required
def users():
    """Administrator page: list, create, (de)activate users and set passwords."""
    session = db()
    if request.method == "POST":
        operation = request.form.get("operation")
        try:
            if operation == "create":
                created = create_user(
                    session, request.form.get("username", ""), request.form.get("password", ""),
                    is_admin=request.form.get("is_admin") == "on",
                )
                flash(f"User {created.username} created.", "success")
            else:
                user = session.get(User, request.form.get("user_id", "")) or abort(404)
                if operation == "toggle_active":
                    if user.user_id == current_user.user_id:
                        raise UserError("You cannot deactivate your own account.")
                    user.is_active = not user.is_active
                    session.commit()
                    flash(f"User {user.username} {'activated' if user.is_active else 'deactivated'}.", "success")
                elif operation == "unlock":
                    unlock(session, user)
                    flash(f"{user.username} can sign in again.", "success")
                elif operation == "toggle_run_jobs":
                    user.can_run_jobs = not user.can_run_jobs
                    session.commit()
                    flash(f"{user.username} {'can now' if user.can_run_jobs else 'can no longer'} start runs.", "success")
                elif operation == "reset_password":
                    set_password(session, user, request.form.get("password", ""))
                    flash(f"Password of {user.username} changed.", "success")
                else:
                    abort(400)
        except UserError as exc:
            session.rollback()
            flash(str(exc), "error")
        return redirect(url_for("views.users"))
    return render_template("users.html", users=session.scalars(select(User).order_by(User.username)).all(),
                           is_locked=is_locked)
