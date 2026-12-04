"""Offline tests for identity resolution: SQLite plays both our DB and the ERP."""

from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import Column, MetaData, String, Table, create_engine, event, insert, select
from sqlalchemy.orm import sessionmaker

from identity import ExternalSource, IdentityConfig, IdentitySync, decide, load_identity_config, score
from identity import review
from identity.normalize import casefold_unaccent, digits, formatted_cnpj
from identity.users import UserError, authenticate, create_user
from models import Base, ProductRecord, VendorRecord
from models.config_reader import ConfigValidationError
from models.identity import (
    CANDIDATE_ACCEPTED,
    CANDIDATE_OPEN,
    CANDIDATE_REJECTED,
    LINKED,
    METHOD_AUTO,
    METHOD_HUMAN,
    NO_MATCH,
    PENDING_REVIEW,
    IdentityResolution,
    IdentityReviewEvent,
    IdentitySyncRun,
)

VENDOR_CONFIG: dict[str, Any] = {
    "entity": "vendor",
    "target": {
        "table": "suppliers",
        "key": "supplier_code",
        "fields": {"cnpj": "tax_id", "name": "legal_name", "phone": "phone"},
    },
    "narrowing": [
        {"strategy": "exact", "field": "cnpj", "normalize": "digits",
         "variants": ["raw", "normalized", "formatted_cnpj"]},
        {"strategy": "prefix", "field": "name", "normalize": "casefold_unaccent", "length": 6},
        {"strategy": "tokens", "field": "name", "normalize": "casefold_unaccent", "min_token_length": 4},
        {"strategy": "pg_trgm", "field": "name"},
    ],
    "signals": {
        "cnpj": {"comparer": "exact", "normalize": "digits", "weight": 0.6, "decisive": True},
        "name": {"comparer": "fuzzy_token_set", "normalize": "casefold_unaccent", "weight": 0.3},
        "phone": {"comparer": "exact", "normalize": "digits", "weight": 0.1},
    },
    "thresholds": {"auto_accept": 95, "review_floor": 60, "ambiguity_margin": 10},
}

ERP_SUPPLIERS = [
    {"supplier_code": "F-001", "tax_id": "12.345.678/0001-90", "legal_name": "Sementes São José Ltda", "phone": "(31) 3333-4444"},
    {"supplier_code": "F-002", "tax_id": "98765432000110", "legal_name": "Agro Verde Comercio", "phone": None},
    {"supplier_code": "F-003", "tax_id": "11111111000111", "legal_name": "Agro Verde Comércio de Sementes", "phone": None},
    {"supplier_code": "F-004", "tax_id": None, "legal_name": "100% Natural Ltda", "phone": None},
    {"supplier_code": "F-005", "tax_id": None, "legal_name": "1000 Naturais SA", "phone": None},
]


@pytest.fixture
def erp(tmp_path: Path):
    engine = create_engine(f"sqlite:///{tmp_path / 'erp.db'}")
    metadata = MetaData()
    suppliers = Table(
        "suppliers", metadata,
        Column("supplier_code", String, primary_key=True),
        Column("tax_id", String), Column("legal_name", String), Column("phone", String),
    )
    metadata.create_all(engine)
    with engine.begin() as connection:
        connection.execute(insert(suppliers), ERP_SUPPLIERS)
    yield engine
    engine.dispose()


@pytest.fixture
def local_db(tmp_path: Path):
    engine = create_engine(f"sqlite:///{tmp_path / 'local.db'}")
    event.listen(engine, "connect", lambda connection, _: connection.execute("PRAGMA foreign_keys=ON"))
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    yield factory
    engine.dispose()


def _config(**overrides: Any) -> IdentityConfig:
    return IdentityConfig.model_validate({**VENDOR_CONFIG, **overrides})


def _add_vendor(factory, vendor_id: str, name: str, cnpj: str | None = None, marketplace: str = "amazon") -> None:
    with factory() as session:
        session.add(VendorRecord(marketplace=marketplace, vendor_id=vendor_id, name=name, cnpj=cnpj))
        session.commit()


