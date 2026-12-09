"""Readiness must answer "is this release's schema present", not only "does the database answer".

The failure these tests pin: on 2026-11-29 a production database that had never had the destination
migration applied answered ``SELECT 1`` and every liveness probe, reported ``ready: true``, and
served ``503`` from ``/api/v1/sitemap-data`` because ``countries.iso_code`` did not exist. A green
readiness check that cannot see the schema is a green light for a broken release.
"""
from __future__ import annotations

import logging

import pytest
from app.core import connectivity, diagnostics
from app.core.database import Base
from sqlalchemy import create_engine, text
from sqlalchemy.exc import OperationalError, ProgrammingError
from sqlalchemy.orm import Session, sessionmaker


@pytest.fixture()
def isolated_db(tmp_path):
    """A private database with the full model schema, safe to break."""
    engine = create_engine(f"sqlite:///{tmp_path/'schema.db'}")
    Base.metadata.create_all(engine)
    from app.core.diagnostics import expected_heads
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)"))
        for _head in expected_heads()["heads"]:
            conn.execute(text("INSERT INTO alembic_version (version_num) VALUES (:v)"),
                         {"v": _head})
    maker = sessionmaker(bind=engine)
    diagnostics.reset_required_schema_cache()
    session = maker()
    try:
        yield session, engine
    finally:
        session.close()
        engine.dispose()
        diagnostics.reset_required_schema_cache()


# --------------------------------------------------------------- the drift detector itself

def test_a_complete_schema_passes(isolated_db):
    session, _ = isolated_db
    result = diagnostics.required_schema_drift(session, use_cache=False)
    assert result["ok"] is True, result
    assert result["missing_tables"] == [] and result["missing_columns"] == []
    assert result["error"] is None


def test_a_missing_required_table_fails_and_is_named(isolated_db):
    session, engine = isolated_db
    with engine.begin() as conn:
        conn.execute(text("DROP TABLE catalogue_changes"))
    result = diagnostics.required_schema_drift(session, use_cache=False)
    assert result["ok"] is False
    assert "catalogue_changes" in result["missing_tables"]


def test_a_missing_required_column_fails_and_is_named(isolated_db):
    """The exact production defect: the table is there, one column the query selects is not."""
    session, engine = isolated_db
    with engine.begin() as conn:
        # SQLite refuses to drop a column an index still references; the index goes first.
        conn.execute(text("DROP INDEX ix_countries_iso_code"))
        conn.execute(text("ALTER TABLE countries DROP COLUMN iso_code"))
    result = diagnostics.required_schema_drift(session, use_cache=False)
    assert result["ok"] is False
    assert "countries.iso_code" in result["missing_columns"]
    assert result["missing_tables"] == [], "the table still exists; only the column is missing"


def test_an_inspection_failure_is_reported_not_raised(isolated_db, monkeypatch):
    session, _ = isolated_db

    def boom(*_a, **_k):
        raise OperationalError("PRAGMA", {}, Exception("connection is bad"))

    monkeypatch.setattr(diagnostics, "inspect", boom)
    result = diagnostics.required_schema_drift(session, use_cache=False)
    assert result["ok"] is False
    assert result["error"] == "OperationalError"
    assert result["missing_tables"] == [] and result["missing_columns"] == []


def test_the_answer_is_cached_and_can_be_reset(isolated_db):
    session, engine = isolated_db
    assert diagnostics.required_schema_drift(session)["ok"] is True
    with engine.begin() as conn:
        conn.execute(text("DROP TABLE catalogue_changes"))
    # Cached on purpose: the probe runs constantly and the schema changes only on a migration.
    assert diagnostics.required_schema_drift(session)["ok"] is True
    diagnostics.reset_required_schema_cache()
    assert diagnostics.required_schema_drift(session)["ok"] is False


def test_no_value_or_connection_detail_is_reported(isolated_db):
    session, engine = isolated_db
    with engine.begin() as conn:
        conn.execute(text("DROP INDEX ix_countries_iso_code"))
        conn.execute(text("ALTER TABLE countries DROP COLUMN iso_code"))
    result = diagnostics.required_schema_drift(session, use_cache=False)
    blob = repr(result)
    assert "sqlite:///" not in blob and "password" not in blob.lower()
    # Names only: the diagnosis says *what* is missing, never a row value.
    assert set(result) >= {"ok", "missing_tables", "missing_columns", "error"}


