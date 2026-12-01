"""Local (scraped) records as matchable field dictionaries, and link writes.

The field names here describe *our* schema, so they are fixed; how they map to
the external table is configured in YAML.
"""

import hashlib
import json
import re
from collections.abc import Iterator
from typing import Any, Optional

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from models.database import ProductRecord, VendorRecord
from models.identity import ENTITY_PRODUCT, ENTITY_VENDOR
from pipeline.normalization import seller_info_name


class LinkConflict(Exception):
    """The external record is already linked to another local record."""


VENDOR_FIELDS = ("name", "trade_name", "cnpj", "phone", "email")
PRODUCT_FIELDS = ("title", "price", "currency", "ean", "brand")
LOCAL_FIELDS = {ENTITY_VENDOR: VENDOR_FIELDS, ENTITY_PRODUCT: PRODUCT_FIELDS}

_PHONE_KEY = re.compile(r"telefone|phone|celular|whatsapp", re.IGNORECASE)
_EAN_KEY = re.compile(r"\b(ean|gtin|upc|c[oó]digo de barras|barcode)\b", re.IGNORECASE)
_BRAND_KEY = re.compile(r"\b(marca|brand|fabricante|manufacturer)\b", re.IGNORECASE)


def _seller_value(seller_info: Any, pattern: re.Pattern[str]) -> list[str]:
    if not isinstance(seller_info, dict):
        return []
    return [
        str(value).strip()
        for key, value in seller_info.items()
        if isinstance(key, str) and pattern.search(key) and value and str(value).strip()
    ]


def vendor_fields(vendor: VendorRecord) -> dict[str, Any]:
    """Matchable fields of a scraped vendor (see ``VENDOR_FIELDS``)."""
    seller_info = (vendor.metadata_blob or {}).get("seller_info") or {}
    phones = [str(p) for p in (vendor.extracted_phones or []) if p]
    phones += [p for p in _seller_value(seller_info, _PHONE_KEY) if p not in phones]
    trade_name = seller_info_name(seller_info)
    return {
        "name": vendor.name,
        "trade_name": trade_name if trade_name and trade_name != vendor.name else None,
        "cnpj": vendor.cnpj,
        "phone": phones or None,
        "email": [str(e) for e in (vendor.extracted_emails or []) if e] or None,
    }


def product_fields(product: ProductRecord) -> dict[str, Any]:
    """Matchable fields of a scraped product (see ``PRODUCT_FIELDS``)."""
    details = (product.metadata_blob or {}).get("details") or {}
    ean = _seller_value(details, _EAN_KEY)
    brand = _seller_value(details, _BRAND_KEY)
    return {
        "title": product.title,
        "price": float(product.price) if product.price is not None else None,
        "currency": product.currency,
        "ean": ean or None,
        "brand": brand[0] if brand else None,
    }


def fingerprint(fields: dict[str, Any]) -> str:
    """Stable hash of the matched local fields, used to detect changes between syncs."""
    encoded = json.dumps(fields, sort_keys=True, default=str, ensure_ascii=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def iter_local(
    session: Session, entity: str, marketplace: Optional[str], batch_size: int = 200
) -> Iterator[tuple[str, str, dict[str, Any]]]:
    """Yield ``(marketplace, local_id, fields)`` in bounded keyset batches."""
    model, id_column, to_fields = _entity(entity)
    last: Optional[tuple[str, str]] = None
    while True:
        statement = select(model).order_by(model.marketplace, id_column).limit(batch_size)
        if marketplace:
            statement = statement.where(model.marketplace == marketplace)
        if last is not None:
            statement = statement.where(
                (model.marketplace > last[0])
                | ((model.marketplace == last[0]) & (id_column > last[1]))
            )
        rows = session.scalars(statement).all()
        if not rows:
            return
        for row in rows:
            yield row.marketplace, getattr(row, id_column.key), to_fields(row)
        last = (rows[-1].marketplace, getattr(rows[-1], id_column.key))
        session.expunge_all()


def set_link(session: Session, entity: str, marketplace: str, local_id: str, external_key: Optional[str]) -> None:
    """Write (or clear) the local external ID in the caller's transaction."""
    model, id_column, _ = _entity(entity)
    column = model.external_id if entity == ENTITY_VENDOR else model.external_product_id
    if external_key is not None and entity == ENTITY_PRODUCT:
        # products has a unique (marketplace, external_product_id) constraint.
        holder = session.scalar(
            select(id_column).where(
                model.marketplace == marketplace,
                column == external_key,
                id_column != local_id,
            )
        )
        if holder is not None:
            raise LinkConflict(
                f"external product {external_key!r} is already linked to product {holder!r}"
            )
    result = session.execute(
        update(model)
        .where(model.marketplace == marketplace, id_column == local_id)
        .values({column.key: external_key})
    )
    if result.rowcount == 0:
        raise LookupError(f"{entity} {marketplace}/{local_id} no longer exists")


def _entity(entity: str) -> tuple[Any, Any, Any]:
    if entity == ENTITY_VENDOR:
        return VendorRecord, VendorRecord.vendor_id, vendor_fields
    if entity == ENTITY_PRODUCT:
        return ProductRecord, ProductRecord.product_id, product_fields
    raise ValueError(f"Unknown entity {entity!r}")
