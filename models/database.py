"""SQLAlchemy persistence models.

These classes are deliberately separate from the Pydantic extraction contracts.
The identifiers are strings (rather than PostgreSQL UUID objects) because the
existing sink and ProductItem API already use strings and this keeps offline
SQLite tests and PostgreSQL migrations consistent.
"""

from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Dict, List, Optional
from uuid import uuid4

from sqlalchemy import (
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    JSON,
    Numeric,
    String,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


def utc_now() -> datetime:
    """Return a timezone-aware UTC timestamp for ORM defaults."""
    return datetime.now(timezone.utc)


def new_id() -> str:
    """Create a string identifier compatible with the existing application API."""
    return str(uuid4())


class Base(DeclarativeBase):
    """Declarative registry for production migrations and schema inspection."""


class VendorRecord(Base):
    """Marketplace seller; seller IDs are only unique within a marketplace."""

    __tablename__ = "vendors"

    marketplace: Mapped[str] = mapped_column(String(100), primary_key=True)
    vendor_id: Mapped[str] = mapped_column(String(255), primary_key=True)
    name: Mapped[str] = mapped_column(String(500), nullable=False)
    url: Mapped[Optional[str]] = mapped_column(String(2048))
    extracted_phones: Mapped[List[Any]] = mapped_column(JSON, default=list, nullable=False)
    extracted_emails: Mapped[List[Any]] = mapped_column(JSON, default=list, nullable=False)
    external_id: Mapped[Optional[str]] = mapped_column(String(255), index=True)
    cnpj: Mapped[Optional[str]] = mapped_column(String(32))
    storefront_url: Mapped[Optional[str]] = mapped_column(String(2048))
    metadata_blob: Mapped[Dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)

    products: Mapped[List["ProductRecord"]] = relationship(
        back_populates="vendor", overlaps="observations,product"
    )


class ExtractionRun(Base):
    __tablename__ = "extraction_runs"

    run_id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    marketplace: Mapped[str] = mapped_column(String(100), nullable=False, index=True)
    status: Mapped[str] = mapped_column(String(40), nullable=False, index=True)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, nullable=False)
    finished_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    config_hash: Mapped[Optional[str]] = mapped_column(String(128))
    requested_by: Mapped[Optional[str]] = mapped_column(String(255))
    source: Mapped[Optional[str]] = mapped_column(String(255))
    rows_extracted: Mapped[int] = mapped_column(default=0, nullable=False)
    rows_loaded: Mapped[int] = mapped_column(default=0, nullable=False)
    rows_failed: Mapped[int] = mapped_column(default=0, nullable=False)
    error_message: Mapped[Optional[str]] = mapped_column(String(4000))
    metadata_blob: Mapped[Dict[str, Any]] = mapped_column("metadata", JSON, default=dict, nullable=False)

    searches: Mapped[List["ExtractionSearch"]] = relationship(
        back_populates="run", cascade="all, delete-orphan"
    )


class ExtractionSearch(Base):
    __tablename__ = "extraction_searches"

    search_id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    run_id: Mapped[str] = mapped_column(
        ForeignKey("extraction_runs.run_id", ondelete="CASCADE"), nullable=False, index=True
    )
    search_term: Mapped[str] = mapped_column(String(500), nullable=False)
    sort_strategy: Mapped[Optional[str]] = mapped_column(String(100))
    requested_limit: Mapped[Optional[int]] = mapped_column()
    rows_extracted: Mapped[int] = mapped_column(default=0, nullable=False)
    status: Mapped[str] = mapped_column(String(40), nullable=False, index=True)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, nullable=False)
    finished_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))

    run: Mapped[ExtractionRun] = relationship(back_populates="searches")
    observations: Mapped[List["ProductObservation"]] = relationship(
        back_populates="search", cascade="all, delete-orphan"
    )


class ProductRecord(Base):
    """Canonical product, identified by ``(marketplace, product_id)``.

    Marketplace IDs (for example ASINs shared by several Amazon sites) are only
    unique within one marketplace configuration.
    """

    __tablename__ = "products"
    __table_args__ = (
        UniqueConstraint("marketplace", "external_product_id", name="uq_products_marketplace_external_id"),
        Index("ix_products_marketplace_title", "marketplace", "title"),
        Index("ix_products_marketplace_vendor_id", "marketplace", "vendor_id"),
        # NO ACTION: a vendor that products reference cannot be deleted.
        # (A column-list SET NULL needs PostgreSQL 15+ and is not portable.)
        ForeignKeyConstraint(
            ["marketplace", "vendor_id"],
            ["vendors.marketplace", "vendors.vendor_id"],
            name="fk_products_vendor",
        ),
    )

    # Marketplace identity is supplied by the sink; there is no safe default.
    marketplace: Mapped[str] = mapped_column(String(100), primary_key=True)
    product_id: Mapped[str] = mapped_column(String(255), primary_key=True)
    external_product_id: Mapped[Optional[str]] = mapped_column(String(255))
    title: Mapped[str] = mapped_column(String(1000), nullable=False)
    url: Mapped[Optional[str]] = mapped_column(String(2048))
    price: Mapped[Optional[Decimal]] = mapped_column(Numeric(18, 4))
    currency: Mapped[Optional[str]] = mapped_column(String(12))
    vendor_id: Mapped[Optional[str]] = mapped_column(String(255))
    metadata_blob: Mapped[Dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, onupdate=utc_now, nullable=False
    )

    vendor: Mapped[Optional[VendorRecord]] = relationship(
        back_populates="products", overlaps="observations,product"
    )
    observations: Mapped[List["ProductObservation"]] = relationship(
        back_populates="product", overlaps="products,vendor"
    )


