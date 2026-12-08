"""Campaign 76 — the isolation controls that fix the Campaign 75 incident (brief tests 36-39).

The incident: a validation run inside this repository applied a migration to production, because
`SCHOLARA_DATABASE_URL` was not a field name, `backend/.env` was loaded implicitly, and nothing
compared the target with production.

These tests are deliberately adversarial about that exact sequence of events. They are also
deliberately *offline*: they never open a connection to any remote host, because proving a guard works
must not require pointing it at production.
"""
from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest
from app.core import db_isolation

BACKEND = Path(__file__).resolve().parent.parent

#: A URL shaped like the production pooler. No credentials, no real host - the guard must refuse it
#: before any connection is attempted.
PRODUCTION_SHAPED = "postgresql+psycopg://user:pw@aws-1-ap-south-1.pooler.supabase.com:5432/postgres"


def _alembic_head() -> str:
    """The single current Alembic head, read from the versions directory.

    Computed rather than hard-coded so a later campaign that moves the head does not silently turn
    an isolation test into a revision-pinning test: what this module checks is that the isolated
    target reaches the one real head and that Campaign 76's tables are present.
    """
    import re

    versions = BACKEND / "alembic" / "versions"
    graph: dict[str, list[str]] = {}
    for path in versions.glob("*.py"):
        text = path.read_text()
        rev = re.search(r'^revision\s*=\s*["\'](\w+)["\']', text, re.M)
        down = re.search(r'^down_revision\s*=\s*(.+)$', text, re.M)
        if not rev:
            continue
        graph[rev.group(1)] = re.findall(r'["\'](\w+)["\']', down.group(1)) if down else []
    parents = {p for parents in graph.values() for p in parents}
    heads = [r for r in graph if r not in parents]
    assert len(heads) == 1, f"expected exactly one alembic head, found {heads}"
    return heads[0]


HEAD_REVISION = _alembic_head()


@pytest.fixture()
def isolated_env(monkeypatch):
    """A clean isolation environment; every test that uses it opts in explicitly."""
    for name in (db_isolation.MODE_ENV, db_isolation.URL_ENV, db_isolation.ALLOW_HOST_ENV):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv(db_isolation.MODE_ENV, "1")
    return monkeypatch


def test_36_an_isolated_run_uses_only_the_explicitly_supplied_database(tmp_path, isolated_env):
    """Brief 36: `backend/.env` cannot silently override the isolated URL.

    `DATABASE_URL` is set to a production-shaped value - exactly what `.env` holds - and the
    isolated run still resolves to the supplied loopback database.
    """
    db_path = tmp_path / "c76-isolated.db"
    isolated_url = f"sqlite:///{db_path}"
    isolated_env.setenv("DATABASE_URL", PRODUCTION_SHAPED)
    isolated_env.setenv("ENVIRONMENT", "production")
    isolated_env.setenv(db_isolation.URL_ENV, isolated_url)

    target = db_isolation.bootstrap_isolated_environment()
    assert target is not None
    assert target.kind == "sqlite"
    # The process environment now points at the isolated target, so settings (and the engine built
    # at import time) cannot resolve to production either.
    assert os.environ["DATABASE_URL"] == isolated_url
    assert os.environ["ENVIRONMENT"] == "development"


def test_37_the_production_fingerprint_is_rejected(isolated_env):
    """Brief 37: a production host is refused even when it is explicitly allowlisted."""
    isolated_env.setenv(db_isolation.ALLOW_HOST_ENV, "aws-1-ap-south-1.pooler.supabase.com")
    with pytest.raises(db_isolation.IsolationError) as excinfo:
        db_isolation.require_isolated(PRODUCTION_SHAPED)
    message = str(excinfo.value)
    assert "production" in message.lower()
    # A refusal must never echo the URL or its credentials.
    assert "pw@" not in message and "pooler.supabase.com" not in message

    # The host recorded in backend/.env is refused too, whatever it is.
    recorded = db_isolation.env_file_database_host()
    if recorded:
        with pytest.raises(db_isolation.IsolationError):
            db_isolation.require_isolated(f"postgresql+psycopg://u:p@{recorded}:5432/postgres")


def test_38_missing_isolated_configuration_fails_closed(isolated_env):
    """Brief 38: no URL means no connection - never a fallback to DATABASE_URL."""
    isolated_env.setenv("DATABASE_URL", PRODUCTION_SHAPED)        # the tempting fallback
    isolated_env.delenv(db_isolation.URL_ENV, raising=False)
    with pytest.raises(db_isolation.IsolationError) as excinfo:
        db_isolation.isolated_url()
    assert "no isolated database configured" in str(excinfo.value)

    # An empty value is the same failure, not "use the default".
    isolated_env.setenv(db_isolation.URL_ENV, "   ")
    with pytest.raises(db_isolation.IsolationError):
        db_isolation.require_isolated(" ")


