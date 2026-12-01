"""Campaign 27 — re-derive every entity's stored trust state from its register.

Why this exists: an entity's *presentation* state is the `confidence` column, which is written by
`review.refresh_entity_state` whenever a review action changes a register row. A script that writes
register rows directly - a research batch, the Japan importer - does not go through a review action, so
the column and the register can disagree: the register says NEEDS_REVIEW because a newly found claim is
undecided, while the column still says VERIFIED from an earlier decision. Two answers to "is this
presentable?" is what Campaign 26 found in the coverage matrix and what Campaign 27 measured on five
Japanese institutions.

The sync is fail-closed by construction: it calls the same derivation the review workflow calls, so it
can only ever move a column to what the register already says - it cannot certify a field, and
`_apply_entity_state`'s promotion guard still applies (a pending material change or a newer
disagreeing row blocks the write).

Usage:
  DATABASE_URL=... ENVIRONMENT=development python scripts/campaign27_sync_entity_state.py
        [--apply] [--json PATH]
"""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.core.database import SessionLocal  # noqa: E402
from app.models.education import Program, University  # noqa: E402
from app.services import review  # noqa: E402

ACTOR = "campaign27-sync@system.invalid"


def sync(db, *, apply: bool) -> Dict[str, Any]:
    changes: List[Dict[str, Any]] = []
    for model, entity_type in ((University, "university"), (Program, "program")):
        ids = [row[0] for row in db.query(model.id).all()]
        for entity_id in ids:
            current = (db.get(model, entity_id).confidence or "").upper()
            derivation = review.explain_entity_state(db, entity_type, entity_id)
            derived = derivation["state"]
            if current == derived:
                continue
            changes.append({"entity_type": entity_type, "entity_id": int(entity_id),
                            "stored": current, "derived": derived,
                            "reason": derivation["reason"],
                            "supplementary": derivation.get("supplementary")})
            if apply:
                review.refresh_entity_state(db, entity_type, entity_id, ACTOR)
    if apply:
        db.commit()
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "applied": apply,
        "changed": len(changes),
        "changes": changes,
        "note": ("The stored state is written by the same derivation the review workflow uses, so "
                 "this can only make the two agree; it certifies nothing."),
    }


def main() -> None:
    apply = "--apply" in sys.argv[1:]
    args = sys.argv[1:]
    out = Path(args[args.index("--json") + 1]) if "--json" in args else Path(
        "/home/user/audit-reports/campaign27-entity-state-sync.json")
    db = SessionLocal()
    try:
        package = sync(db, apply=apply)
    finally:
        db.close()
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(package, indent=2, ensure_ascii=False))
    print(f"{'applied' if apply else 'dry-run'}: {package['changed']} entity state(s) differ")
    for change in package["changes"][:40]:
        print(f"  {change['entity_type']} {change['entity_id']}: {change['stored']} -> "
              f"{change['derived']} ({change['reason']})")
    print(f"wrote {out}")


if __name__ == "__main__":
    main()
