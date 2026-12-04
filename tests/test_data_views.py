"""Read-only data pages (products, vendors, runs) and the price chart."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

pytest.importorskip("flask")

from identity.users import create_user
from models import Base, ExtractionRun, ExtractionSearch, ProductObservation, ProductRecord, VendorRecord
from review_app import create_app
from review_app.charts import axis_label, nice_ticks, price_history

T0 = datetime(2026, 11, 1, 12, tzinfo=timezone.utc)


@pytest.fixture
def client(tmp_path: Path):
    url = f"sqlite:///{tmp_path / 'local.db'}"
    engine = create_engine(url)
    event.listen(engine, "connect", lambda connection, _: connection.execute("PRAGMA foreign_keys=ON"))
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    with factory() as session:
        session.add_all([
            VendorRecord(marketplace="amazon", vendor_id="SELLER1", name="Loja Exemplo", cnpj="12.345.678/0001-90",
                         storefront_url="https://example.test/store", external_id="F-001",
                         metadata_blob={"seller_info": {"Nome Comercial:": "Loja Exemplo Ltda"}}),
            VendorRecord(marketplace="amazon", vendor_id="SELLER2", name="Sem Cnpj"),
        ])
        session.flush()
        session.add_all([
            ProductRecord(marketplace="amazon", product_id="A1", title="Sementes de Tomate", price=Decimal("12.50"),
                          currency="BRL", vendor_id="SELLER1", url="https://example.test/dp/A1",
                          metadata_blob={"details": {"Marca": "Acme"}, "description": "Boas sementes",
                                         "features": ["Orgânica"], "reviews": [{"title": "Ótimo", "rating": "5"}]}),
            ProductRecord(marketplace="amazon", product_id="A2", title="100% Natural Alface", price=Decimal("0"),
                          currency="BRL", vendor_id=None),
            ProductRecord(marketplace="amazon", product_id="A3", title="=HYPERLINK(\"http://evil\")", price=Decimal("5"),
                          currency="BRL", vendor_id="SELLER2", external_product_id="I-9"),
        ])
        run = ExtractionRun(run_id="r1", marketplace="amazon", status="succeeded", started_at=T0,
                            finished_at=T0 + timedelta(seconds=42), rows_extracted=3, rows_loaded=3,
                            metadata_blob={"extraction": "all"})
        search = ExtractionSearch(search_id="s1", run=run, search_term="sementes", status="succeeded", started_at=T0)
        session.add_all([run, search])
        for day, price in enumerate([10.0, 11.5, 12.5]):
            session.add(ProductObservation(search=search, marketplace="amazon", product_id="A1",
                                           observed_at=T0 + timedelta(days=day), price=Decimal(str(price)),
                                           currency="BRL", position=day + 1, row_hash=f"h{day}"))
        session.commit()
        create_user(session, "ana", "analyst-password")
    app = create_app({"DATABASE_URL": url, "ENGINE": engine, "SECRET_KEY": "test", "WTF_CSRF_ENABLED": False,
                      "SESSION_COOKIE_SECURE": False, "TESTING": True})
    test_client = app.test_client()
    test_client.post("/login", data={"username": "ana", "password": "analyst-password"})
    yield test_client
    engine.dispose()


def _text(response) -> str:
    assert response.status_code == 200, response.status_code
    return response.get_data(as_text=True)


def test_data_pages_require_sign_in(client) -> None:
    client.post("/logout")
    for path in ("/data/products", "/data/products/amazon/A1", "/data/vendors", "/data/runs", "/data/products.csv"):
        assert client.get(path).status_code == 302


def test_products_search_is_literal_and_matches_ids(client) -> None:
    page = _text(client.get("/data/products?q=100%25"))
    assert "100% Natural Alface" in page and "Sementes de Tomate" not in page
    assert "Sementes de Tomate" in _text(client.get("/data/products?q=A1"))
    assert "3 products" in _text(client.get("/data/products"))


def test_product_filters(client) -> None:
    assert "1 products" in _text(client.get("/data/products?missing_price=1"))
    missing_vendor = _text(client.get("/data/products?missing_vendor=1"))
    assert "100% Natural Alface" in missing_vendor and "1 products" in missing_vendor
    linked = _text(client.get("/data/products?link=linked"))
    assert "I-9" in linked and "1 products" in linked
    assert "2 products" in _text(client.get("/data/products?min_price=1&max_price=20"))
    assert "Sementes de Tomate" in _text(client.get("/data/products?vendor=SELLER1"))


def test_product_rows_open_the_product_page(client) -> None:
    page = _text(client.get("/data/products"))
    assert 'class="row-link" href="/data/products/amazon/A1"' in page


def test_product_page_shows_details_vendor_history_and_chart(client) -> None:
    page = _text(client.get("/data/products/amazon/A1"))
    for expected in ("Sementes de Tomate", "BRL 12.50", "Loja Exemplo", "CNPJ 12.345.678/0001-90",
                     "Boas sementes", "Orgânica", "Marca", "Ótimo", "All observations (3)", "“sementes”"):
        assert expected in page
    assert 'class="series-line"' in page and page.count('class="series-dot"') == 3
    assert "chart.js" in page
    assert "not synced yet" in page


def test_product_without_history_has_no_chart(client) -> None:
    page = _text(client.get("/data/products/amazon/A2"))
    assert "series-line" not in page and "chart.js" not in page
    assert "has not been observed in a search" in page


def test_unknown_records_are_404(client) -> None:
    assert client.get("/data/products/amazon/NOPE").status_code == 404
    assert client.get("/data/vendors/amazon/NOPE").status_code == 404


def test_vendors_search_and_vendor_page(client) -> None:
    by_cnpj = _text(client.get("/data/vendors?q=12345678000190"))
    assert "Loja Exemplo" in by_cnpj and "Sem Cnpj" not in by_cnpj
    assert "Loja Exemplo" in _text(client.get("/data/vendors?q=12.345.678"))
    assert "Sem Cnpj" in _text(client.get("/data/vendors?missing_cnpj=1"))
    vendor = _text(client.get("/data/vendors/amazon/SELLER1"))
    for expected in ("Loja Exemplo", "ERP F-001", "Nome Comercial", "Loja Exemplo Ltda", "Sementes de Tomate", "storefront"):
        assert expected in vendor


def test_runs_page_lists_runs_with_searches(client) -> None:
    page = _text(client.get("/data/runs"))
    assert "“sementes”" in page and "42 s" in page and "all mode" in page
    assert "No identity syncs recorded yet." in page


def test_csv_export_respects_filters_and_neutralizes_formulas(client) -> None:
    response = client.get("/data/products.csv?sort=title")
    body = response.get_data(as_text=True).splitlines()
    assert response.mimetype == "text/csv"
    assert body[0].startswith("marketplace,product_id,title")
    assert len(body) == 4
    assert any(line.startswith('amazon,A3,"\'=HYPERLINK') for line in body)
    filtered = client.get("/data/products.csv?q=Tomate").get_data(as_text=True).splitlines()
    assert len(filtered) == 2


def test_nice_ticks_are_round_and_cover_the_range() -> None:
    assert nice_ticks(10, 12.5) == [10.0, 11.0, 12.0, 13.0]
    assert nice_ticks(10, 14.9)[-1] >= 14.9  # the top tick always covers the maximum
    assert nice_ticks(0, 1000) == [0.0, 250.0, 500.0, 750.0, 1000.0]
    flat = nice_ticks(5, 5)
    assert flat[0] < 5 < flat[-1]


def test_price_history_needs_two_priced_points() -> None:
    assert price_history([(T0, 10.0)], "BRL") is None
    assert price_history([(T0, 10.0), (T0 + timedelta(days=1), None)], "BRL") is None
    chart = price_history([(T0 + timedelta(days=1), 12.0), (T0, 10.0)], "BRL")
    assert chart is not None and chart.last_label == "BRL 12.00"
    assert [p["price"] for p in chart.points] == ["BRL 10.00", "BRL 12.00"]  # sorted by time
    assert chart.points[0]["x"] < chart.points[1]["x"]
    assert chart.points[0]["y"] > chart.points[1]["y"]  # higher price is drawn higher


def test_axis_labels_are_compact_on_large_axes() -> None:
    assert [axis_label(v, 100_000) for v in (0, 25_000, 100_000)] == ["0", "25K", "100K"]
    assert axis_label(1_500_000, 2_000_000) == "1.5M"
    assert axis_label(12.5, 14) == "12.50"


def test_product_page_explains_a_missing_vendor(client) -> None:
    # A2 was only seen in search results: the vendor was never looked up.
    page = _text(client.get("/data/products/amazon/A2"))
    assert "only seen in search results" in page and "Everything" in page


@pytest.mark.parametrize(
    "lookup, expected",
    [
        ({"status": "sold_by_marketplace", "sold_by_text": "Vendido por Amazon.com.br"},
         "Sold by the marketplace itself"),
        ({"status": "no_seller_link"}, "showed no seller link"),
        ({"status": "link_without_seller_id"}, "carried no seller ID"),
        ({"status": "found", "vendor_id": "AXYZ"}, "Seller AXYZ was found"),
    ],
)
def test_vendor_missing_reason(lookup, expected) -> None:
    from review_app.data_views import vendor_missing_reason

    assert expected in vendor_missing_reason(lookup)
