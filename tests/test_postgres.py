"""Integration tests against a real PostgreSQL server.

Skipped unless ``TEST_DATABASE_URL`` points at a PostgreSQL server where the
user may create databases and roles (CI uses a disposable postgres service).
Each session works in its own throwaway database, dropped at the end.
"""

import os
import threading
import uuid
from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy import create_engine, make_url, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import sessionmaker

ADMIN_URL = os.getenv("TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(
    not ADMIN_URL or not ADMIN_URL.startswith("postgresql"),
    reason="set TEST_DATABASE_URL to a PostgreSQL server to run these tests",
)
ROOT = Path(__file__).parents[1]


@pytest.fixture(scope="module")
def database_url():
    name = f"pymarket_test_{uuid.uuid4().hex[:10]}"
    admin = create_engine(ADMIN_URL, isolation_level="AUTOCOMMIT")
    with admin.connect() as connection:
        connection.execute(text(f'CREATE DATABASE "{name}"'))
    url = make_url(ADMIN_URL).set(database=name).render_as_string(hide_password=False)
    previous = os.environ.get("DATABASE_URL")
    os.environ["DATABASE_URL"] = url  # read by alembic/env.py
    try:
        _alembic("upgrade", "head")
        yield url
    finally:
        if previous is None:
            os.environ.pop("DATABASE_URL", None)
        else:
            os.environ["DATABASE_URL"] = previous
        with admin.connect() as connection:
            connection.execute(text(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = :name AND pid <> pg_backend_pid()"
            ), {"name": name})
            connection.execute(text(f'DROP DATABASE IF EXISTS "{name}"'))
        admin.dispose()


