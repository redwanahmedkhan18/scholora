"""Evidence corpus reconciliation CLI - read-only by construction (Campaign 35).

    python -m app.mgmt_reconcile --source <source-db> --out manifest.json

The tool answers one question: *given the reference corpus and the production corpus as they are
today, which claims could a human reviewer import, and which must not be touched?* It never writes
to either database, and there is no apply path to enable: ``--apply`` is refused with a message that
names the campaign-level authorization an import would need.

Read-only is enforced at the connection, not only by convention:

* PostgreSQL: the first statement of the session is ``SET TRANSACTION READ ONLY``;
* SQLite: ``PRAGMA query_only=ON``.

Both are set before any catalogue or claim is read, and the session is rolled back and closed
afterwards. The only file written is the manifest the operator asks for.

No database URL, credential, host or claim *value* is printed or stored in the manifest.
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session, sessionmaker

from app.core.database import database_url as _default_url
from app.services import reconciliation


def _read_only_session(url: str) -> tuple[Session, str]:
    """A session that cannot write, plus a label safe to print and to store."""
    engine = create_engine(url, future=True)
    maker = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    db = maker()
    dialect = engine.dialect.name
    if dialect == "postgresql":
        db.execute(text("SET TRANSACTION READ ONLY"))
        label = "postgresql"
    elif dialect == "sqlite":
        db.execute(text("PRAGMA query_only=ON"))
        label = "sqlite"
    else:
        label = dialect
    return db, label


def run(source_url: str, target_url: str, *, out: Optional[str] = None,
        markdown: Optional[str] = None) -> dict:
    source_db, source_label = _read_only_session(source_url)
    target_db, target_label = _read_only_session(target_url)
    try:
        manifest = reconciliation.build_manifest(
            source_db=source_db, target_db=target_db,
            source_label=source_label, target_label=target_label,
            now=datetime.now(timezone.utc),
        )
    finally:
        for db in (source_db, target_db):
            try:
                db.rollback()
            finally:
                db.close()

    if out:
        Path(out).write_text(json.dumps(manifest, indent=1, sort_keys=False), encoding="utf-8")
    if markdown:
        Path(markdown).write_text(reconciliation.render_markdown(manifest), encoding="utf-8")
    return manifest


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Classify reference-corpus evidence against a target corpus. Read-only.")
    parser.add_argument("--source", required=True,
                        help="source corpus database URL (the reference corpus)")
    parser.add_argument("--target", default=_default_url,
                        help="target corpus database URL (defaults to this deployment's DATABASE_URL)")
    parser.add_argument("--out", default="", help="write the JSON manifest here")
    parser.add_argument("--markdown", default="", help="write a Markdown summary here")
    parser.add_argument("--dry-run", action="store_true", default=True,
                        help="the only supported mode; present so a run can be explicit")
    parser.add_argument("--apply", action="store_true",
                        help="refused: importing evidence needs its own campaign authorization")
    args = parser.parse_args(argv)

    if args.apply:
        print(
            "Refused. This tool has no apply path. Importing evidence into production requires a "
            "separate, explicitly authorized campaign with a transaction plan, a rollback plan and "
            "a confirmed target fingerprint. Produce the manifest, have a reviewer read it, and "
            "authorize an import separately.",
            file=sys.stderr,
        )
        return 2

    if args.source.strip().lower() == (args.target or "").strip().lower():
        print("Refusing to reconcile a corpus against itself.", file=sys.stderr)
        return 2

    manifest = run(args.source, args.target, out=args.out or None,
                   markdown=args.markdown or None)
    counts = manifest["counts_by_classification"]
    print(f"manifest {manifest['manifest_version']}  hash {manifest['content_hash']}")
    print(f"source claims={manifest['source']['claims']}  "
          f"target claims={manifest['target']['claims']}")
    for cls in reconciliation.CLASSES:
        print(f"  {cls:<26} {counts.get(cls, 0)}")
    print("writes performed: 0")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
