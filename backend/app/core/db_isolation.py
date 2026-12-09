"""Environment isolation for migration and validation runs (Campaign 76).

**Why this exists.** On 2026-12-08 a migration validation run inside this repository applied a
migration to the production database. The command set `SCHOLARA_DATABASE_URL`, which is not a field
name, so pydantic-settings ignored it; `backend/.env` — which points at the production pooler — was
loaded implicitly because the process ran with `backend/` as its working directory, and
`alembic/env.py` trusted whatever `settings.database_url` said. Nothing in the stack could tell "this
run is meant to be isolated" from "this is a deploy".

Three facts make that possible, and this module removes all three:

1. **`.env` is loaded implicitly** by any process whose cwd is `backend/`. Here it is *not loaded at
   all* when isolation is requested: the URL comes from one explicit variable and nothing else.
2. **The override name was guessable.** The field is `database_url`, so the variable is
   `DATABASE_URL` — not `SCHOLARA_DATABASE_URL`. The isolated variable here is deliberately
   unambiguous (`SCHOLARA_ISOLATED_DB_URL`) and is *required* together with an explicit opt-in.
3. **Nothing compared the target with production.** This module refuses a production fingerprint
   outright (known Supabase pooler hosts, and the host recorded in `backend/.env`), refuses a remote
   host unless it is named in an allowlist, and refuses to proceed at all when its configuration is
   missing — a safe failure rather than a silent fallback.

Nothing in here logs, prints or returns a credential. `fingerprint()` returns a short hash of
scheme + host + database name, which is safe to put in a report and still distinguishes targets.
"""
from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Optional, Set
from urllib.parse import urlsplit

#: Turns the isolated path on. Without it, nothing in this module changes any behaviour, so a
#: production deploy (`alembic upgrade head` on Render) is untouched.
MODE_ENV = "SCHOLARA_ISOLATED_DB"
#: The one and only source of the isolated URL when the mode is on.
URL_ENV = "SCHOLARA_ISOLATED_DB_URL"
#: Comma-separated hosts that a *remote* isolated database may use. Never required for loopback.
ALLOW_HOST_ENV = "SCHOLARA_ISOLATED_DB_ALLOW_HOST"

#: Hosts that mean "this process is on the same machine" and are safe for validation.
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost", "0.0.0.0"})

#: Production fingerprints that are refused even when explicitly allowlisted. These are the managed
#: hosts this platform actually deploys on; a validation run never legitimately needs them.
PRODUCTION_HOST_SUFFIXES = (".pooler.supabase.com", ".supabase.co", ".supabase.net",
                            ".supabase.com", ".render.com", ".onrender.com")

#: Environment variables libpq/psycopg read. A validation subprocess strips them so a stray
#: `PGHOST`/`PGSSLMODE` in the caller's shell cannot silently redirect the connection.
LIBPQ_ENV_VARS = (
    "PGHOST", "PGHOSTADDR", "PGPORT", "PGUSER", "PGPASSWORD", "PGDATABASE", "PGSERVICE",
    "PGSSLMODE", "PGOPTIONS", "PGCONNECT_TIMEOUT", "PGSERVICEFILE", "PGPASSFILE", "PGAPPNAME",
)

#: Variables a validation subprocess must not inherit from the caller.
INHERITED_DB_ENV_VARS = ("DATABASE_URL", "ENVIRONMENT", MODE_ENV, URL_ENV, ALLOW_HOST_ENV) \
    + LIBPQ_ENV_VARS

#: Name shapes that carry a connection string whatever a project calls them (`DATABASE_URL`,
#: `SCHOLARA_TEST_DATABASE_URL`, `SQLALCHEMY_DATABASE_URI`, ...). Matching by shape rather than by an
#: exhaustive list is what stops a locally-configured test database from following the child into a
#: migration (found in Campaign 76: a `SCHOLARA_TEST_DATABASE_URL` for the PostgreSQL suite was
#: inherited because it was not on the list).
DB_CONFIG_NAME_HINTS = ("DATABASE_URL", "DATABASE_DSN", "DATABASE_URI", "SQLALCHEMY_DATABASE")


#: Explicit names that carry a connection string or a database safety flag.
_DB_CONFIG_EXACT = frozenset(LIBPQ_ENV_VARS + (MODE_ENV, URL_ENV, ALLOW_HOST_ENV, "DATABASE_URL"))