def test_39_a_remote_host_needs_an_explicit_allowlist(isolated_env):
    isolated_env.setenv(db_isolation.URL_ENV, "postgresql+psycopg://u:p@db.example.test:5432/probe")
    with pytest.raises(db_isolation.IsolationError) as excinfo:
        db_isolation.require_isolated("postgresql+psycopg://u:p@db.example.test:5432/probe")
    assert "allowlist" in str(excinfo.value).lower()
    # Explicitly named -> permitted (still never a production suffix).
    isolated_env.setenv(db_isolation.ALLOW_HOST_ENV, "db.example.test")
    assert db_isolation.require_isolated(
        "postgresql+psycopg://u:p@db.example.test:5432/probe").kind == "remote"


def test_40_the_subprocess_environment_carries_no_inherited_database_config(isolated_env, tmp_path):
    """Brief 36/39: a stray DATABASE_URL/PGHOST cannot reach the migration subprocess."""
    isolated_env.setenv(db_isolation.URL_ENV, f"sqlite:///{tmp_path / 'iso.db'}")
    isolated_env.setenv("DATABASE_URL", PRODUCTION_SHAPED)
    isolated_env.setenv("PGHOST", "aws-1-ap-south-1.pooler.supabase.com")
    isolated_env.setenv("PGSSLMODE", "require")
    isolated_env.setenv("SCHOLARA_TEST_DATABASE_URL", PRODUCTION_SHAPED)
    isolated_env.setenv("SQLALCHEMY_DATABASE_URI", PRODUCTION_SHAPED)
    child = db_isolation.subprocess_environment(os.environ[db_isolation.URL_ENV])
    for name in ("DATABASE_URL", "PGHOST", "PGSSLMODE", "PGPASSWORD",
                 "SCHOLARA_TEST_DATABASE_URL", "SQLALCHEMY_DATABASE_URI"):
        assert name not in child
    # No variable that looks like database configuration survives, whatever it is named - except the
    # one isolated URL the wrapper injected on purpose.
    injected = {db_isolation.MODE_ENV, db_isolation.URL_ENV}
    assert [name for name in child
            if db_isolation.is_db_config_name(name) and name not in injected] == []
    assert PRODUCTION_SHAPED not in str(child)
    assert child[db_isolation.URL_ENV] == f"sqlite:///{tmp_path / 'iso.db'}"
    assert child["ENVIRONMENT"] == "development"


def test_41_isolation_off_changes_nothing_for_a_deployment(monkeypatch):
    """The guard is opt-in: a production `alembic upgrade head` behaves exactly as before."""
    monkeypatch.delenv(db_isolation.MODE_ENV, raising=False)
    monkeypatch.delenv(db_isolation.URL_ENV, raising=False)
    assert db_isolation.isolation_requested() is False
    assert db_isolation.bootstrap_isolated_environment() is None


