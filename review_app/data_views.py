"""Read-only browsing of extracted data: products, vendors and runs."""

import csv
import io
from decimal import Decimal, InvalidOperation
from typing import Any, Iterator, Optional

from flask import (Blueprint, Response, abort, current_app, flash, redirect, render_template, request,
                   stream_with_context, url_for)
from flask_login import current_user, login_required
from sqlalchemy import and_, func, or_, select

from models.database import utc_now
from models.database import (
    ExtractionRun,
    ExtractionSearch,
    ProductObservation,
    ProductOwnershipOverride,
    ProductRecord,
    ProductRelation,
    VendorRecord,
)
from models.identity import (
    ENTITY_PRODUCT,
    ENTITY_VENDOR,
    IdentityResolution,
    IdentitySyncRun,
)
from review_app import db
from review_app.charts import price_history

bp = Blueprint("data", __name__, url_prefix="/data")

LINK_FILTERS = ("linked", "unlinked")
RELATION_LABELS = {"also_viewed": "Customers also viewed"}
PRODUCT_SORTS = {
    "updated": (ProductRecord.updated_at.desc(),),
    "title": (ProductRecord.title.asc(),),
    "price_asc": (ProductRecord.price.asc().nulls_last(),),
    "price_desc": (ProductRecord.price.desc().nulls_last(),),
}
CSV_LIMIT = 50_000


def _ownership_rules():
    """Title rules from configs/opportunities.yml, loaded once (None if absent)."""
    if "ownership_rules" not in current_app.extensions:
        from models.config_reader import ConfigReaderError
        from opportunities import OwnershipRules, load_opportunities_config

        try:
            rules = OwnershipRules(load_opportunities_config().ownership)
        except ConfigReaderError:
            current_app.logger.warning("opportunities configuration unavailable; ownership hidden")
            rules = None
        current_app.extensions["ownership_rules"] = rules
    return current_app.extensions["ownership_rules"]


def _ownerships(products: list[ProductRecord]) -> dict[tuple[str, str], Any]:
    """Ours / competitor verdict for each product (overrides first, then rules)."""
    rules = _ownership_rules()
    if rules is None or not products:
        return {}
    keys = [(p.marketplace, p.product_id) for p in products]
    overrides = {
        (o.marketplace, o.product_id): o for o in db().scalars(
            select(ProductOwnershipOverride).where(
                or_(*[and_(ProductOwnershipOverride.marketplace == m, ProductOwnershipOverride.product_id == i)
                      for m, i in keys])
            )
        )
    }
    verdicts = {}
    for product_row in products:
        override = overrides.get((product_row.marketplace, product_row.product_id))
        verdicts[(product_row.marketplace, product_row.product_id)] = rules.classify(
            product_row.title, override.is_ours if override else None, override.decided_by if override else None,
        )
    return verdicts


def _decimal(name: str) -> Optional[Decimal]:
    try:
        value = Decimal(request.args.get(name, ""))
    except (InvalidOperation, ValueError):
        return None
    return value if value >= 0 else None


def _page() -> int:
    return max(1, request.args.get("page", 1, type=int))


def _marketplaces(model: Any) -> list[str]:
    return db().scalars(select(model.marketplace).distinct().order_by(model.marketplace)).all()


# ------------------------------------------------------------------ products
def _product_filters() -> dict[str, Any]:
    args = request.args
    return {
        "q": (args.get("q") or "").strip()[:200] or None,
        "marketplace": (args.get("marketplace") or "").strip() or None,
        "vendor": (args.get("vendor") or "").strip() or None,
        "min_price": _decimal("min_price"),
        "max_price": _decimal("max_price"),
        "link": args.get("link") if args.get("link") in LINK_FILTERS else None,
        "missing_price": args.get("missing_price") == "1",
        "missing_vendor": args.get("missing_vendor") == "1",
        "sort": args.get("sort") if args.get("sort") in PRODUCT_SORTS else "updated",
    }


