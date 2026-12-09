"""Run a migration command against an **explicitly isolated** database (Campaign 76).

This is the only supported way to validate migrations outside production. It exists because a bare
`alembic upgrade head` in this repository is dangerous: `backend/.env` points at the production
pooler and is loaded implicitly, so the target depends on the operator's shell rather than on an
explicit decision.

What this script guarantees:

* the target comes from `--database-url` (or `SCHOLARA_ISOLATED_DB_URL`) and from nowhere else;
* the URL is refused when it is a production host, when it is the host `backend/.env` points at, when
  it is an unlisted remote host, or when it is missing at all;
* the child process inherits **no** database configuration - `DATABASE_URL`, `ENVIRONMENT`, every
  `PG*` variable and any earlier `SCHOLARA_ISOLATED_DB*` value are removed and exactly one isolated
  URL is injected;
* only a fingerprint (a short hash of scheme/host/database) is printed, never the URL, user or
  password.

Usage::

    python scripts/isolated_migrate.py --database-url postgresql+psycopg://u@127.0.0.1:55432/probe \\
        upgrade head
    python scripts/isolated_migrate.py --database-url ... downgrade a1b2c3d4e5f7
    python scripts/isolated_migrate.py --database-url ... current

Exit codes: 0 success, 2 refused by the isolation guard, 3 alembic failed.
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from app.core import db_isolation  # noqa: E402


def _parse(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run alembic against an isolated database.")
    parser.add_argument("--database-url", default=os.environ.get(db_isolation.URL_ENV, ""),
                        help="explicit isolated database URL (contains credentials: never echo it)")
    parser.add_argument("command", nargs="+", help="alembic command, e.g. 'upgrade head'")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse(list(sys.argv[1:] if argv is None else argv))
    url = (args.database_url or "").strip()
    try:
        target = db_isolation.require_isolated(url)
    except db_isolation.IsolationError as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return 2

    child_env = db_isolation.subprocess_environment(
        url, {k: v for k, v in os.environ.items() if k not in ("DATABASE_URL", "ENVIRONMENT")})
    print(f"isolated target: {target.describe()}", flush=True)

    completed = subprocess.run(
        [sys.executable, "-m", "alembic", *args.command],
        cwd=str(BACKEND), env=child_env, check=False,
    )
    return 0 if completed.returncode == 0 else 3


if __name__ == "__main__":
    raise SystemExit(main())
