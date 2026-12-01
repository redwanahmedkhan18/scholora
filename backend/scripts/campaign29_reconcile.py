"""Campaign 29 — reconcile the live claim register against Campaign 28's reported figures.

Reads the database the reviews are meant for (never production), and writes
``campaign29-current-claim-reconciliation.md``. It changes nothing; it is a measurement.

Usage:
  PYTHONPATH=. DATABASE_URL=postgresql+psycopg://… python scripts/campaign29_reconcile.py
"""
from __future__ import annotations

import os
import sys
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.core.database import SessionLocal  # noqa: E402
from app.models.crm import AuditLog, DataVerification  # noqa: E402
from app.models.education import Country, Program, University  # noqa: E402
from sqlalchemy import func, select  # noqa: E402

OUT = Path("/home/user/audit-reports/campaign29-current-claim-reconciliation.md")
OPEN = ("NEEDS_REVIEW", "OUTDATED", "CONFLICTING")


def main() -> int:
    db = SessionLocal()
    try:
        countries = {c.id: c.name for c in db.query(Country).all()}
        unis = {u.id: u for u in db.query(University).all()}
        progs = {p.id: p for p in db.query(Program).all()}
        states = {s: n for s, n in db.query(DataVerification.status, func.count())
                  .group_by(DataVerification.status).all()}
        total = db.scalar(select(func.count()).select_from(DataVerification))
        audits = db.query(AuditLog).order_by(AuditLog.id).all()
        open_rows = (db.query(DataVerification)
                     .filter(DataVerification.status.in_(OPEN))
                     .order_by(DataVerification.entity_type, DataVerification.entity_id,
                               DataVerification.id).all())

        def owner(r):
            if r.entity_type == "university":
                u = unis.get(r.entity_id)
                return (u.name if u else f"university#{r.entity_id}",
                        countries.get(u.country_id) if u else None)
            if r.entity_type in ("program", "program_requirement"):
                p = progs.get(r.entity_id)
                u = unis.get(p.university_id) if p else None
                return (u.name if u else f"program#{r.entity_id}",
                        countries.get(u.country_id) if u else None)
            return (r.entity_type + f"#{r.entity_id}", None)

        by_inst = defaultdict(Counter)
        for r in open_rows:
            name, _ = owner(r)
            by_inst[name][r.status] += 1

        lines = [
            "# Campaign 29 — current claim reconciliation",
            "",
            f"*Read live from the development database at {datetime.now(timezone.utc).isoformat()}. "
            "Nothing was changed.*",
            "",
            "## Register state",
            "",
            "| Measure | Value |",
            "|---|---|",
            f"| Claim rows | **{total}** |",
            f"| Universities | {db.scalar(select(func.count()).select_from(University))} |",
            f"| Programmes | {db.scalar(select(func.count()).select_from(Program))} |",
            f"| Audit entries | **{len(audits)}** |",
        ]
        for state in ("VERIFIED", "NEEDS_REVIEW", "UNVERIFIED", "CONFLICTING", "OUTDATED", "RETIRED",
                      "WITHDRAWN", "REJECTED"):
            lines.append(f"| {state} | {states.get(state, 0)} |")
        lines += ["", "## Open claims by institution", "",
                  "| Institution | NEEDS_REVIEW | OUTDATED | CONFLICTING | Open total |",
                  "|---|---|---|---|---|"]
        for name in sorted(by_inst):
            c = by_inst[name]
            lines.append(f"| {name} | {c['NEEDS_REVIEW']} | {c['OUTDATED']} | {c['CONFLICTING']} | "
                         f"{sum(c.values())} |")
        lines += ["", f"**{len(open_rows)} open claims** across {len(by_inst)} institutions / "
                  "programme records.", "", "## Every open claim", "",
                  "| Claim | Institution | Dest. | Field | State | Value / source |",
                  "|---|---|---|---|---|---|"]
        for r in open_rows:
            name, dest = owner(r)
            value = (r.field_value or "").replace("|", "\\|")[:70]
            lines.append(f"| {r.id} | {name} | {dest or '—'} | `{r.field_name}` | `{r.status}` | "
                         f"{value} |")
        lines += ["", "## Audit history", ""]
        if not audits:
            lines.append("No audit entries.")
        else:
            lines += ["| # | Action | Entity | Actor | When |", "|---|---|---|---|---|"]
            for a in audits:
                lines.append(f"| {a.id} | {a.action} | {a.entity_type}#{a.entity_id} | "
                             f"{a.actor_email} | {a.created_at} |")
        lines += ["", "## Reconciliation against Campaign 28", "",
                  "| Campaign 28 figure | Reported | Live | Match |",
                  "|---|---|---|---|",
                  f"| Claim rows | 142 | {total} | {'yes' if total == 142 else 'NO'} |",
                  f"| NEEDS_REVIEW | 55 | {states.get('NEEDS_REVIEW', 0)} | "
                  f"{'yes' if states.get('NEEDS_REVIEW', 0) == 55 else 'NO'} |",
                  f"| VERIFIED | 71 | {states.get('VERIFIED', 0)} | "
                  f"{'yes' if states.get('VERIFIED', 0) == 71 else 'NO'} |",
                  f"| Pending (N+O+C) | 57 | {len(open_rows)} | "
                  f"{'yes' if len(open_rows) == 57 else 'NO'} |",
                  f"| Audit entries | 1 | {len(audits)} | {'yes' if len(audits) == 1 else 'NO'} |",
                  "",
                  "Claims **139** and **140** are `NEEDS_REVIEW` here. Campaign 28 corrected their "
                  "*recommendation* to WITHDRAW; it did not change the rows (it made no decision). "
                  "No withdrawal audit entry exists, so a later human withdrawal would be the first "
                  "transition, not a duplicate.", ""]
        OUT.write_text("\n".join(lines) + "\n")
        print(f"wrote {OUT} ({len(open_rows)} open claims, {len(audits)} audit entries)")
    finally:
        db.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