def _product_query(filters: dict[str, Any]):
    statement = select(ProductRecord, VendorRecord.name.label("vendor_name")).outerjoin(
        VendorRecord,
        and_(VendorRecord.marketplace == ProductRecord.marketplace,
             VendorRecord.vendor_id == ProductRecord.vendor_id),
    )
    if filters["q"]:
        q = filters["q"]
        # Title contains the text (wildcards escaped), or exact product ID.
        statement = statement.where(or_(
            ProductRecord.title.icontains(q, autoescape=True), ProductRecord.product_id == q,
        ))
    if filters["marketplace"]:
        statement = statement.where(ProductRecord.marketplace == filters["marketplace"])
    if filters["vendor"]:
        statement = statement.where(ProductRecord.vendor_id == filters["vendor"])
    if filters["min_price"] is not None:
        statement = statement.where(ProductRecord.price >= filters["min_price"])
    if filters["max_price"] is not None:
        statement = statement.where(ProductRecord.price <= filters["max_price"])
    if filters["link"] == "linked":
        statement = statement.where(ProductRecord.external_product_id.is_not(None))
    elif filters["link"] == "unlinked":
        statement = statement.where(ProductRecord.external_product_id.is_(None))
    if filters["missing_price"]:
        statement = statement.where(or_(ProductRecord.price.is_(None), ProductRecord.price <= 0))
    if filters["missing_vendor"]:
        statement = statement.where(ProductRecord.vendor_id.is_(None))
    return statement.order_by(*PRODUCT_SORTS[filters["sort"]], ProductRecord.marketplace, ProductRecord.product_id)


def _query_args(filters: dict[str, Any]) -> dict[str, str]:
    args = {}
    for key, value in filters.items():
        if value is None or value is False:
            continue
        args[key] = "1" if value is True else str(value)
    return args