# ----------------------------------------------------------------- readiness integration

def test_readiness_reports_not_ready_when_required_schema_is_missing(client, monkeypatch):
    monkeypatch.setattr(
        connectivity, "check_schema",
        lambda: {"ok": False, "required": True, "latency_ms": 0.4, "error": "SchemaDrift"},
    )
    res = client.get("/api/health/ready")
    assert res.status_code == 503, res.text
    body = res.json()
    assert body["ready"] is False and body["status"] == "not_ready"
    assert body["checks"]["schema"]["ok"] is False
    assert body["checks"]["schema"]["error"] == "SchemaDrift"


def test_liveness_is_independent_of_schema_drift(client, monkeypatch):
    monkeypatch.setattr(
        connectivity, "check_schema",
        lambda: {"ok": False, "required": True, "latency_ms": 0.4, "error": "SchemaDrift"},
    )
    live = client.get("/api/health/live")
    assert live.status_code == 200, live.text
    assert live.json()["status"] == "ok"


def test_the_other_readiness_checks_are_unchanged(client):
    body = client.get("/api/health/ready").json()
    assert {"database", "cache", "celery_broker", "schema"} <= set(body["checks"])
    for name in ("database", "cache", "celery_broker"):
        assert set(body["checks"][name]) <= {"ok", "required", "latency_ms", "error"}


def test_the_public_payload_still_leaks_no_infrastructure(client, monkeypatch):
    """The schema check must not become a new way to enumerate the deployment."""
    monkeypatch.setattr(
        connectivity, "check_schema",
        lambda: {"ok": False, "required": True, "latency_ms": 0.4, "error": "SchemaDrift"},
    )
    res = client.get("/api/health/ready")
    body = res.text
    for leaked in ("iso_code", "countries", "sqlite", "postgres", "host", "port", "password"):
        assert leaked not in body, f"the readiness payload exposes {leaked!r}"
    for check in res.json()["checks"].values():
        assert set(check) <= {"ok", "required", "latency_ms", "error"}


# --------------------------------------------------- sitemap error classification (permanent vs retry)

def test_a_schema_error_is_not_reported_as_a_retryable_outage(client, monkeypatch):
    """PostgreSQL 42703 is permanent: Retry-After told the build gate to wait for a fault that
    could never clear, which is how an un-migrated database looked like a slow one."""

    def boom(self, statement, *a, **k):
        raise ProgrammingError("SELECT", {}, Exception(
            'column countries.iso_code does not exist\nSQLSTATE: 42703'))

    monkeypatch.setattr(Session, "execute", boom, raising=False)
    res = client.get("/api/v1/sitemap-data")
    assert res.status_code == 500, res.text
    assert "Retry-After" not in res.headers
    assert "temporarily unavailable" not in res.json()["detail"].lower()


def test_a_genuine_dependency_outage_stays_retryable(client, monkeypatch):
    def boom(self, statement, *a, **k):
        raise OperationalError("SELECT 1", {}, Exception("connection is bad"))

    monkeypatch.setattr(Session, "execute", boom, raising=False)
    res = client.get("/api/v1/sitemap-data")
    assert res.status_code == 503
    assert res.headers.get("Retry-After") == "30"


def test_neither_failure_returns_fake_empty_data(client, monkeypatch):
    for exc in (ProgrammingError("SELECT", {}, Exception("42703")),
                OperationalError("SELECT 1", {}, Exception("down"))):
        def boom(self, statement, *a, _exc=exc, **k):
            raise _exc

        monkeypatch.setattr(Session, "execute", boom, raising=False)
        res = client.get("/api/v1/sitemap-data")
        assert res.status_code >= 500
        assert "countries" not in res.text


def test_the_schema_error_still_logs_sanitized_detail(client, monkeypatch, caplog):
    def boom(self, statement, *a, **k):
        raise ProgrammingError("SELECT", {}, Exception(
            'column does not exist password=leaky-secret url=postgresql://u:leaky-secret@h/db'))

    monkeypatch.setattr(Session, "execute", boom, raising=False)
    logger = logging.getLogger("app.api.v1.routers.public")
    with caplog.at_level(logging.ERROR, logger=logger.name):
        res = client.get("/api/v1/sitemap-data")
    assert res.status_code == 500
    logs = "\n".join(r.getMessage() for r in caplog.records)
    assert "sitemap_data database failure" in logs
    assert "leaky-secret" not in logs and "postgresql://" not in logs


