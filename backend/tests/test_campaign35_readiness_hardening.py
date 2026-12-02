"""Campaign 35 — readiness must fail closed on missing schema and on a stale migration revision.

The 2026-12-01 production incident: every university page read ``admission_constraints`` and returned
500, while ``/api/health/ready`` kept answering ``ready: true`` because neither the required-schema
list nor the migration state knew about the table. These tests pin both halves of the guard: every
Campaign 34 table is required, and a database whose recorded Alembic revision is not the release head
is not ready. Liveness stays independent of all of it.
"""
from __future__ import annotations

import json

import pytest
from app.core import connectivity, diagnostics
from app.core.database import Base
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session, sessionmaker

CAMPAIGN34_TABLES = (
    "admission_cycles",
    "source_snapshots",
    "monitor_jobs",
    "university_aliases",
    "admission_constraints",
)


@pytest.fixture()
def isolated(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path/'ready.db'}")
    Base.metadata.create_all(engine)
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)"))
        conn.execute(text("INSERT INTO alembic_version (version_num) VALUES (:v)"),
                     {"v": diagnostics.expected_heads()["heads"][0]})
    maker = sessionmaker(bind=engine)
    monkeypatch.setattr("app.core.database.SessionLocal", maker)
    diagnostics.reset_required_schema_cache()
    diagnostics.reset_migration_cache()
    try:
        yield engine, maker
    finally:
        engine.dispose()
        diagnostics.reset_required_schema_cache()
        diagnostics.reset_migration_cache()


def _report(monkeypatch):
    """Compose readiness with only the schema and migration checks live."""
    monkeypatch.setattr(connectivity, "check_database",
                        lambda: {"ok": True, "required": True, "latency_ms": 0.0, "error": None})
    monkeypatch.setattr(connectivity, "check_redis_url",
                        lambda *_a, **_k: {"ok": True, "required": True, "latency_ms": 0.0,
                                           "error": None})
    diagnostics.reset_required_schema_cache()
    diagnostics.reset_migration_cache()
    return connectivity.readiness_report()


def test_a_fully_compatible_schema_and_revision_is_ready(isolated, monkeypatch):
    report = _report(monkeypatch)
    assert report["ready"] is True, report
    assert report["checks"]["schema"]["ok"] is True
    assert report["checks"]["migration"]["ok"] is True


@pytest.mark.parametrize("table", CAMPAIGN34_TABLES)
def test_each_campaign34_table_is_required(isolated, monkeypatch, table):
    engine, _ = isolated
    with engine.begin() as conn:
        conn.execute(text(f"DROP TABLE {table}"))
    report = _report(monkeypatch)
    assert report["ready"] is False
    assert report["checks"]["schema"]["ok"] is False
    drift = diagnostics.required_schema_drift(Session(bind=engine), use_cache=False)
    assert table in drift["missing_tables"]


def test_a_revision_behind_the_release_head_is_not_ready(isolated, monkeypatch):
    engine, _ = isolated
    with engine.begin() as conn:
        conn.execute(text("UPDATE alembic_version SET version_num = 'b4c5d6e7f8a9'"))
    report = _report(monkeypatch)
    assert report["ready"] is False
    assert report["checks"]["migration"]["ok"] is False
    assert report["checks"]["migration"]["error"] == "MigrationState"


def test_an_unexpected_revision_is_not_ready(isolated, monkeypatch):
    engine, _ = isolated
    with engine.begin() as conn:
        conn.execute(text("UPDATE alembic_version SET version_num = 'notarevision'"))
    report = _report(monkeypatch)
    assert report["ready"] is False
    assert report["checks"]["migration"]["ok"] is False


def test_a_missing_alembic_version_table_is_not_ready(isolated, monkeypatch):
    engine, _ = isolated
    with engine.begin() as conn:
        conn.execute(text("DROP TABLE alembic_version"))
    report = _report(monkeypatch)
    assert report["ready"] is False
    assert report["checks"]["migration"]["ok"] is False


