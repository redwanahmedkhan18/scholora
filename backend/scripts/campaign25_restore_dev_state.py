"""Campaign 25 — rebuild the disposable development database to the campaign's recorded state.

The full test suite drops and recreates its schema, so running it against the drill database erases
the campaign's catalogue and research rows. This script puts back exactly what the campaign
documents, from the same scripts, in the same order, and writes nothing that a script did not read
from an official page.

It is idempotent and safe to run twice.

  DATABASE_URL=postgresql+psycopg://postgres:drillpw@127.0.0.1:5435/scholara_restore \
      ENVIRONMENT=development python scripts/campaign25_restore_dev_state.py
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.core.database import SessionLocal  # noqa: E402

HERE = Path(__file__).resolve().parent
BACKEND = HERE.parent

SEQUENCE = [
    # catalogue
    ("campaign16_japan_import.py", "the original Japanese institutions"),
    ("campaign17_japan_import.py", "the remaining Japanese institutions"),
    ("campaign18_admissions_import.py", "admissions destinations"),
    ("campaign21_admissions_import.py", "per-level admissions destinations"),
    ("campaign22_graduate_scope.py", "master's/doctoral scope"),
    ("campaign23_cycle_metadata.py", "the cycles the official pages state"),
    # research queues
    ("campaign24_global_research.py", "the global evidence batch (queues claims, approves nothing)"),
    ("campaign25_institution_evidence.py", "the selected institution's additional evidence"),
    ("campaign24_restore_dev_state.py", "the former-name alias and the pending Science Tokyo cycle"),
]


def _run(script: str) -> None:
    result = subprocess.run([sys.executable, str(HERE / script)], cwd=BACKEND,
                            capture_output=True, text=True)
    tail = (result.stdout or result.stderr or "").strip().splitlines()[-1:] or [""]
    print(f"  {script:<42} exit={result.returncode} {tail[0][:70]}")


def main() -> None:
    print("catalogue and research rows:")
    for script, why in SEQUENCE:
        print(f" * {why}")
        _run(script)

    print("retrieval index:")
    from app.services import monitor, retrieval

    db = SessionLocal()
    try:
        counts = retrieval.rebuild_index(db, embed=False)
        print(f"  chunks={counts['total']} cycles_indexed={counts['admissions_cycles_indexed']}")
        sources = monitor.eligible_sources(db, limit=40)
        run = monitor.run_monitor(db, sources=sources, limit=len(sources))
        db.commit()
        print(f"  monitored={run['checked']} failures={run['failures']} changes={run['changes']}")
    finally:
        db.close()


if __name__ == "__main__":
    main()