def test_42_alembic_itself_refuses_a_production_target(tmp_path):
    """The control is in alembic/env.py, not only in the wrapper script."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("PG")}
    env["SCHOLARA_ISOLATED_DB"] = "1"
    env["SCHOLARA_ISOLATED_DB_URL"] = PRODUCTION_SHAPED
    env["PYTHONPATH"] = str(BACKEND)
    completed = subprocess.run([sys.executable, "-m", "alembic", "current"],
                               cwd=str(BACKEND), env=env, capture_output=True, text=True,
                               timeout=300)
    assert completed.returncode != 0, "alembic must refuse a production target"
    combined = (completed.stdout + completed.stderr).lower()
    assert "production" in combined
    assert "pw@" not in combined
    assert "pooler.supabase.com" not in combined


def test_43_alembic_upgrade_and_downgrade_run_on_the_isolated_target(tmp_path):
    """Brief 36/6: the scripted procedure works end to end on a disposable database."""
    db_path = tmp_path / "alembic-iso.db"
    script = BACKEND / "scripts" / "isolated_migrate.py"
    env = {k: v for k, v in os.environ.items() if k not in ("DATABASE_URL", "ENVIRONMENT")}
    env["PYTHONPATH"] = str(BACKEND)
    base = [sys.executable, str(script), "--database-url", f"sqlite:///{db_path}"]

    up = subprocess.run([*base, "upgrade", "head"], cwd=str(BACKEND), env=env,
                        capture_output=True, text=True, timeout=600)
    assert up.returncode == 0, up.stderr[-2000:]
    with sqlite3.connect(db_path) as conn:
        versions = [row[0] for row in conn.execute("select version_num from alembic_version")]
        tables = {row[0] for row in conn.execute(
            "select name from sqlite_master where type='table'")}
    # The head has advanced past Campaign 76's migration (Campaign 77 adds reviewed_evidence_hash),
    # so assert the *current* head rather than a frozen revision: the campaign-76 tables must still
    # exist, and the isolated target must still reach exactly one head.
    assert versions == [HEAD_REVISION]
    assert {"eligibility_assessments", "eligibility_assessment_items"} <= tables

    down = subprocess.run([*base, "downgrade", "a1b2c3d4e5f7"], cwd=str(BACKEND), env=env,
                          capture_output=True, text=True, timeout=600)
    assert down.returncode == 0, down.stderr[-2000:]
    with sqlite3.connect(db_path) as conn:
        versions = [row[0] for row in conn.execute("select version_num from alembic_version")]
        tables = {row[0] for row in conn.execute(
            "select name from sqlite_master where type='table'")}
    assert versions == ["a1b2c3d4e5f7"]
    assert not ({"eligibility_assessments", "eligibility_assessment_items"} & tables)


def test_44_the_wrapper_script_refuses_without_a_url_and_prints_no_secret(tmp_path):
    env = {k: v for k, v in os.environ.items()
           if k not in ("DATABASE_URL", "ENVIRONMENT", "SCHOLARA_ISOLATED_DB_URL")}
    env["PYTHONPATH"] = str(BACKEND)
    script = BACKEND / "scripts" / "isolated_migrate.py"
    completed = subprocess.run([sys.executable, str(script), "current"], cwd=str(BACKEND),
                               env=env, capture_output=True, text=True, timeout=300)
    assert completed.returncode == 2
    assert "REFUSED" in completed.stderr
    assert "no isolated database configured" in completed.stderr


def test_45_fingerprints_identify_a_target_without_exposing_it():
    sqlite_target = db_isolation.classify("sqlite:////tmp/probe.db")
    remote_target = db_isolation.classify("postgresql+psycopg://u:secret@127.0.0.1:55432/probe")
    assert sqlite_target.fingerprint() != remote_target.fingerprint()
    described = str(remote_target.describe())
    assert "secret" not in described and "u:" not in described
    assert remote_target.describe()["kind"] == "loopback"


def test_46_the_engine_is_proven_to_match_the_isolated_target(monkeypatch, tmp_path):
    """A mismatch is refused: importing app.core.database before the bootstrap reads .env."""
    target_url = f"sqlite:///{tmp_path / 'engine-check.db'}"
    monkeypatch.setenv(db_isolation.MODE_ENV, "1")
    monkeypatch.setenv(db_isolation.URL_ENV, target_url)

    db_isolation.assert_engine_isolated(target_url)  # matching engine passes

    with pytest.raises(db_isolation.IsolationError) as excinfo:
        db_isolation.assert_engine_isolated(
            "postgresql+psycopg://u:p@aws-1-ap-south-1.pooler.supabase.com:5432/postgres")
    assert "does not point at the isolated target" in str(excinfo.value)


def test_47_a_mismatched_engine_is_refused_with_an_actionable_message(monkeypatch, tmp_path):
    monkeypatch.setenv(db_isolation.MODE_ENV, "1")
    monkeypatch.setenv(db_isolation.URL_ENV, f"sqlite:///{tmp_path / 'engine-check-2.db'}")
    with pytest.raises(db_isolation.IsolationError) as excinfo:
        db_isolation.assert_engine_isolated(f"sqlite:///{tmp_path / 'other.db'}")
    message = str(excinfo.value)
    assert "does not point at the isolated target" in message
    assert "bootstrap_isolated_environment() before importing app.core.database" in message


def test_48_no_isolation_requested_means_no_engine_check_is_taken_on_trust(monkeypatch):
    monkeypatch.delenv(db_isolation.MODE_ENV, raising=False)
    monkeypatch.delenv(db_isolation.URL_ENV, raising=False)
    with pytest.raises(db_isolation.IsolationError):
        db_isolation.assert_engine_isolated("sqlite:////tmp/whatever.db")


def test_49_a_script_that_imports_the_session_first_is_caught(monkeypatch, tmp_path):
    """End-to-end: the guard fires in a real subprocess with the real import order."""
    script = tmp_path / "wrong_order.py"
    script.write_text(
        "import sys\n"
        f"sys.path.insert(0, {str(BACKEND)!r})\n"
        "from app.core.database import SessionLocal  # noqa: F401  (reads .env at import time)\n"
        "from app.core import db_isolation\n"
        "db_isolation.bootstrap_isolated_environment()\n"
        "db_isolation.assert_engine_isolated()\n"
        "print('NOT CAUGHT')\n",
        encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if k not in ("DATABASE_URL", "ENVIRONMENT")}
    env.update({"PYTHONPATH": str(BACKEND), db_isolation.MODE_ENV: "1",
                db_isolation.URL_ENV: f"sqlite:///{tmp_path / 'wrong-order.db'}"})
    completed = subprocess.run([sys.executable, str(script)], cwd=str(BACKEND), env=env,
                               capture_output=True, text=True, timeout=300)
    assert completed.returncode != 0
    assert "does not point at the isolated target" in completed.stderr
    assert "NOT CAUGHT" not in completed.stdout