def test_an_uninspectable_database_is_not_ready_and_leaks_nothing(isolated, monkeypatch):
    class Boom:
        def __init__(self, *_a, **_k):
            raise PermissionError("permission denied for table universities")

    monkeypatch.setattr("app.core.database.SessionLocal", Boom)
    report = _report(monkeypatch)
    assert report["ready"] is False
    blob = json.dumps(report)
    for leaked in ("permission denied", "universities", "postgres", "://", "Traceback"):
        assert leaked not in blob
    assert report["checks"]["schema"]["error"] == "PermissionError"


def test_the_database_being_unavailable_is_not_ready(isolated, monkeypatch):
    monkeypatch.setattr(connectivity, "check_database",
                        lambda: {"ok": False, "required": True, "latency_ms": 0.0,
                                 "error": "OperationalError"})
    monkeypatch.setattr(connectivity, "check_redis_url",
                        lambda *_a, **_k: {"ok": True, "required": True, "latency_ms": 0.0,
                                           "error": None})
    diagnostics.reset_required_schema_cache()
    diagnostics.reset_migration_cache()
    report = connectivity.readiness_report()
    assert report["ready"] is False


def test_repeated_checks_are_stable_and_side_effect_free(isolated, monkeypatch):
    first = _report(monkeypatch)
    second = _report(monkeypatch)
    assert first["ready"] is second["ready"] is True
    assert first["checks"]["migration"]["ok"] == second["checks"]["migration"]["ok"]


def test_liveness_is_independent_of_database_readiness(isolated, monkeypatch):
    import app.main as main
    from fastapi.testclient import TestClient

    class Boom:
        def __init__(self, *_a, **_k):
            raise OSError("database is gone")

    monkeypatch.setattr("app.core.database.SessionLocal", Boom)
    diagnostics.reset_required_schema_cache()
    diagnostics.reset_migration_cache()
    client = TestClient(main.app)
    assert client.get("/api/health/live").status_code == 200
    ready = client.get("/api/health/ready")
    assert ready.status_code == 503
    assert "database is gone" not in ready.text


def test_the_public_ready_response_exposes_no_topology(isolated, monkeypatch):
    import app.main as main
    from fastapi.testclient import TestClient

    diagnostics.reset_required_schema_cache()
    diagnostics.reset_migration_cache()
    client = TestClient(main.app)
    body = client.get("/api/health/ready").text
    for leaked in ("sqlite", "://", "password", "SELECT", "Traceback", "C:"):
        assert leaked not in body


# ---------------------------------------------------------------------------------------------
# Adversarial coverage added during the independent audit (WT2): partial outages, permission
# failures, an unexpected revision *set*, and a schema that exists but not where the app looks.
# ---------------------------------------------------------------------------------------------


def test_a_pool_exhaustion_timeout_is_not_ready_and_does_not_crash(isolated, monkeypatch):
    """``QueuePool`` raises ``TimeoutError`` when every connection is checked out.

    Readiness must answer "not ready" rather than propagate: a probe storm against a saturated
    pool is exactly when the platform needs an answer, not a 500.
    """
    class Saturated:
        def __init__(self, *_a, **_k):
            raise TimeoutError("QueuePool limit of size 5 overflow 10 reached")

    monkeypatch.setattr("app.core.database.SessionLocal", Saturated)
    report = _report(monkeypatch)
    assert report["ready"] is False
    assert report["checks"]["schema"]["error"] == "TimeoutError"
    assert report["checks"]["migration"]["error"] == "TimeoutError"
    assert "QueuePool" not in json.dumps(report)


def test_a_connection_dropped_between_checks_is_not_ready(isolated, monkeypatch):
    """The database answered ``SELECT 1`` but dropped the connection before the metadata read."""
    from sqlalchemy.exc import OperationalError

    class Dropped:
        def __init__(self, *_a, **_k):
            raise OperationalError("SELECT version_num", {}, Exception("server closed the connection"))

    monkeypatch.setattr("app.core.database.SessionLocal", Dropped)
    report = _report(monkeypatch)
    assert report["ready"] is False
    assert report["checks"]["migration"]["error"] == "OperationalError"
    assert "server closed" not in json.dumps(report)