def _sync(factory, erp, config=None, **kwargs):
    config = config or _config()
    source = ExternalSource(config, erp)
    return IdentitySync(factory, config, source).run(**kwargs)


def _resolution(factory, local_id: str, marketplace: str = "amazon") -> IdentityResolution:
    with factory() as session:
        resolution = session.scalar(select(IdentityResolution).where(
            IdentityResolution.local_id == local_id, IdentityResolution.marketplace == marketplace
        ))
        assert resolution is not None
        _ = list(resolution.candidates)
        return resolution


def _external_id(factory, vendor_id: str, marketplace: str = "amazon") -> str | None:
    with factory() as session:
        return session.get(VendorRecord, (marketplace, vendor_id)).external_id


# ----------------------------------------------------------- normalization
def test_normalizers_are_engine_independent() -> None:
    assert digits("12.345.678/0001-90") == "12345678000190"
    assert formatted_cnpj("12345678000190") == "12.345.678/0001-90"
    assert formatted_cnpj("123") is None
    assert casefold_unaccent("  Sementes SÃO   José, LTDA. ") == "sementes sao jose ltda"


# ------------------------------------------------------------ configuration
def test_config_rejects_unmapped_fields_and_inverted_thresholds() -> None:
    with pytest.raises(ValueError, match="not mapped"):
        _config(signals={"email": {"comparer": "exact", "weight": 1}})
    with pytest.raises(ValueError, match="review_floor"):
        _config(thresholds={"auto_accept": 50, "review_floor": 60})


def test_repository_identity_configs_load(tmp_path: Path) -> None:
    configs = Path(__file__).parents[1] / "configs" / "identity"
    assert load_identity_config("vendor", configs).entity == "vendor"
    assert load_identity_config("product", configs).entity == "product"

    (tmp_path / "vendor.yml").write_text((configs / "product.yml").read_text())
    with pytest.raises(ConfigValidationError, match="declares entity"):
        load_identity_config("vendor", tmp_path)


def test_sync_rejects_fields_the_local_entity_does_not_have(local_db, erp) -> None:
    config = _config(target={**VENDOR_CONFIG["target"], "fields": {"cnpj": "tax_id", "name": "legal_name", "phone": "phone", "sku": "tax_id"}})
    with pytest.raises(ValueError, match="Unknown local vendor field"):
        IdentitySync(local_db, config, ExternalSource(config, erp))


# -------------------------------------------------------------- narrowing
def test_exact_narrowing_finds_formatted_cnpj_stored_in_the_erp(erp) -> None:
    rows = ExternalSource(_config(), erp).candidates({"cnpj": "12345678000190", "name": None})
    assert [row["key"] for row in rows] == ["F-001"]


def test_prefix_narrowing_matches_accented_external_names(erp) -> None:
    rows = ExternalSource(_config(), erp).candidates({"cnpj": None, "name": "SEMENTES SAO JOSE"})
    assert "F-001" in [row["key"] for row in rows]


def test_like_narrowing_escapes_wildcards(erp) -> None:
    rows = ExternalSource(_config(), erp).candidates({"cnpj": None, "name": "100% Natural"})
    assert [row["key"] for row in rows] == ["F-004"]


def test_external_table_must_have_the_configured_columns(erp) -> None:
    config = _config(target={**VENDOR_CONFIG["target"], "key": "missing_column"})
    with pytest.raises(ValueError, match="missing_column"):
        ExternalSource(config, erp)


# ---------------------------------------------------------------- scoring
def test_decisive_exact_match_scores_100() -> None:
    value, signals = score(_config(), {"cnpj": "12345678000190", "name": "Other"}, {"cnpj": "12.345.678/0001-90", "name": "X"})
    assert value == 100
    assert signals["cnpj"]["similarity"] == 100


def test_conflicting_decisive_signal_caps_below_auto_accept() -> None:
    value, _ = score(_config(), {"cnpj": "1", "name": "Agro Verde"}, {"cnpj": "2", "name": "Agro Verde"})
    assert value < 95