@bp.route("/products")
@login_required
def products():
    """Searchable, filterable product table."""
    filters = _product_filters()
    size = current_app.config["QUEUE_PAGE_SIZE"]
    page = _page()
    session = db()
    statement = _product_query(filters)
    total = session.scalar(select(func.count()).select_from(statement.order_by(None).subquery()))
    rows = session.execute(statement.limit(size).offset((page - 1) * size)).all()
    return render_template(
        "data/products.html", rows=rows, filters=filters, query_args=_query_args(filters),
        ownership=_ownerships([product_row for product_row, _ in rows]),
        total=total, page=page, pages=max(1, -(-total // size)),
        marketplaces=_marketplaces(ProductRecord), sorts=PRODUCT_SORTS,
    )


def _csv_cell(value: Any) -> Any:
    """Neutralize spreadsheet formulas (CSV injection) in exported text."""
    if isinstance(value, str) and value[:1] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + value
    return value


@bp.route("/products.csv")
@login_required
def products_csv():
    """The filtered product list as CSV (up to 50,000 rows)."""
    filters = _product_filters()
    factory = current_app.extensions["db_sessions"]

    def generate() -> Iterator[str]:
        buffer = io.StringIO()
        writer = csv.writer(buffer)
        writer.writerow(["marketplace", "product_id", "title", "price", "currency", "vendor_id",
                         "vendor_name", "external_product_id", "url", "updated_at"])
        with factory() as session:
            result = session.execute(_product_query(filters).limit(CSV_LIMIT).execution_options(yield_per=500))
            for product, vendor_name in result:
                writer.writerow([_csv_cell(v) for v in (
                    product.marketplace, product.product_id, product.title, product.price,
                    product.currency, product.vendor_id, vendor_name, product.external_product_id,
                    product.url, product.updated_at.isoformat() if product.updated_at else None,
                )])
                yield buffer.getvalue()
                buffer.seek(0)
                buffer.truncate(0)
        yield buffer.getvalue()

    return Response(
        stream_with_context(generate()), mimetype="text/csv",
        headers={"Content-Disposition": "attachment; filename=products.csv"},
    )


def vendor_missing_reason(lookup: Any) -> str:
    """Explain, in the analyst's words, why a product has no vendor."""
    if not isinstance(lookup, dict) or not lookup.get("status"):
        return (
            "Vendors are read from the product page; this product was only seen in "
            "search results. Run with \"Products' vendors\" or \"Everything\" to fetch it."
        )
    status = lookup["status"]
    if status == "found":
        return (
            f"Seller {lookup.get('vendor_id')} was found, but its seller page could not "
            "be saved (see the run's log)."
        )
    if status == "sold_by_marketplace":
        return "Sold by the marketplace itself: there is no third-party seller."
    if status == "link_without_seller_id":
        return "The seller link on the product page carried no seller ID."
    return "The product page showed no seller link (the offer layout may have changed)."


def _resolution(entity: str, marketplace: str, local_id: str) -> Optional[IdentityResolution]:
    return db().scalar(select(IdentityResolution).where(
        IdentityResolution.entity == entity,
        IdentityResolution.marketplace == marketplace,
        IdentityResolution.local_id == local_id,
    ))


@bp.route("/products/<marketplace>/<path:product_id>")
@login_required
def product(marketplace: str, product_id: str):
    """One product: fields, details, vendor, identity status and price history."""
    session = db()
    item = session.get(ProductRecord, (marketplace, product_id)) or abort(404)
    vendor = session.get(VendorRecord, (marketplace, item.vendor_id)) if item.vendor_id else None
    history = session.execute(
        select(ProductObservation, ExtractionSearch.search_term, ExtractionSearch.run_id)
        .join(ExtractionSearch, ExtractionSearch.search_id == ProductObservation.search_id)
        .where(ProductObservation.marketplace == marketplace, ProductObservation.product_id == product_id)
        .order_by(ProductObservation.observed_at.desc())
        .limit(500)
    ).all()
    chart = price_history(
        [(observation.observed_at, observation.price) for observation, _, _ in history],
        item.currency,
    )
    metadata = item.metadata_blob or {}
    relations = ProductRelation.__table__.c
    related = session.execute(
        select(ProductRelation, ProductRecord)
        .join(ProductRecord, and_(ProductRecord.marketplace == relations.marketplace,
                                  ProductRecord.product_id == relations.related_product_id))
        .where(relations.marketplace == marketplace, relations.product_id == product_id)
        .order_by(relations.relation, relations.position)
    ).all()
    related_by = {}
    for relation, product_row in related:
        related_by.setdefault(relation.relation, []).append((relation, product_row))
    appears_in = session.execute(
        select(ProductRelation, ProductRecord)
        .join(ProductRecord, and_(ProductRecord.marketplace == relations.marketplace,
                                  ProductRecord.product_id == relations.product_id))
        .where(relations.marketplace == marketplace, relations.related_product_id == product_id)
        .order_by(relations.last_seen_at.desc()).limit(20)
    ).all()
    return render_template(
        "data/product.html", item=item, vendor=vendor, history=history, chart=chart,
        related_by=related_by, appears_in=appears_in, relation_labels=RELATION_LABELS,
        ownership=_ownerships([item]).get((item.marketplace, item.product_id)),
        details=metadata.get("details") or {}, description=metadata.get("description"),
        features=metadata.get("features") or [], reviews=metadata.get("reviews") or [],
        resolution=_resolution(ENTITY_PRODUCT, marketplace, product_id),
        vendor_lookup=metadata.get("vendor_lookup") or {},
        vendor_missing=None if item.vendor_id else vendor_missing_reason(metadata.get("vendor_lookup")),
    )


@bp.route("/products/<marketplace>/<path:product_id>/ownership", methods=["POST"])
@login_required
def set_ownership(marketplace: str, product_id: str):
    """Mark a product as ours / a competitor's, or go back to the title rules."""
    session = db()
    item = session.get(ProductRecord, (marketplace, product_id)) or abort(404)
    choice = request.form.get("ownership")
    existing = session.get(ProductOwnershipOverride, (marketplace, product_id))
    if choice in ("ours", "competitor"):
        if existing is None:
            existing = ProductOwnershipOverride(marketplace=marketplace, product_id=product_id, is_ours=False)
            session.add(existing)
        existing.is_ours = choice == "ours"
        existing.decided_by = current_user.username
        existing.decided_at = utc_now()
        flash(f"Marked as {'ours' if existing.is_ours else 'a competitor product'}.", "success")
    elif choice == "rules":
        if existing is not None:
            session.delete(existing)
        flash("Back to the title rules.", "success")
    else:
        abort(400)
    session.commit()
    return redirect(url_for("data.product", marketplace=item.marketplace, product_id=item.product_id))


# ------------------------------------------------------------------- vendors
def _vendor_filters() -> dict[str, Any]:
    args = request.args
    return {
        "q": (args.get("q") or "").strip()[:200] or None,
        "marketplace": (args.get("marketplace") or "").strip() or None,
        "link": args.get("link") if args.get("link") in LINK_FILTERS else None,
        "missing_cnpj": args.get("missing_cnpj") == "1",
    }


@bp.route("/vendors")
@login_required
def vendors():
    """Vendor table with product counts, searchable by name, ID or CNPJ."""
    filters = _vendor_filters()
    product_count = (
        select(func.count(ProductRecord.product_id))
        .where(ProductRecord.marketplace == VendorRecord.marketplace,
               ProductRecord.vendor_id == VendorRecord.vendor_id)
        .correlate(VendorRecord).scalar_subquery()
    )
    statement = select(VendorRecord, product_count.label("products"))
    if filters["q"]:
        q = filters["q"]
        digits = "".join(ch for ch in q if ch.isdigit())
        conditions = [VendorRecord.name.icontains(q, autoescape=True), VendorRecord.vendor_id == q,
                      VendorRecord.cnpj == q]
        if len(digits) >= 8:
            # Match the CNPJ whatever punctuation is stored or typed.
            stored_digits = func.replace(func.replace(func.replace(VendorRecord.cnpj, ".", ""), "/", ""), "-", "")
            conditions.append(stored_digits.contains(digits, autoescape=True))
        statement = statement.where(or_(*conditions))
    if filters["marketplace"]:
        statement = statement.where(VendorRecord.marketplace == filters["marketplace"])
    if filters["link"] == "linked":
        statement = statement.where(VendorRecord.external_id.is_not(None))
    elif filters["link"] == "unlinked":
        statement = statement.where(VendorRecord.external_id.is_(None))
    if filters["missing_cnpj"]:
        statement = statement.where(VendorRecord.cnpj.is_(None))
    statement = statement.order_by(VendorRecord.name, VendorRecord.marketplace, VendorRecord.vendor_id)
    size = current_app.config["QUEUE_PAGE_SIZE"]
    page = _page()
    session = db()
    total = session.scalar(select(func.count()).select_from(statement.order_by(None).subquery()))
    rows = session.execute(statement.limit(size).offset((page - 1) * size)).all()
    return render_template(
        "data/vendors.html", rows=rows, filters=filters, query_args=_query_args(filters),
        total=total, page=page, pages=max(1, -(-total // size)),
        marketplaces=_marketplaces(VendorRecord),
    )


@bp.route("/vendors/<marketplace>/<path:vendor_id>")
@login_required
def vendor(marketplace: str, vendor_id: str):
    """One vendor: identity, seller information, link status and its products."""
    session = db()
    item = session.get(VendorRecord, (marketplace, vendor_id)) or abort(404)
    size = current_app.config["QUEUE_PAGE_SIZE"]
    page = _page()
    base = select(ProductRecord).where(ProductRecord.marketplace == marketplace,
                                       ProductRecord.vendor_id == vendor_id)
    total = session.scalar(select(func.count()).select_from(base.subquery()))
    rows = session.scalars(base.order_by(ProductRecord.title).limit(size).offset((page - 1) * size)).all()
    seller_info = (item.metadata_blob or {}).get("seller_info") or {}
    return render_template(
        "data/vendor.html", item=item, products=rows, total=total, page=page,
        pages=max(1, -(-total // size)), seller_info=seller_info,
        resolution=_resolution(ENTITY_VENDOR, marketplace, vendor_id),
    )


# ---------------------------------------------------------------------- runs
@bp.route("/runs")
@login_required
def runs():
    """Start runs, follow queued jobs, and see recent extraction runs and syncs."""
    from jobs.queue import active_jobs_exist
    from models.jobs import ExtractionSchedule, Job
    from review_app.jobs_views import form_options

    session = db()
    jobs = session.scalars(select(Job).order_by(Job.created_at.desc()).limit(30)).all()
    upcoming = session.scalars(
        select(ExtractionSchedule).where(ExtractionSchedule.enabled.is_(True))
        .order_by(ExtractionSchedule.next_run_at).limit(5)
    ).all()
    extraction_runs = session.scalars(
        select(ExtractionRun).order_by(ExtractionRun.started_at.desc()).limit(50)
    ).all()
    searches: dict[str, list[ExtractionSearch]] = {}
    if extraction_runs:
        for search in session.scalars(
            select(ExtractionSearch).where(ExtractionSearch.run_id.in_([r.run_id for r in extraction_runs]))
        ):
            searches.setdefault(search.run_id, []).append(search)
    syncs = session.scalars(select(IdentitySyncRun).order_by(IdentitySyncRun.started_at.desc()).limit(50)).all()
    return render_template(
        "data/runs.html", runs=extraction_runs, searches=searches, syncs=syncs, jobs=jobs,
        upcoming=upcoming, active=active_jobs_exist(session), open=request.args.get("open"),
        **form_options(),
    )
