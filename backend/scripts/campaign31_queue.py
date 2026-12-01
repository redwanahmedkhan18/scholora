"""Campaign 31 — build the human-review queue from the reference database.

Emits ``campaign31-review-queue.{json,md}`` with every open claim enriched the same way the review API
enriches it (institution, destination, scope, derived state, source, timestamps). It reads only; it never
decides or writes a claim.

Usage:
  PYTHONPATH=. DATABASE_URL=postgresql+psycopg://… python scripts/campaign31_queue.py
"""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.api.v1.routers.admin_platform import _claim_scope, _conflict_payload, _entity_context  # noqa: E402
from app.core.database import SessionLocal  # noqa: E402
from app.models.crm import AuditLog, DataVerification  # noqa: E402
from sqlalchemy import func, select  # noqa: E402

OUT = Path("/home/user/audit-reports")
OPEN = ("NEEDS_REVIEW", "OUTDATED", "CONFLICTING")
#: The claims the campaign asks to prioritise, in review order.
PRIORITY = [106, 107, 108, 109, 130, 131, 132, 133, 112, 114, 115, 2, 3, 141, 96, 97,
            126, 138, 139, 140, 142]


def main() -> int:
    db = SessionLocal()
    try:
        rows = (db.query(DataVerification)
                .filter(DataVerification.status.in_(OPEN))
                .order_by(DataVerification.entity_type, DataVerification.entity_id,
                          DataVerification.id).all())
        ctx = _entity_context(db, list(rows))
        items = []
        for r in rows:
            c = ctx.get((r.entity_type, r.entity_id)) or {}
            items.append({
                "claim_id": r.id,
                "institution": c.get("entity_label"),
                "destination": c.get("destination"),
                "scope": _claim_scope(r),
                "field": r.field_name,
                "value": r.field_value,
                "source_url": r.source_url,
                "source_type": r.source_type,
                "retrieved_at": r.retrieved_at.isoformat() if r.retrieved_at else None,
                "verified_at": r.verified_at.isoformat() if r.verified_at else None,
                "verified_by": r.verified_by,
                "status": r.status,
                "entity_state": c.get("entity_state"),
                "conflict_with": _conflict_payload(r.conflict_with),
                "priority": r.id in PRIORITY,
            })
        states = dict(db.query(DataVerification.status, func.count())
                      .group_by(DataVerification.status).all())
        payload = {
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "source": "reference database (scholara_restore); production state must be reconciled before review",
            "states": {k: int(v) for k, v in states.items()},
            "audit_entries": db.scalar(select(func.count()).select_from(AuditLog)),
            "open_claims": len(items),
            "items": items,
        }
        (OUT / "campaign31-review-queue.json").write_text(json.dumps(payload, indent=1))

        lines = [
            "# Campaign 31 — human review queue (reference database)",
            "",
            f"*Generated {payload['generated_at']} from the reference database. This is a **queue, not a "
            f"decision**: every row remains in its stated lifecycle state until a real DATA_MANAGER decides "
            f"it. Recommendations live in the Campaign 28/29 packs and are not copied here as decisions.*",
            "",
            f"Open claims: **{len(items)}** across states "
            + ", ".join(f"{k} {v}" for k, v in sorted(payload["states"].items())) + ".",
            "",
            "> **Production caveat:** this queue was built from the local reference database. The "
            "production database must be re-read by an authorized operator before the session; a claim's "
            "state here is not proof of its production state.",
            "",
            "| Claim | Institution / programme | Dest. | Scope | Field | State | Source |",
            "|---|---|---|---|---|---|---|",
        ]
        for it in items:
            lines.append(
                f"| {it['claim_id']} | {it['institution']} | {it['destination'] or '—'} | "
                f"{it['scope']} | `{it['field']}` | `{it['status']}` | {it['source_url'] or '—'} |")
        priority = [it for it in items if it["priority"]]
        lines += ["", "## Priority claims", "",
                  "| Claim | Institution | Scope | Field | State | Entity state | Source |",
                  "|---|---|---|---|---|---|---|"]
        for it in priority:
            lines.append(
                f"| {it['claim_id']} | {it['institution']} | {it['scope']} | `{it['field']}` | "
                f"`{it['status']}` | `{it['entity_state']}` | {it['source_url'] or '—'} |")
        (OUT / "campaign31-review-queue.md").write_text("\n".join(lines) + "\n")
        print(f"wrote {len(items)} open claims ({len(priority)} priority) to campaign31-review-queue.*")
    finally:
        db.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