def test_missing_signals_are_left_out_of_the_mean() -> None:
    value, signals = score(_config(), {"cnpj": None, "name": "Agro Verde Comercio"}, {"cnpj": "9", "name": "Agro Verde Comercio"})
    assert value == 100
    assert signals["cnpj"]["similarity"] is None


def test_close_candidates_go_to_review_even_above_auto_accept() -> None:
    rows = [
        {"key": "A", "fields": {"name": "Agro Verde Comercio"}},
        {"key": "B", "fields": {"name": "Agro Verde Comercio Ltda"}},
    ]
    decision = decide(_config(), {"name": "Agro Verde Comercio"}, rows)
    assert decision.state == PENDING_REVIEW
    assert [c.key for c in decision.candidates] == ["A", "B"]


# ------------------------------------------------------------------- sync
def test_sync_auto_links_queues_and_records_no_match(local_db, erp) -> None:
    _add_vendor(local_db, "S1", "Loja Sementes", cnpj="12.345.678/0001-90")   # CNPJ match
    _add_vendor(local_db, "S2", "Agro Verde Comercio")                         # two close names
    _add_vendor(local_db, "S3", "Completely Unrelated Store")                  # nothing

    result = _sync(local_db, erp)

    assert result.counts == {LINKED: 1, PENDING_REVIEW: 1, NO_MATCH: 1}
    assert _external_id(local_db, "S1") == "F-001"
    linked = _resolution(local_db, "S1")
    assert (linked.state, linked.method, linked.external_key) == (LINKED, METHOD_AUTO, "F-001")
    pending = _resolution(local_db, "S2")
    assert {c.external_key for c in pending.candidates} >= {"F-002", "F-003"}
    assert all(c.status == CANDIDATE_OPEN for c in pending.candidates)
    assert _resolution(local_db, "S3").state == NO_MATCH
    with local_db() as session:
        run = session.get(IdentitySyncRun, result.sync_run_id)
        assert run.status == "succeeded" and run.counts[LINKED] == 1
        assert {e.action for e in session.scalars(select(IdentityReviewEvent))} == {
            "auto_link", "queued", "auto_no_match"
        }


def test_dry_run_writes_nothing(local_db, erp) -> None:
    _add_vendor(local_db, "S1", "Loja", cnpj="12345678000190")

    result = _sync(local_db, erp, dry_run=True)

    assert result.previews[0].state == LINKED and result.previews[0].top[0] == ("F-001", 100.0)
    assert result.sync_run_id is None
    with local_db() as session:
        assert session.scalars(select(IdentityResolution)).all() == []
    assert _external_id(local_db, "S1") is None


def test_unchanged_automatic_decisions_are_skipped_until_data_changes(local_db, erp) -> None:
    _add_vendor(local_db, "S3", "Completely Unrelated Store")
    _sync(local_db, erp)

    assert _sync(local_db, erp).counts == {"unchanged": 1}

    with local_db() as session:
        session.get(VendorRecord, ("amazon", "S3")).cnpj = "98765432000110"
        session.commit()
    assert _sync(local_db, erp).counts == {LINKED: 1}
    assert _external_id(local_db, "S3") == "F-002"


def test_sync_never_changes_a_human_decision(local_db, erp) -> None:
    _add_vendor(local_db, "S2", "Agro Verde Comercio")
    _sync(local_db, erp)
    with local_db() as session:
        user = create_user(session, "ana", "a-long-password")
        resolution = _resolution(local_db, "S2")
        review.none_of_these(session, resolution.resolution_id, resolution.version, user.user_id)

    assert _sync(local_db, erp, force=True).counts == {"kept_human_decision": 1}
    assert _resolution(local_db, "S2").state == NO_MATCH


