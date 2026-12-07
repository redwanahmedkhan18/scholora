"""Campaign 58 — deployment-wiring regression tests (Campaign 57 finding M-1).

Campaign 55 added ``settings.validate_deployment()`` to three process entry points and Campaign 55's
own suite proved the *validator* is correct. It did **not** prove that the three entry points actually
*call* it: the web lifespan, the Celery worker import, and the administrative CLI write path were only
covered by inspection. A future refactor could drop one of those call lines and no test would fail.

These tests close that gap by driving the **real entry points** in a subprocess (a fresh interpreter,
exactly like a deployed web boot / worker boot / operator command) and asserting the guard fires on a
production posture that must be refused. Nothing here mocks ``validate_deployment`` away; if the call
is removed from any entry point, the corresponding test fails.

The production posture used is the *published placeholder* key the repository actually shipped. It is
public, so asserting on it is safe. The production DB URL is a syntactically valid Session Pooler URL
with a synthetic (non-secret) host/user, so the import-time DB-URL guard is satisfied and the test
reaches the *secret* validation under test; no connection is ever made.
"""
from __future__ import annotations

import os
import secrets
import subprocess
import sys
import textwrap
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[1]

# The exact published placeholder family the repository shipped in backend/.env.example. Public.
SHIPPED_PLACEHOLDER = "change-me-in-production-please-use-openssl-rand-hex-32"

# A syntactically valid Supabase Session Pooler URL with a synthetic host/user. It is never
# connected to: validation is pure string/config inspection. sslmode=require and the pooler host
# satisfy the import-time database guard so the process reaches the secret check under test.
SYNTHETIC_PG_URL = (
    "postgresql+psycopg://postgres.c58test:not-a-real-password"
    "@aws-0-c58.pooler.supabase.com:6543/postgres?sslmode=require"
)


def _run(script: str, *, extra_env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    """Run a python snippet in a fresh interpreter with a controlled environment."""
    env = {
        "PATH": os.environ.get("PATH", ""),
        "PYTHONPATH": str(BACKEND_ROOT),
        "PYTHONDONTWRITEBYTECODE": "1",
        # A neutral base so the snippet's own values fully decide the posture.
        "ENVIRONMENT": "production",
        "APP_ENV": "",
        "ALLOWED_ORIGINS": "",
        "CORS_ORIGINS": "https://scholara.com.bd",
        "PUBLIC_SITE_URL": "https://scholara.com.bd",
        "SECRET_KEY": SHIPPED_PLACEHOLDER,           # refused by design
        "ASSISTANT_SESSION_SECRET": secrets.token_hex(32),
        "INTERNAL_API_TOKEN": "i" + secrets.token_hex(20),
        "DATABASE_URL": SYNTHETIC_PG_URL,
        "REDIS_URL": "",
        "CELERY_BROKER_URL": "",
    }
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        [sys.executable, "-c", textwrap.dedent(script)],
        capture_output=True, text=True, env=env, cwd=str(BACKEND_ROOT), timeout=120,
    )


def _refused(result: subprocess.CompletedProcess, name: str) -> bool:
    """True iff the process refused at the secret guard (RuntimeError naming ``name``)."""
    blob = result.stdout + result.stderr
    return result.returncode != 0 and "RuntimeError" in blob and name in blob


# --------------------------------------------------------------------------- Web lifespan (main.py)
_WEB = """
    from fastapi.testclient import TestClient
    from app.main import app
    with TestClient(app):      # entering the context runs the lifespan
        pass
    print("STARTED")
"""


def test_the_web_lifespan_is_wired_to_deployment_validation():
    """Booting the ASGI app under a refused production posture must abort at the validator.

    If ``settings.validate_deployment()`` is removed from ``main.lifespan`` the app would start and
    this test would see ``STARTED`` and fail.
    """
    result = _run(_WEB)
    assert not (result.returncode == 0 and "STARTED" in result.stdout), (
        "the web app started under a published placeholder key; the lifespan guard is missing\n"
        + result.stdout + result.stderr
    )
    assert _refused(result, "SECRET_KEY"), result.stdout + result.stderr