def is_db_config_name(name: str) -> bool:
    """Whether an environment variable name looks like it carries database configuration.

    `ENVIRONMENT` is deliberately *not* matched here: it is a mode flag rather than a connection
    string, and it is dropped separately (the wrapper always injects ``development``).
    """
    upper = (name or "").upper()
    if upper in _DB_CONFIG_EXACT:
        return True
    return any(hint in upper for hint in DB_CONFIG_NAME_HINTS)


class IsolationError(RuntimeError):
    """The requested database cannot be proven isolated. Raised instead of connecting."""


@dataclass(frozen=True)
class Target:
    """A database target with its classification - and without its credentials."""

    scheme: str
    host: Optional[str]
    port: Optional[int]
    database: str
    kind: str            # "sqlite" | "loopback" | "remote"

    def fingerprint(self) -> str:
        seed = f"{self.scheme}|{self.host or ''}|{self.port or ''}|{self.database}"
        return hashlib.sha256(seed.encode("utf-8")).hexdigest()[:12]

    def describe(self) -> Dict[str, object]:
        """Everything a log or a report may contain. No user, no password, no query string."""
        return {"kind": self.kind, "scheme": self.scheme, "host": self.host,
                "port": self.port, "database": self.database, "fingerprint": self.fingerprint()}


def _truthy(value: Optional[str]) -> bool:
    return (value or "").strip().lower() in ("1", "true", "yes", "on")


def _env_file_path() -> Path:
    """`backend/.env`, resolved from this file rather than from the working directory."""
    return Path(__file__).resolve().parents[2] / ".env"


def env_file_database_host() -> Optional[str]:
    """The host recorded in `backend/.env` for DATABASE_URL, or None.

    Read with a targeted line parser instead of pydantic-settings, because the whole point is to
    know what `.env` says *without* letting it become configuration. Only the host is ever returned:
    the value stays in this function.
    """
    path = _env_file_path()
    try:
        text = path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return None
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        name, _, value = line.partition("=")
        if name.strip() != "DATABASE_URL":
            continue
        host = classify(value.strip().strip('"').strip("'")).host
        return host.lower() if host else None
    return None


def classify(url: str) -> Target:
    """Parse a URL into a credential-free :class:`Target`."""
    raw = (url or "").strip()
    if not raw:
        return Target("", None, None, "", "unknown")
    try:
        parts = urlsplit(raw)
        port = parts.port
    except ValueError:
        return Target("", None, None, "", "unparseable")
    scheme = (parts.scheme or "").split("+")[0].lower()
    if scheme.startswith("sqlite"):
        path = (parts.path or "").lstrip("/")
        return Target("sqlite", None, None, path, "sqlite")
    host = (parts.hostname or "").lower() or None
    database = (parts.path or "").lstrip("/")
    kind = "loopback" if host in LOOPBACK_HOSTS else ("remote" if host else "unknown")
    return Target(scheme, host, port, database, kind)


def production_host_hints() -> Set[str]:
    """Hosts that are known to be production for this repository.

    Two sources, both evidence-based rather than guessed: the host recorded in `backend/.env`, and
    the managed-host suffixes this platform deploys on.
    """
    hints: Set[str] = set()
    recorded = env_file_database_host()
    if recorded:
        hints.add(recorded)
    return hints


def is_production_host(host: Optional[str]) -> bool:
    if not host:
        return False
    low = host.lower()
    if low in production_host_hints():
        return True
    return any(low.endswith(suffix) or low == suffix.lstrip(".")
               for suffix in PRODUCTION_HOST_SUFFIXES)


def allowed_remote_hosts() -> Set[str]:
    raw = os.environ.get(ALLOW_HOST_ENV, "")
    return {item.strip().lower() for item in raw.split(",") if item.strip()}


def isolation_requested() -> bool:
    return _truthy(os.environ.get(MODE_ENV))


def require_isolated(url: str) -> Target:
    """Prove that ``url`` is a validation target, or raise :class:`IsolationError`.

    Ordered from the cheapest question to the most consequential:

    1. is there a URL at all? (missing configuration is a failure, never a fallback)
    2. is it parseable, and is it SQLite or loopback? (the expected shapes)
    3. is it a known production host, or the host this repository's `.env` points at?
    4. if it is remote, was it named explicitly in the allowlist?
    """
    target = classify(url)
    if not (url or "").strip():
        raise IsolationError(
            f"no isolated database configured: set {URL_ENV} (and {MODE_ENV}=1) explicitly. "
            "Isolated validation never falls back to DATABASE_URL or backend/.env.")
    if target.kind == "unparseable" or target.kind == "unknown":
        raise IsolationError("the isolated database URL could not be parsed; refusing to connect")
    if is_production_host(target.host):
        raise IsolationError(
            f"refusing an isolated run against a production database host "
            f"(fingerprint {target.fingerprint()}). Use a disposable local instance.")
    if target.kind == "remote" and target.host not in allowed_remote_hosts():
        raise IsolationError(
            f"refusing a remote host for an isolated run (fingerprint {target.fingerprint()}). "
            f"Loopback is always allowed; a remote host must be named explicitly in the "
            f"allowlist {ALLOW_HOST_ENV}.")
    return target