def test_rejected_candidates_are_never_offered_again(local_db, erp) -> None:
    _add_vendor(local_db, "S2", "Agro Verde Comercio")
    _sync(local_db, erp)
    resolution = _resolution(local_db, "S2")
    f002 = next(c for c in resolution.candidates if c.external_key == "F-002")
    with local_db() as session:
        user = create_user(session, "ana", "a-long-password")
        review.reject(session, resolution.resolution_id, resolution.version, f002.candidate_id, user.user_id)

    _sync(local_db, erp)

    refreshed = _resolution(local_db, "S2")
    statuses = {c.external_key: c.status for c in refreshed.candidates}
    assert statuses["F-002"] == CANDIDATE_REJECTED
    # F-003 is now the only strong candidate, but a person already worked on
    # this record, so the sync must leave the decision to them.
    assert statuses["F-003"] == CANDIDATE_OPEN
    assert refreshed.state == PENDING_REVIEW
    assert _external_id(local_db, "S2") is None


def test_product_link_conflict_falls_back_to_review(local_db, tmp_path: Path) -> None:
    engine = create_engine(f"sqlite:///{tmp_path / 'items.db'}")
    metadata = MetaData()
    items = Table("items", metadata, Column("item_code", String, primary_key=True),
                  Column("barcode", String), Column("description", String))
    metadata.create_all(engine)
    with engine.begin() as connection:
        connection.execute(insert(items), [{"item_code": "I-1", "barcode": "7891234567895", "description": "Seeds"}])
    config = IdentityConfig.model_validate({
        "entity": "product",
        "target": {"table": "items", "key": "item_code", "fields": {"ean": "barcode", "title": "description"}},
        "narrowing": [{"strategy": "exact", "field": "ean", "normalize": "digits"}],
        "signals": {"ean": {"comparer": "exact", "normalize": "digits", "weight": 1, "decisive": True}},
    })
    with local_db() as session:
        for product_id in ("P1", "P2"):
            session.add(ProductRecord(
                marketplace="amazon", product_id=product_id, title="Seeds",
                metadata_blob={"details": {"EAN": "7891234567895"}},
            ))
        session.commit()

    result = IdentitySync(local_db, config, ExternalSource(config, engine)).run()

    assert result.counts == {LINKED: 1, PENDING_REVIEW: 1}
    with local_db() as session:
        conflict = session.scalar(select(IdentityReviewEvent).where(IdentityReviewEvent.note.is_not(None)))
        assert "already linked" in conflict.note
    engine.dispose()


# ----------------------------------------------------------------- review
def _pending(local_db, erp):
    _add_vendor(local_db, "S2", "Agro Verde Comercio")
    _sync(local_db, erp)
    with local_db() as session:
        user = create_user(session, "ana", "a-long-password")
    return _resolution(local_db, "S2"), user


def test_accept_links_rejects_the_others_and_audits(local_db, erp) -> None:
    resolution, user = _pending(local_db, erp)
    chosen = next(c for c in resolution.candidates if c.external_key == "F-003")
    with local_db() as session:
        review.accept(session, resolution.resolution_id, resolution.version, chosen.candidate_id, user.user_id, note="same CNPJ on invoice")

    after = _resolution(local_db, "S2")
    assert (after.state, after.method, after.external_key, after.decided_by) == (LINKED, METHOD_HUMAN, "F-003", user.user_id)
    assert {c.external_key: c.status for c in after.candidates}["F-003"] == CANDIDATE_ACCEPTED
    assert all(c.status == CANDIDATE_REJECTED for c in after.candidates if c.external_key != "F-003")
    assert _external_id(local_db, "S2") == "F-003"
    with local_db() as session:
        accepted = session.scalar(select(IdentityReviewEvent).where(IdentityReviewEvent.action == "accept"))
        assert (accepted.user_id, accepted.note, accepted.to_state) == (user.user_id, "same CNPJ on invoice", LINKED)


def test_stale_version_is_refused(local_db, erp) -> None:
    resolution, user = _pending(local_db, erp)
    first, second = resolution.candidates[0], resolution.candidates[1]
    with local_db() as session:
        review.reject(session, resolution.resolution_id, resolution.version, first.candidate_id, user.user_id)
    with local_db() as session, pytest.raises(review.ConcurrentReview, match="changed by"):
        review.accept(session, resolution.resolution_id, resolution.version, second.candidate_id, user.user_id)