def _alembic(command: str, revision: str) -> None:
    from alembic import command as alembic_command
    from alembic.config import Config

    config = Config(str(ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(ROOT / "alembic"))
    getattr(alembic_command, command)(config, revision)


@pytest.fixture
def factory(database_url):
    engine = create_engine(database_url)
    with engine.begin() as connection:  # each test starts from empty tables
        connection.execute(text(
            "TRUNCATE identity_review_events, identity_candidates, identity_resolutions, identity_sync_runs, "
            "jobs, extraction_schedules, product_observations, extraction_searches, extraction_runs, "
            "products, vendors, users CASCADE"
        ))
    yield sessionmaker(bind=engine, expire_on_commit=False)
    engine.dispose()


# -------------------------------------------------------------- migrations
def test_migrations_match_the_models_and_round_trip(database_url) -> None:
    from alembic.autogenerate import compare_metadata
    from alembic.migration import MigrationContext

    from models import Base

    def drift() -> list:
        engine = create_engine(database_url)
        with engine.connect() as connection:
            differences = compare_metadata(MigrationContext.configure(connection), Base.metadata)
        engine.dispose()
        return differences

    assert drift() == []
    _alembic("downgrade", "base")
    _alembic("upgrade", "head")
    assert drift() == []


# -------------------------------------------------------------------- sink
def test_sink_upserts_records_runs_and_keeps_vendor_links(factory, database_url) -> None:
    from models import ExtractionRunRequest, ProductObservation, ProductRecord
    from pipeline import PostgreSQLSink

    sink = PostgreSQLSink(database_url, marketplace="amazon")
    try:
        sink.load_vendor({"vendor_id": "S1", "name": "Loja", "cnpj": "12.345.678/0001-90"})
        sink.start_run(ExtractionRunRequest(marketplace="amazon", source="test"))
        sink.start_search("seeds", None, 10)
        sink.load_product({"product_id": "P1", "title": "Seeds", "price": 10, "currency": "BRL", "vendor_id": "S1"})
        sink.finish_search("succeeded", 1)
        sink.load_product({"product_id": "P1", "title": "Seeds", "price": 10, "currency": "BRL", "vendor_id": "S1",
                           "metadata": {"details": {"Marca": "Isla"}, "description": "Good seeds"}})
        # A later search-only run must not erase the stored vendor link or details.
        sink.load_product({"product_id": "P1", "title": "Seeds v2", "price": 9.5, "currency": "BRL", "vendor_id": None,
                           "metadata": {"badge": "best seller"}})
        sink.finish_run("succeeded", 1)
    finally:
        sink.close()
    with factory() as session:
        product = session.get(ProductRecord, ("amazon", "P1"))
        assert (product.title, product.price, product.vendor_id) == ("Seeds v2", Decimal("9.5000"), "S1")
        assert product.metadata_blob == {"details": {"Marca": "Isla"}, "description": "Good seeds", "badge": "best seller"}
        assert product.created_at < product.updated_at  # first-seen date survives updates
        assert session.scalar(select(ProductObservation.position)) == 1


# --------------------------------------------- identity: read-only guarantee
@pytest.fixture
def erp(database_url):
    """An ``erp.suppliers`` table plus a login that may only read it."""
    admin = create_engine(database_url)
    role = f"erp_reader_{uuid.uuid4().hex[:8]}"
    password = uuid.uuid4().hex
    with admin.begin() as connection:
        connection.execute(text("DROP SCHEMA IF EXISTS erp CASCADE"))
        connection.execute(text("CREATE SCHEMA erp"))
        connection.execute(text(
            "CREATE TABLE erp.suppliers (supplier_code text PRIMARY KEY, tax_id text, legal_name text, "
            "trade_name text, phone text)"
        ))
        connection.execute(text(
            "INSERT INTO erp.suppliers VALUES "
            "('F-1', '11.222.333/0001-81', 'Loja Exemplo Comércio Ltda', 'Loja Exemplo', NULL), "
            "('F-2', '98765432000110', 'Agro Verde Comercio', NULL, NULL), "
            "('F-3', '11111111000111', 'Agro Verde Comércio de Sementes', NULL, NULL)"
        ))
        connection.execute(text(f"CREATE ROLE {role} LOGIN PASSWORD '{password}'"))
        connection.execute(text(f"GRANT USAGE ON SCHEMA erp TO {role}"))
        connection.execute(text(f"GRANT SELECT ON erp.suppliers TO {role}"))
    reader_url = make_url(database_url).set(username=role, password=password).render_as_string(hide_password=False)
    yield {"reader_url": reader_url, "admin": admin}
    with admin.begin() as connection:
        connection.execute(text("DROP SCHEMA erp CASCADE"))
        connection.execute(text(f"DROP OWNED BY {role}"))
        connection.execute(text(f"DROP ROLE {role}"))
    admin.dispose()


def _suppliers(engine) -> list:
    with engine.connect() as connection:
        return connection.execute(text("SELECT * FROM erp.suppliers ORDER BY supplier_code")).all()


def test_sync_works_through_a_select_only_login_and_changes_nothing(factory, erp) -> None:
    from identity import ExternalSource, IdentitySync, load_identity_config
    from models import IdentityResolution, VendorRecord

    with factory() as session:
        session.add_all([
            VendorRecord(marketplace="amazon", vendor_id="S1", name="Loja Sementes", cnpj="11222333000181"),
            VendorRecord(marketplace="amazon", vendor_id="S2", name="Agro Verde Comercio"),
        ])
        session.commit()
    before = _suppliers(erp["admin"])
    config = load_identity_config("vendor", ROOT / "tests" / "fixtures" / "identity_golden")
    source = ExternalSource(config, erp["reader_url"])
    try:
        result = IdentitySync(factory, config, source).run()
        reader = source.engine
        # The reader login itself cannot write, whatever the code tried.
        with pytest.raises(DBAPIError, match="permission denied|read-only"):
            with reader.begin() as connection:
                connection.execute(text("UPDATE erp.suppliers SET phone = 'x'"))
    finally:
        source.close()

    assert result.counts == {"linked": 1, "pending_review": 1}
    assert _suppliers(erp["admin"]) == before
    with factory() as session:
        linked = session.scalar(select(IdentityResolution).where(IdentityResolution.local_id == "S1"))
        assert linked.external_key == "F-1"
        assert session.get(VendorRecord, ("amazon", "S1")).external_id == "F-1"


def test_external_connections_are_read_only_even_with_full_access_credentials(erp, database_url) -> None:
    from identity import ExternalSource, load_identity_config

    config = load_identity_config("vendor", ROOT / "tests" / "fixtures" / "identity_golden")
    source = ExternalSource(config, database_url)  # owner/superuser credentials
    try:
        with pytest.raises(DBAPIError, match="read-only transaction"):
            with source.engine.begin() as connection:
                connection.execute(text("DELETE FROM erp.suppliers"))
    finally:
        source.close()
    assert len(_suppliers(erp["admin"])) == 3


# ------------------------------------------------------------ concurrency
def test_two_analysts_cannot_both_decide_the_same_record(factory, erp) -> None:
    from identity import ExternalSource, IdentitySync, load_identity_config, review
    from identity.users import create_user
    from models import IdentityResolution, VendorRecord

    with factory() as session:
        session.add(VendorRecord(marketplace="amazon", vendor_id="S2", name="Agro Verde Comercio"))
        session.commit()
        ana = create_user(session, "ana", "analyst-password")
        bia = create_user(session, "bia", "analyst-password")
    config = load_identity_config("vendor", ROOT / "tests" / "fixtures" / "identity_golden")
    source = ExternalSource(config, erp["reader_url"])
    try:
        IdentitySync(factory, config, source).run()
    finally:
        source.close()
    with factory() as session:
        seen = session.scalar(select(IdentityResolution))
        candidates = [c.candidate_id for c in seen.candidates]
    with factory() as first, factory() as second:
        review.accept(first, seen.resolution_id, seen.version, candidates[0], ana.user_id)
        with pytest.raises(review.ConcurrentReview):
            review.accept(second, seen.resolution_id, seen.version, candidates[1], bia.user_id)


def test_parallel_workers_never_claim_the_same_job(factory) -> None:
    from identity.users import create_user
    from jobs.params import ExtractionJobParams
    from jobs.queue import claim_next, enqueue

    with factory() as session:
        admin = create_user(session, "admin", "admin-password", is_admin=True)
        enqueue(session, ExtractionJobParams(marketplace="amazon", search="seeds"), admin)
    claimed: list = []
    barrier = threading.Barrier(8)

    def worker(index: int) -> None:
        with factory() as session:
            barrier.wait()
            job = claim_next(session, f"worker-{index}")
            if job is not None:
                claimed.append(job.job_id)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(claimed) == 1


def test_also_viewed_relations_count_sightings_and_never_overwrite_products(factory, database_url) -> None:
    from models import ProductRecord, ProductRelation
    from pipeline import PostgreSQLSink

    sink = PostgreSQLSink(database_url, marketplace="amazon")
    related = [
        {"relation": "also_viewed", "product_id": "R1", "position": 1, "title": "Short carousel title",
         "url": "https://example.test/dp/R1", "price": 5.0, "currency": "R$"},
        {"relation": "also_viewed", "product_id": "R2", "position": 2, "title": "Two", "url": None,
         "price": None, "currency": None},
        {"relation": "also_viewed", "product_id": "P1", "position": 3, "title": "Itself"},  # ignored
    ]
    try:
        # R1 is already stored with full details from its own page.
        sink.load_product({"product_id": "R1", "title": "Full R1 title from its page", "price": 7.5,
                           "currency": "BRL", "vendor_id": None, "metadata": {"description": "rich"}})
        for _ in range(2):
            sink.load_product({"product_id": "P1", "title": "Main", "price": 10, "currency": "BRL",
                               "vendor_id": None, "metadata": {"description": "main", "related": related}})
    finally:
        sink.close()
    with factory() as session:
        rows = {r.related_product_id: r for r in session.scalars(select(ProductRelation))}
        r1, r2 = session.get(ProductRecord, ("amazon", "R1")), session.get(ProductRecord, ("amazon", "R2"))
        main = session.get(ProductRecord, ("amazon", "P1"))
    assert set(rows) == {"R1", "R2"} and rows["R1"].times_seen == 2 and rows["R2"].position == 2
    assert (r1.title, r1.price, r1.metadata_blob) == ("Full R1 title from its page", Decimal("7.5000"),
                                                      {"description": "rich"})
    assert (r2.title, r2.price) == ("Two", None)
    assert "related" not in main.metadata_blob  # stored as relations, not in metadata


def test_customers_from_a_table_with_suppliers_and_padded_char_codes(factory, database_url) -> None:
    """ftclcr00-like: composite key (codigo char + tipo_cliente), C and F rows."""
    from identity import ExternalSource, IdentitySync, IdentityConfig
    from models import VendorRecord

    admin = create_engine(database_url)
    with admin.begin() as connection:
        connection.execute(text("DROP SCHEMA IF EXISTS erp CASCADE"))
        connection.execute(text("CREATE SCHEMA erp"))
        connection.execute(text(
            "CREATE TABLE erp.ftclcr00 (codigo char(8), tipo_cliente char(1), codigo_contribuinte_alfa varchar(20), "
            "razao_social varchar(200), PRIMARY KEY (codigo, tipo_cliente))"
        ))
        connection.execute(text(
            "INSERT INTO erp.ftclcr00 VALUES ('245800', 'C', '11.222.333/0001-81', 'Sementes Horizonte Ltda'), "
            "('245800', 'F', '11.222.333/0001-81', 'Sementes Horizonte Ltda')"
        ))
    config = IdentityConfig.model_validate({
        "entity": "vendor",
        "target": {"schema": "erp", "table": "ftclcr00", "key": ["codigo", "tipo_cliente"],
                   "where": {"tipo_cliente": "C"},
                   "fields": {"cnpj": "codigo_contribuinte_alfa", "name": "razao_social"}},
        "narrowing": [{"strategy": "exact", "field": "cnpj", "normalize": "digits",
                       "variants": ["raw", "normalized", "formatted_cnpj"]}],
        "signals": {"cnpj": {"comparer": "exact", "normalize": "cnpj", "weight": 1, "decisive": True}},
    })
    with factory() as session:
        session.add(VendorRecord(marketplace="amazon", vendor_id="S1", name="Horizonte", cnpj="11222333000181"))
        session.commit()
    source = ExternalSource(config, database_url)
    try:
        assert IdentitySync(factory, config, source).run().counts == {"linked": 1}
    finally:
        source.close()
        with admin.begin() as connection:
            connection.execute(text("DROP SCHEMA erp CASCADE"))
        admin.dispose()
    with factory() as session:
        assert session.get(VendorRecord, ("amazon", "S1")).external_id == "245800C"  # char padding trimmed