# --------------------------------------------------- batch column query (Campaign 81 optimisation)
#
# On PostgreSQL the required-column lookup is one `information_schema.columns` query instead of
# one `get_columns()` round trip per table (~28 trips over the remote pooler). These pin that the
# batch path preserves the exact outcomes of the inspector loop it replaces. They run against the
# shared `db` fixture, so under the PostgreSQL suite they exercise the batch branch directly and
# under SQLite they check the portable fallback still agrees.

def _reference_drift(session, schema):
    """The historical per-table inspector algorithm, recomputed for comparison."""
    from sqlalchemy import inspect as _inspect

    inspector = _inspect(session.get_bind())
    present = set(inspector.get_table_names())
    missing_tables, missing_columns = [], []
    for table, columns in schema.items():
        if table not in present:
            missing_tables.append(table)
            continue
        have = {c["name"] for c in inspector.get_columns(table)}
        for column in columns:
            if column not in have:
                missing_columns.append(f"{table}.{column}")
    return {"missing_tables": missing_tables, "missing_columns": missing_columns}


def test_batch_query_finds_present_columns(db, monkeypatch):
    monkeypatch.setattr(diagnostics, "REQUIRED_SCHEMA", {"countries": ["id", "iso_code"], "universities": ["id"]})
    result = diagnostics.required_schema_drift(db, use_cache=False)
    assert result["ok"] is True, result
    assert result["missing_tables"] == [] and result["missing_columns"] == []


def test_batch_query_detects_a_missing_column(db, monkeypatch):
    monkeypatch.setattr(diagnostics, "REQUIRED_SCHEMA", {"countries": ["id", "definitely_not_a_column"]})
    result = diagnostics.required_schema_drift(db, use_cache=False)
    assert result["ok"] is False
    assert "countries.definitely_not_a_column" in result["missing_columns"]
    assert result["missing_tables"] == [], "the table exists; only the column is missing"


def test_batch_query_detects_a_missing_table(db, monkeypatch):
    monkeypatch.setattr(diagnostics, "REQUIRED_SCHEMA", {"zzz_absent_table_xyz": ["id"]})
    result = diagnostics.required_schema_drift(db, use_cache=False)
    assert result["ok"] is False
    assert "zzz_absent_table_xyz" in result["missing_tables"]
    assert result["missing_columns"] == []


def test_batch_query_agrees_with_the_inspector_loop(db, monkeypatch):
    """Parity: the single-query path must return exactly what the per-table loop would."""
    schema = {
        "countries": ["id", "iso_code", "name", "definitely_not_a_column"],
        "universities": ["id", "country_id"],
        "zzz_absent_table_xyz": ["id"],
    }
    monkeypatch.setattr(diagnostics, "REQUIRED_SCHEMA", schema)
    got = diagnostics.required_schema_drift(db, use_cache=False)
    expected = _reference_drift(db, schema)
    assert sorted(got["missing_tables"]) == sorted(expected["missing_tables"])
    assert sorted(got["missing_columns"]) == sorted(expected["missing_columns"])


def test_the_batch_query_fails_closed_if_introspection_errors(db, monkeypatch):
    """If the single PostgreSQL columns query fails, readiness must report not-ok (fail closed),
    never a false 'ok' — the same discipline the per-table loop had."""
    from sqlalchemy.exc import SQLAlchemyError

    real_execute = type(db).execute

    def flaky(self, statement, *a, **k):
        # Let the table-name probe and non-introspection statements through; blow up only on the
        # information_schema.columns batch query the optimisation introduced.
        if "information_schema.columns" in str(statement):
            raise SQLAlchemyError("permission denied for information_schema")
        return real_execute(self, statement, *a, **k)

    if db.get_bind().dialect.name != "postgresql":
        pytest.skip("the batch-query path only runs on PostgreSQL")
    monkeypatch.setattr(diagnostics, "REQUIRED_SCHEMA", {"countries": ["id", "iso_code"]})
    monkeypatch.setattr(type(db), "execute", flaky, raising=False)
    result = diagnostics.required_schema_drift(db, use_cache=False)
    assert result["ok"] is False
    assert result["error"] == "SQLAlchemyError"