def test_rejecting_the_last_open_candidate_means_no_match(local_db, erp) -> None:
    resolution, user = _pending(local_db, erp)
    version = resolution.version
    for candidate in resolution.candidates:
        with local_db() as session:
            version = review.reject(session, resolution.resolution_id, version, candidate.candidate_id, user.user_id).version
    assert _resolution(local_db, "S2").state == NO_MATCH


def test_reopen_clears_the_link_and_requeues(local_db, erp) -> None:
    resolution, user = _pending(local_db, erp)
    chosen = resolution.candidates[0]
    with local_db() as session:
        accepted = review.accept(session, resolution.resolution_id, resolution.version, chosen.candidate_id, user.user_id)
    with local_db() as session:
        review.reopen(session, resolution.resolution_id, accepted.version, user.user_id, note="wrong branch")

    after = _resolution(local_db, "S2")
    assert (after.state, after.method, after.external_key) == (PENDING_REVIEW, None, None)
    assert _external_id(local_db, "S2") is None
    assert {c.external_key: c.status for c in after.candidates}[chosen.external_key] == CANDIDATE_OPEN


def test_decided_records_must_be_reopened_before_changing(local_db, erp) -> None:
    resolution, user = _pending(local_db, erp)
    with local_db() as session:
        decided = review.none_of_these(session, resolution.resolution_id, resolution.version, user.user_id)
    with local_db() as session, pytest.raises(review.ReviewError, match="reopen"):
        review.accept(session, resolution.resolution_id, decided.version, resolution.candidates[0].candidate_id, user.user_id)


# ------------------------------------------------------------------ users
def test_users_are_unique_case_insensitively_and_authenticate(local_db) -> None:
    with local_db() as session:
        create_user(session, "Ana", "a-long-password", is_admin=True)
        with pytest.raises(UserError, match="already exists"):
            create_user(session, "ana", "another-long-password")
        with pytest.raises(UserError, match="at least"):
            create_user(session, "bob", "short")
        assert authenticate(session, "ANA", "a-long-password").is_admin is True
        assert authenticate(session, "ana", "wrong-password") is None
        assert authenticate(session, "nobody", "a-long-password") is None


def test_fuzzy_name_does_not_treat_a_subset_as_a_perfect_match() -> None:
    signals = {"name": {"comparer": "fuzzy_name", "normalize": "casefold_unaccent", "weight": 1}}
    config = _config(signals=signals, narrowing=[VENDOR_CONFIG["narrowing"][1]])
    same, _ = score(config, {"name": "Verde Agro Comercio"}, {"name": "Agro Verde Comércio"})
    subset, _ = score(config, {"name": "Agro"}, {"name": "Agro Verde Comercio"})
    assert same == 100
    # Still worth showing to an analyst, but never linked automatically.
    assert config.thresholds.review_floor <= subset < config.thresholds.auto_accept

    generous = _config(signals={"name": {**signals["name"], "comparer": "fuzzy_token_set"}},
                       narrowing=[VENDOR_CONFIG["narrowing"][1]])
    assert score(generous, {"name": "Agro"}, {"name": "Agro Verde Comercio"})[0] == 100


def test_name_only_matches_are_never_linked_automatically() -> None:
    rows = [{"key": "A", "fields": {"cnpj": None, "name": "Agro Verde Comercio"}}]
    local = {"cnpj": None, "name": "Agro Verde Comercio"}
    decision = decide(_config(), local, rows)
    assert decision.state == PENDING_REVIEW and decision.candidates[0].score == 100

    with_cnpj = [{"key": "A", "fields": {"cnpj": "98765432000110", "name": "Agro Verde Comercio"}}]
    assert decide(_config(), {**local, "cnpj": "98.765.432/0001-10"}, with_cnpj).state == LINKED