def test_a_required_table_present_only_in_another_schema_is_not_ready(monkeypatch):
    """``search_path`` is part of the contract: a table in ``other`` is not the app's table."""
    class Inspector:
        def get_table_names(self):
            return ["countries", "universities"]

        def get_columns(self, _table):
            return [{"name": "id"}]

    class Session:
        def get_bind(self):
            return "bind"

    monkeypatch.setattr(diagnostics, "inspect", lambda _bind: Inspector())
    drift = diagnostics.required_schema_drift(Session(), use_cache=False)
    assert drift["ok"] is False
    assert "admission_constraints" in drift["missing_tables"]
    assert "monitor_jobs" in drift["missing_tables"]


def test_several_recorded_revisions_are_not_a_current_revision(isolated, monkeypatch):
    """A two-head database records two rows. ``LIMIT 1`` would have called that "current"."""
    engine, _ = isolated
    with engine.begin() as conn:
        conn.execute(text("INSERT INTO alembic_version (version_num) VALUES ('0000deadbeef')"))
    report = _report(monkeypatch)
    assert report["ready"] is False
    assert report["checks"]["migration"]["ok"] is False


def test_migration_metadata_permission_failure_is_reported_as_unavailable(isolated, monkeypatch):
    class Denied:
        def __init__(self, *_a, **_k):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

        def execute(self, *_a, **_k):
            raise PermissionError("permission denied for table alembic_version")

        def rollback(self):
            return None

        def close(self):
            return None

    monkeypatch.setattr("app.core.database.SessionLocal", Denied)
    diagnostics.reset_migration_cache()
    check = connectivity.check_migration()
    assert check["ok"] is False
    assert check["error"] == "PermissionError"
    assert "permission denied" not in json.dumps(check)


def test_the_guard_requires_every_campaign34_table_and_its_key_columns(isolated):
    """Pins the five tables *and* the columns the release queries, not just their presence."""
    from app.core.diagnostics import REQUIRED_SCHEMA

    assert set(CAMPAIGN34_TABLES) <= set(REQUIRED_SCHEMA)
    for table, columns in REQUIRED_SCHEMA.items():
        assert columns, f"{table} is required but declares no columns"
        assert "id" in columns, f"{table} does not require its primary key"


def test_readiness_does_not_reinspect_the_database_on_every_probe(isolated, monkeypatch):
    """A readiness probe is hit constantly; each must not cost a metadata round trip."""
    calls = {"n": 0}
    real = diagnostics.inspect

    def counting(bind):
        calls["n"] += 1
        return real(bind)

    monkeypatch.setattr(diagnostics, "inspect", counting)
    _report(monkeypatch)
    first = calls["n"]
    assert first >= 1
    for _ in range(5):
        connectivity.readiness_report()
    assert calls["n"] == first, "the schema answer is cached; repeated probes must not re-inspect"


def test_liveness_still_answers_while_readiness_is_failing(isolated, monkeypatch):
    """The two signals are independent in the failing direction too, not only the passing one."""
    import app.main as main
    from fastapi.testclient import TestClient

    engine, _ = isolated
    with engine.begin() as conn:
        conn.execute(text("DROP TABLE admission_constraints"))
    diagnostics.reset_required_schema_cache()
    diagnostics.reset_migration_cache()
    client = TestClient(main.app)
    assert client.get("/api/health/live").status_code == 200
    assert client.get("/api/health/ready").status_code == 503


def test_probe_statement_timeout_is_bounded_and_never_raises(isolated):
    """A stalled database must make readiness answer late, not never.

    ``bound_probe`` is PostgreSQL-only and best-effort: on SQLite it must be a silent no-op (the
    setting does not exist), and on any failure it must not turn a probe into a 500.
    """
    engine, _ = isolated
    diagnostics.bound_probe(Session(bind=engine))          # sqlite: no-op, no exception
    assert 0 < diagnostics.PROBE_STATEMENT_TIMEOUT_MS <= 30_000

    class Broken:
        def get_bind(self):
            raise RuntimeError("no bind")

    diagnostics.bound_probe(Broken())                       # must swallow, not raise