def test_the_web_lifespan_starts_under_a_valid_production_posture():
    """Counterpart: a genuine key must let the same lifespan path proceed past the validator.

    This intentionally only proves the *validator* is satisfied (the DB is synthetic and never
    connected); it fails if the guard over-rejects a legitimate configuration.
    """
    script = """
        from app.core.config import settings
        settings.validate_deployment()      # the exact call the lifespan makes first
        print("VALID")
    """
    result = _run(script, extra_env={"SECRET_KEY": secrets.token_hex(32)})
    assert result.returncode == 0 and "VALID" in result.stdout, result.stdout + result.stderr


# --------------------------------------------------------------------------- Worker import (tasks.py)
_WORKER = """
    import app.services.tasks  # importing the worker module runs its startup guard
    print("WORKER_STARTED")
"""


def test_the_worker_startup_is_wired_to_deployment_validation():
    """A worker process must refuse a production posture with the published placeholder.

    The guard lives at module import inside ``if settings.celery_broker_url:``; we set a broker so
    the worker path (not the web path) is the one exercised. Removing the call makes the import
    succeed and this test fail.
    """
    result = _run(_WORKER, extra_env={
        "CELERY_BROKER_URL": "redis://127.0.0.1:6399/0",
        "REDIS_URL": "redis://127.0.0.1:6399/0",
    })
    assert not (result.returncode == 0 and "WORKER_STARTED" in result.stdout), (
        "the worker imported under a published placeholder key; the worker startup guard is "
        "missing\n" + result.stdout + result.stderr
    )
    assert _refused(result, "SECRET_KEY"), result.stdout + result.stderr


def test_the_worker_does_not_run_the_guard_when_no_broker_is_configured():
    """Without a broker the worker module is not a worker and must not import-time validate.

    This documents the exact boundary of the guard: it is scoped to a configured worker.
    """
    result = _run(_WORKER)  # no CELERY_BROKER_URL in the base env
    assert result.returncode == 0 and "WORKER_STARTED" in result.stdout, (
        result.stdout + result.stderr
    )


# ------------------------------------------------------------------- CLI write path (mgmt_admin.py)
def test_a_cli_write_path_is_wired_to_deployment_validation():
    """An operator write command must refuse a production posture with the placeholder key.

    ``--set-password`` is a write: it must run the same guard as the web and worker before touching
    the database. The write never executes because the guard raises first.
    """
    script = """
        import sys
        from app import mgmt_admin
        rc = mgmt_admin.main(["--set-password", "someone@scholara.com.bd", "--expect-target", "x"])
        print("CLI_WROTE", rc)
    """
    result = _run(script)
    assert not (result.returncode == 0 and "CLI_WROTE" in result.stdout), (
        "the CLI reached a write under a published placeholder key; the write-path guard is "
        "missing\n" + result.stdout + result.stderr
    )
    assert _refused(result, "SECRET_KEY"), result.stdout + result.stderr


def test_a_cli_readonly_path_is_not_gated_by_the_secret_guard():
    """Read-only inspection must stay available even under a refused posture.

    ``--show-target`` is deliberately ungated so an operator can diagnose a broken deployment
    before fixing it. Under a placeholder key it must fail for a *different* reason (or succeed
    enough to print), never be blocked by the SECRET_KEY guard itself.
    """
    script = """
        from app import mgmt_admin
        try:
            mgmt_admin.main(["--show-target"])
        except RuntimeError as exc:
            print("READONLY_BLOCKED", str(exc))
    """
    result = _run(script)
    blob = result.stdout + result.stderr
    # It may fail because the synthetic DB cannot be connected to, but it must NOT be the secret
    # guard that stops it.
    assert "READONLY_BLOCKED" not in blob or "SECRET_KEY" not in blob, blob