# ------------------------------------------------------- read-only guarantee
def test_the_resolver_only_ever_reads_from_the_external_database(local_db, erp) -> None:
    """Every statement sent to the ERP during a full sync (reflection,
    narrowing, the pg_trgm availability check) must be a read."""
    statements: list[str] = []
    event.listen(erp, "before_cursor_execute",
                 lambda conn, cursor, statement, *args: statements.append(statement))
    checksum_before = _erp_checksum(erp)
    _add_vendor(local_db, "S1", "Loja Sementes", cnpj="12345678000190")
    _add_vendor(local_db, "S2", "Agro Verde Comercio")
    _add_vendor(local_db, "S3", "100% Natural")

    _sync(local_db, erp)
    _sync(local_db, erp, force=True)

    assert statements, "the sync should have queried the external database"
    writes = [s for s in statements if not s.lstrip().upper().startswith(("SELECT", "PRAGMA", "WITH"))]
    assert writes == []
    assert _erp_checksum(erp) == checksum_before


def _erp_checksum(engine) -> list[tuple]:
    with engine.connect() as connection:
        return connection.exec_driver_sql("SELECT * FROM suppliers ORDER BY supplier_code").all()


def test_cnpj_and_phone_normalizers() -> None:
    from identity.normalize import cnpj, phone

    assert cnpj("11.222.333/0001-81") == "11222333000181"
    assert cnpj("11222333000182") is None      # wrong check digit (typo)
    assert cnpj("11111111111111") is None      # repeated digits are never valid
    assert cnpj("123") is None
    assert phone("+55 31 3333-4444") == phone("(31) 3333-4444") == "3133334444"
    assert phone("1234") is None


def test_signals_can_compare_against_several_external_fields() -> None:
    signals = {"name": {"comparer": "fuzzy_name", "normalize": "casefold_unaccent", "weight": 1,
                        "also_against": ["phone"]}}
    config = _config(signals=signals)
    value, breakdown = score(config, {"name": "Pomar Brasil"},
                             {"name": "Pomar Brasil Frutiferas Ltda", "phone": "Pomar Brasil"})
    assert value == 100 and breakdown["name"]["external"] == "Pomar Brasil"
    with pytest.raises(ValueError, match="not mapped"):
        _config(signals={"name": {**signals["name"], "also_against": ["unknown"]}})



def test_tuning_replays_human_decisions(local_db) -> None:
    from decimal import Decimal

    from identity.tuning import recommend, replay
    from models.identity import IdentityCandidate

    name_only = {"cnpj": {"similarity": None}, "name": {"similarity": 100}, "phone": {"similarity": None}}
    with_cnpj = {"cnpj": {"similarity": 100}, "name": {"similarity": 90}, "phone": {"similarity": None}}

    def decided(local_id, state, answer, candidates):
        resolution = IdentityResolution(entity="vendor", marketplace="amazon", local_id=local_id, state=state,
                                        method=METHOD_HUMAN, external_key=answer, local_fingerprint="x")
        resolution.candidates = [IdentityCandidate(external_key=key, score=Decimal(score), signals=signals)
                                 for key, score, signals in candidates]
        return resolution

    with local_db() as session:
        session.add_all([
            # Analyst confirmed the 100% CNPJ match: safe to automate.
            decided("A", LINKED, "F-1", [("F-1", 100, with_cnpj)]),
            # Analyst confirmed a 92% name-only match.
            decided("B", LINKED, "F-2", [("F-2", 92, name_only)]),
            # A 100% name-only match that was a different company (homonym).
            decided("C", NO_MATCH, None, [("F-3", 100, name_only)]),
            # Analyst picked the runner-up: the top candidate was wrong.
            decided("D", LINKED, "F-5", [("F-4", 96, with_cnpj), ("F-5", 60, name_only)]),
            # Not decided by a person: ignored.
            IdentityResolution(entity="vendor", marketplace="amazon", local_id="E", state=PENDING_REVIEW,
                               local_fingerprint="x"),
        ])
        session.commit()
        results = {(r.auto_accept, r.min_auto_evidence): r
                   for r in replay(session, _config(), (90, 95), (0.0, 0.5))}

    def counts(key):
        r = results[key]
        return r.decisions, r.would_link_correctly, r.would_link_wrongly, r.still_reviewed

    assert counts((90, 0.0)) == (4, 2, 2, 0)   # A, B right; C homonym and D wrong
    assert counts((95, 0.0)) == (4, 1, 2, 1)   # B (92%) now reviewed
    assert counts((95, 0.5)) == (4, 1, 1, 2)   # evidence rule stops C; D (CNPJ 96%) still wrong
    assert recommend(list(results.values())) is None  # no setting is free of wrong links here
    assert recommend([results[(95, 0.5)].__class__(99, 0.5, 4, 1, 0)]).auto_accept == 99