class ProductObservation(Base):
    __tablename__ = "product_observations"
    __table_args__ = (
        UniqueConstraint("search_id", "product_id", "row_hash", name="uq_observation_search_product_hash"),
        Index("ix_observations_product_observed_at", "marketplace", "product_id", "observed_at"),
        Index("ix_observations_search_position", "search_id", "position"),
        ForeignKeyConstraint(
            ["marketplace", "product_id"],
            ["products.marketplace", "products.product_id"],
            ondelete="CASCADE",
            name="fk_observations_product",
        ),
        ForeignKeyConstraint(
            ["marketplace", "vendor_id"],
            ["vendors.marketplace", "vendors.vendor_id"],
            name="fk_observations_vendor",
        ),
    )

    observation_id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    search_id: Mapped[str] = mapped_column(
        ForeignKey("extraction_searches.search_id", ondelete="CASCADE"), nullable=False
    )
    marketplace: Mapped[str] = mapped_column(String(100), nullable=False)
    product_id: Mapped[str] = mapped_column(String(255), nullable=False)
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, nullable=False)
    title: Mapped[Optional[str]] = mapped_column(String(1000))
    url: Mapped[Optional[str]] = mapped_column(String(2048))
    price: Mapped[Optional[Decimal]] = mapped_column(Numeric(18, 4))
    currency: Mapped[Optional[str]] = mapped_column(String(12))
    vendor_id: Mapped[Optional[str]] = mapped_column(String(255))
    position: Mapped[Optional[int]] = mapped_column()
    raw_payload: Mapped[Dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)
    row_hash: Mapped[str] = mapped_column(String(128), nullable=False)

    search: Mapped[ExtractionSearch] = relationship(back_populates="observations")
    product: Mapped[ProductRecord] = relationship(
        back_populates="observations", overlaps="vendor"
    )
    vendor: Mapped[Optional[VendorRecord]] = relationship(overlaps="product")


# "Contains" searches (title ILIKE '%text%') in the data pages use these trigram
# indexes on PostgreSQL (migration 0007); other engines get a plain index.
Index("ix_products_title_trgm", ProductRecord.__table__.c.title,
      postgresql_using="gin", postgresql_ops={"title": "gin_trgm_ops"})
Index("ix_vendors_name_trgm", VendorRecord.__table__.c.name,
      postgresql_using="gin", postgresql_ops={"name": "gin_trgm_ops"})


class ProductRelation(Base):
    """A recommendation seen on a product page (e.g. "customers also viewed").

    One row per (product, related product, relation); repeated sightings update
    ``last_seen_at``, ``position`` and ``times_seen``.
    """

    __tablename__ = "product_relations"
    __table_args__ = (
        ForeignKeyConstraint(["marketplace", "product_id"], ["products.marketplace", "products.product_id"],
                             ondelete="CASCADE", name="fk_relations_product"),
        ForeignKeyConstraint(["marketplace", "related_product_id"],
                             ["products.marketplace", "products.product_id"],
                             ondelete="CASCADE", name="fk_relations_related_product"),
        Index("ix_relations_related", "marketplace", "related_product_id"),
    )

    marketplace: Mapped[str] = mapped_column(String(100), primary_key=True)
    product_id: Mapped[str] = mapped_column(String(255), primary_key=True)
    related_product_id: Mapped[str] = mapped_column(String(255), primary_key=True)
    relation: Mapped[str] = mapped_column(String(40), primary_key=True)
    position: Mapped[Optional[int]] = mapped_column()
    times_seen: Mapped[int] = mapped_column(default=1, nullable=False)
    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, nullable=False)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, nullable=False)


class ProductOwnershipOverride(Base):
    """An analyst's verdict that a product is ours (or a competitor's).

    Wins over the title rules in ``configs/opportunities.yml``.
    """

    __tablename__ = "product_ownership_overrides"
    __table_args__ = (
        ForeignKeyConstraint(["marketplace", "product_id"], ["products.marketplace", "products.product_id"],
                             ondelete="CASCADE", name="fk_ownership_product"),
    )

    marketplace: Mapped[str] = mapped_column(String(100), primary_key=True)
    product_id: Mapped[str] = mapped_column(String(255), primary_key=True)
    is_ours: Mapped[bool] = mapped_column(nullable=False)
    decided_by: Mapped[Optional[str]] = mapped_column(String(150))
    decided_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, nullable=False)