def bootstrap_isolated_environment() -> Optional[Target]:
    """Point the whole process at the isolated database, before any app import reads settings.

    Called at the top of `alembic/env.py`. It rewrites `DATABASE_URL` and `ENVIRONMENT` *in this
    process's environment*, so `app.core.config.Settings` (and therefore the engine built at import
    time in `app.core.database`) resolve to the isolated target rather than to whatever `.env` says.
    `.env` is never read: `SCHOLARA_ISOLATED_DB_URL` is the only input.

    Returns None and does nothing when isolation was not requested, so a deployment is unaffected.
    """
    if not isolation_requested():
        return None
    url = os.environ.get(URL_ENV, "").strip()
    target = require_isolated(url)
    os.environ["DATABASE_URL"] = url
    os.environ["ENVIRONMENT"] = "development"
    return target


def isolated_url() -> str:
    """The validated isolated URL. Raises rather than returning anything else."""
    url = os.environ.get(URL_ENV, "").strip()
    require_isolated(url)
    return url


def subprocess_environment(url: str, base: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    """A sanitized environment for a validation subprocess.

    Every database-ish variable the caller may hold is dropped, then exactly one isolated URL - the
    one the caller was told to use - is injected. A stray `DATABASE_URL`, `PGHOST` or `.env` therefore
    cannot reach the child, which is the property that makes the scripted procedure safe rather than
    the operator careful.
    """
    require_isolated(url)
    env = dict(base if base is not None else os.environ)
    for name in [k for k in env if is_db_config_name(k) or k.upper() == "ENVIRONMENT"]:
        env.pop(name, None)
    env[MODE_ENV] = "1"
    env[URL_ENV] = (url or "").strip()
    env["ENVIRONMENT"] = "development"
    return env


def assert_engine_isolated(engine_or_url: Any = None) -> Target:
    """Prove the engine a script is about to use points at the isolated target.

    This exists because the isolation bootstrap can only work if it runs *before* `app.core.database`
    is imported: that module builds its engine from settings at import time. A script that imports
    the session first, then asks for isolation, gets a truthful "isolated target" from this module and
    a production engine from the other one - silently. Measured in Campaign 76, where an ad-hoc probe
    did exactly that and read the production register instead of the fixture database.

    Call this immediately after importing the engine/session in any isolated script. Never guess:
    compare what the engine will actually connect to against the requested target.
    """
    target = bootstrap_isolated_environment()  # re-validates the request; idempotent
    if target is None:
        raise IsolationError(
            f"no isolated database was requested; set {MODE_ENV}=1 and {URL_ENV}=<disposable url>")

    url = engine_or_url
    if url is None:
        from app.core.database import engine  # imported here on purpose: see the docstring
        url = engine
    url = getattr(url, "url", url)
    actual = classify(str(url))
    if actual is None:
        raise IsolationError("the engine is not pointed at a database this module can verify")
    if actual.fingerprint() != target.fingerprint():
        raise IsolationError(
            "the SQLAlchemy engine does not point at the isolated target "
            f"({actual.describe()['host'] or actual.describe()['database']} != "
            f"{target.describe()['host'] or target.describe()['database']}). "
            "app.core.database was imported before isolation was bootstrapped, so it read .env. "
            "Call bootstrap_isolated_environment() before importing app.core.database.")
    return target


__all__ = [
    "MODE_ENV", "URL_ENV", "ALLOW_HOST_ENV", "IsolationError", "Target",
    "classify", "env_file_database_host", "production_host_hints", "is_production_host",
    "isolation_requested", "require_isolated", "bootstrap_isolated_environment",
    "isolated_url", "subprocess_environment", "allowed_remote_hosts", "assert_engine_isolated",
    "is_db_config_name", "DB_CONFIG_NAME_HINTS",
]