# ------------------------------------------- composite keys and row filters
FTCLCR00 = [  # codigo, tipo_cliente, CNPJ, razao_social  (C = customer, F = supplier)
    ("245800  ", "C", "11.222.333/0001-81", "Sementes Horizonte Comércio Ltda"),
    ("245800  ", "F", "11.222.333/0001-81", "Sementes Horizonte Comércio Ltda"),
    ("300100  ", "F", "22333444000181", "Agro Verde Comércio de Insumos Ltda"),
]


def _ftclcr00(tmp_path: Path):
    engine = create_engine(f"sqlite:///{tmp_path / 'ftclcr00.db'}")
    metadata = MetaData()
    table = Table("ftclcr00", metadata, Column("codigo", String), Column("tipo_cliente", String),
                  Column("codigo_contribuinte_alfa", String), Column("razao_social", String))
    metadata.create_all(engine)
    with engine.begin() as connection:
        connection.execute(insert(table), [dict(zip(("codigo", "tipo_cliente", "codigo_contribuinte_alfa",
                                                     "razao_social"), row)) for row in FTCLCR00])
    return engine


def _customer_config(**target_overrides: Any) -> IdentityConfig:
    target = {"table": "ftclcr00", "key": ["codigo", "tipo_cliente"],
              "fields": {"cnpj": "codigo_contribuinte_alfa", "name": "razao_social"},
              "where": {"tipo_cliente": "C"}, **target_overrides}
    return IdentityConfig.model_validate({
        "entity": "vendor", "target": target,
        "narrowing": [{"strategy": "exact", "field": "cnpj", "normalize": "digits",
                       "variants": ["raw", "normalized", "formatted_cnpj"]},
                      {"strategy": "tokens", "field": "name", "normalize": "casefold_unaccent"}],
        "signals": {"cnpj": {"comparer": "exact", "normalize": "cnpj", "weight": 0.6, "decisive": True},
                    "name": {"comparer": "fuzzy_name", "normalize": "casefold_unaccent", "weight": 0.4}},
    })


def test_composite_key_and_row_filter_read_only_customers(tmp_path) -> None:
    engine = _ftclcr00(tmp_path)
    source = ExternalSource(_customer_config(), engine)
    # The CNPJ exists as customer (C) and supplier (F): only the customer is offered,
    # with the trimmed composite code.
    assert [row["key"] for row in source.candidates({"cnpj": "11222333000181", "name": None})] == ["245800C"]
    # A company registered only as a supplier is never a candidate.
    assert source.candidates({"cnpj": "22333444000181", "name": "Agro Verde Comercio de Insumos"}) == []
    both = ExternalSource(_customer_config(where={"tipo_cliente": ["C", "F"]}, key_separator="-"), engine)
    assert sorted(r["key"] for r in both.candidates({"cnpj": "11222333000181", "name": None})) == [
        "245800-C", "245800-F"]
    engine.dispose()


def test_sync_links_vendors_to_composite_customer_codes(local_db, tmp_path) -> None:
    engine = _ftclcr00(tmp_path)
    _add_vendor(local_db, "S1", "Horizonte Sementes Oficial", cnpj="11222333000181")
    config = _customer_config()
    IdentitySync(local_db, config, ExternalSource(config, engine)).run()
    assert _external_id(local_db, "S1") == "245800C"
    engine.dispose()


def test_where_and_key_columns_must_exist(tmp_path) -> None:
    engine = _ftclcr00(tmp_path)
    with pytest.raises(ValueError, match="nope"):
        ExternalSource(_customer_config(where={"nope": "C"}), engine)
    with pytest.raises(ValueError, match="at least one column"):
        _customer_config(key=[])
    engine.dispose()
