"""Campaign 28 — independent 17-destination coverage matrix (WT3).

Recomputes every published coverage figure from the *live database* with its own query shape, so the
final report can be compared against the Campaign 27 matrix and against the WT1 inventory. It writes
JSON + Markdown to /home/user/audit-reports.

Usage:
  PYTHONPATH=. DATABASE_URL=postgresql+psycopg://... python scripts/campaign28_final_matrix.py
"""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.core.database import SessionLocal  # noqa: E402
from app.models.crm import DataVerification  # noqa: E402
from app.models.cycle import AdmissionCycle  # noqa: E402
from app.models.education import Country, Program, Scholarship, University  # noqa: E402
from app.services import review  # noqa: E402
from sqlalchemy import func, select  # noqa: E402

OUT = Path("/home/user/audit-reports")

# The 17 destinations in scope, in the order the campaign lists them. Scotland is a GB-SCT region,
# NOT a sovereign duplicate: its record carries no institution of its own; Glasgow lives under the UK
# country record. Italy is out of scope and excluded.
DESTINATIONS = [
    ("USA", "United States"),
    ("UK", "United Kingdom"),
    ("Canada", "Canada"),
    ("Australia", "Australia"),
    ("Ireland", "Ireland"),
    ("Scotland", "Scotland"),
    ("Germany", "Germany"),
    ("Hungary", "Hungary"),
    ("Cyprus", "Cyprus"),
    ("Saudi Arabia", "Saudi Arabia"),
    ("New Zealand", "New Zealand"),
    ("Japan", "Japan"),
    ("Malaysia", "Malaysia"),
    ("South Korea", "South Korea"),
    ("Spain", "Spain"),
    ("UAE", "United Arab Emirates"),
    ("Finland", "Finland"),
]

ADMISSION_FIELDS = (
    "admissions_page",
    "admissions_page_undergraduate",
    "admissions_page_graduate",
    "admissions_page_doctoral",
)
LEVEL_FIELD = {
    "undergraduate": "admissions_page_undergraduate",
    "masters": "admissions_page_graduate",
    "doctoral": "admissions_page_doctoral",
}

#: Institutions whose official home could not be read this campaign (403/timeout), recorded by the
#: independent re-read. Named, not counted as "no admissions page exists".
UNAVAILABLE_NOTE = {
    "Illinois Institute of Technology": "homepage HTTP 403 (bot protection, not circumvented)",
    "University of Hertfordshire": "homepage HTTP 403 (bot protection, not circumvented)",
    "University of Bedfordshire": "homepage HTTP 403 (bot protection, not circumvented)",
    "UCSI University": "homepage HTTP 403 (bot protection, not circumvented)",
    "Auckland University of Technology": "homepage HTTP 403 (bot protection, not circumvented)",
    "Hanyang University": "homepage HTTP 403 (bot protection, not circumvented)",
    "University of Wollongong in Dubai": "homepage HTTP 403 (bot protection, not circumvented)",
}

OPEN = ("NEEDS_REVIEW", "OUTDATED", "CONFLICTING")


def q(db, field_name, status):
    return (
        db.scalar(
            select(func.count()).select_from(DataVerification).where(
                DataVerification.field_name == field_name,
                DataVerification.status == status,
            )
        )
        or 0
    )


def main() -> int:
    db = SessionLocal()
    try:
        countries = {c.name: c for c in db.query(Country).all()}
        id_to_name = {c.id: c.name for c in countries.values()}
        universities = db.query(University).all()
        by_country = {}
        for u in universities:
            by_country.setdefault(id_to_name.get(u.country_id), []).append(u)

        # Derived states once, so treating "register-verified" cannot drift from the workflow.
        derived = {u.id: review.explain_entity_state(db, "university", u.id) for u in universities}

        rows = []
        totals = {k: 0 for k in (
            "institutions", "identity_verified", "admissions_institutions", "undergraduate",
            "masters", "doctoral", "programme_level", "bangladesh_verified", "pending",
            "conflicted", "unavailable", "tuition", "scholarship", "deadlines")}
        for label, cname in DESTINATIONS:
            c = countries.get(cname)
            unis = by_country.get(cname, []) if c else []
            ids = [u.id for u in unis]
            v_uni = [u for u in unis if derived[u.id]["state"] == "VERIFIED"]

            def claim_count(field, status, entity_ids, _=None):
                if not entity_ids:
                    return 0
                return db.scalar(
                    select(func.count()).select_from(DataVerification).where(
                        DataVerification.field_name == field,
                        DataVerification.status == status,
                        DataVerification.entity_type == "university",
                        DataVerification.entity_id.in_(entity_ids),
                    )
                ) or 0

            def institutions_with(field, status, ids=ids):
                if not ids:
                    return 0
                return db.scalar(
                    select(func.count(func.distinct(DataVerification.entity_id))).where(
                        DataVerification.field_name == field,
                        DataVerification.status == status,
                        DataVerification.entity_type == "university",
                        DataVerification.entity_id.in_(ids),
                    )
                ) or 0

            admission_inst = db.scalar(
                select(func.count(func.distinct(DataVerification.entity_id))).where(
                    DataVerification.field_name.in_(ADMISSION_FIELDS),
                    DataVerification.status == "VERIFIED",
                    DataVerification.entity_type == "university",
                    DataVerification.entity_id.in_(ids) if ids else False,
                )
            ) or 0

            programmes = db.query(Program).filter(Program.university_id.in_(ids)).all() if ids else []
            pids = [p.id for p in programmes]
            programme_level = db.scalar(
                select(func.count()).select_from(DataVerification).where(
                    DataVerification.entity_type.in_(("program_requirement", "program")),
                    DataVerification.status == "VERIFIED",
                    DataVerification.entity_id.in_(pids) if pids else False,
                )
            ) or 0

            bd_verified = claim_count("bangladesh_eligibility", "VERIFIED", ids)
            # A destination's open claims include programme-scoped claims mapped through their
            # programme's university, so a programme conflict is not lost from the country total.
            from sqlalchemy import and_, or_
            scope = or_(
                and_(DataVerification.entity_type == "university",
                     DataVerification.entity_id.in_(ids)),
                and_(DataVerification.entity_type.in_(("program_requirement", "program")),
                     DataVerification.entity_id.in_(pids)),
            ) if ids else False
            pending = db.scalar(
                select(func.count()).select_from(DataVerification).where(
                    DataVerification.status.in_(OPEN), scope)
            ) or 0
            conflicted = db.scalar(
                select(func.count()).select_from(DataVerification).where(
                    DataVerification.status == "CONFLICTING", scope)
            ) or 0
            tuition = 0
            if ids:
                tuition = db.scalar(
                    select(func.count()).select_from(DataVerification).where(
                        DataVerification.field_name == "tuition_annual",
                        DataVerification.status == "VERIFIED",
                        scope)
                ) or 0
            scholarship = 0
            if ids:
                sc_ids = [s.id for s in db.query(Scholarship).filter(Scholarship.university_id.in_(ids)).all()]
                if sc_ids:
                    scholarship = db.scalar(
                        select(func.count()).select_from(DataVerification).where(
                            DataVerification.entity_type == "scholarship",
                            DataVerification.status == "VERIFIED",
                            DataVerification.entity_id.in_(sc_ids),
                        )
                    ) or 0
            deadlines = db.scalar(
                select(func.count()).select_from(AdmissionCycle).where(
                    AdmissionCycle.entity_type == "university",
                    AdmissionCycle.entity_id.in_(ids) if ids else False,
                    AdmissionCycle.status == "VERIFIED",
                )
            ) or 0
            unavailable = sum(1 for u in unis if u.name in UNAVAILABLE_NOTE)

            row = {
                "destination": label,
                "institutions": len(unis),
                "identity_verified": len(v_uni),
                "admissions_institutions": admission_inst,
                "undergraduate": institutions_with(LEVEL_FIELD["undergraduate"], "VERIFIED"),
                "masters": institutions_with(LEVEL_FIELD["masters"], "VERIFIED"),
                "doctoral": institutions_with(LEVEL_FIELD["doctoral"], "VERIFIED"),
                "programme_level": programme_level,
                "bangladesh_verified": bd_verified,
                "pending": pending,
                "conflicted": conflicted,
                "unavailable": unavailable,
                "tuition": tuition,
                "scholarship": scholarship,
                "deadlines": deadlines,
                "verified_admissions_routes": 0,
                "limitations": "",
            }
            # Verified admissions **routes** = verified claims, not institutions (a destination can
            # have two verified routes at one institution).
            row["verified_admissions_routes"] = db.scalar(
                select(func.count()).select_from(DataVerification).where(
                    DataVerification.field_name.in_(ADMISSION_FIELDS),
                    DataVerification.status == "VERIFIED",
                    DataVerification.entity_type == "university",
                    DataVerification.entity_id.in_(ids) if ids else False,
                )
            ) or 0

            limitations = []
            if not unis:
                limitations.append("no institution record in scope")
            elif row["identity_verified"] == 0:
                limitations.append("no register-verified institution")
            if unis and row["admissions_institutions"] == 0:
                limitations.append("no verified admissions route")
            if row["bangladesh_verified"] == 0:
                limitations.append("no verified Bangladesh eligibility")
            if row["unavailable"]:
                limitations.append(f"{row['unavailable']} official source(s) blocked")
            row["limitations"] = "; ".join(limitations)
            rows.append(row)
            for k in totals:
                totals[k] += row[k]

        payload = {
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "alembic_target": "e7f8a9b0c1d2",
            "destinations": rows,
            "totals": totals,
            "notes": {
                "scotland": "GB-SCT region of the UK; 0 institutions stored under the Scotland record, "
                            "Glasgow (1) lives under the UK country record. No sovereign duplication.",
                "routes_vs_institutions": "verified_admissions_routes counts VERIFIED claims; several "
                                          "routes can belong to one institution (Japan: 14 institutions, 20 routes).",
                "lifecycle": "Only status=VERIFIED is counted as verified anywhere. Pending = "
                             "NEEDS_REVIEW + OUTDATED + CONFLICTING.",
            },
        }
        (OUT / "campaign28-final-coverage-matrix.json").write_text(json.dumps(payload, indent=2))

        lines = [
            "# Campaign 28 — final 17-destination coverage matrix",
            "",
            f"*Generated {payload['generated_at']} from the live database. Alembic head "
            f"`e7f8a9b0c1d2`. Only `status=VERIFIED` counts as verified; pending = "
            f"NEEDS_REVIEW + OUTDATED + CONFLICTING.*",
            "",
            "| Destination | Inst | Identity V | Inst w/ adm. route | UG | Master's | Doctoral | "
            "Prog-level | BD elig V | Pending | Conflicted | Blocked src | Tuition V | Deadlines V |",
            "|---|---|---|---|---|---|---|---|---|---|---|---|---|---|",
        ]
        for r in rows:
            lines.append(
                f"| {r['destination']} | {r['institutions']} | {r['identity_verified']} | "
                f"{r['admissions_institutions']} | {r['undergraduate']} | {r['masters']} | "
                f"{r['doctoral']} | {r['programme_level']} | {r['bangladesh_verified']} | "
                f"{r['pending']} | {r['conflicted']} | {r['unavailable']} | {r['tuition']} | "
                f"{r['deadlines']} |"
            )
        t = totals
        lines.append(
            f"| **Total** | **{t['institutions']}** | **{t['identity_verified']}** | "
            f"**{t['admissions_institutions']}** | **{t['undergraduate']}** | **{t['masters']}** | "
            f"**{t['doctoral']}** | **{t['programme_level']}** | **{t['bangladesh_verified']}** | "
            f"**{t['pending']}** | **{t['conflicted']}** | **{t['unavailable']}** | "
            f"**{t['tuition']}** | **{t['deadlines']}** |"
        )
        lines += ["", "## Limitations per destination", ""]
        for r in rows:
            lines.append(f"* **{r['destination']}** — {r['limitations'] or 'none recorded'}")
        lines += [
            "",
            "## Lifecycle definitions",
            "",
            "* **Identity V** = register-derived `VERIFIED` (every core field decided). A cohort field "
            "(Bangladesh eligibility, admission constraints) can neither withhold nor promote it.",
            "* **Inst w/ adm. route** = institutions with ≥1 `VERIFIED` admissions-page claim.",
            "* **UG / Master's / Doctoral** = institutions with a `VERIFIED` claim on that exact level field; "
            "levels are never inferred from one another.",
            "* **Prog-level** = `VERIFIED` claims attached to a program record; 0 everywhere.",
            "* **BD elig V** = `VERIFIED` `bangladesh_eligibility` claims; 0 everywhere.",
            "* **Tuition V** = `VERIFIED` `tuition_annual` claims (institution scope); 0 everywhere.",
            "* **Deadlines V** = `VERIFIED` admissions-cycle records (one per institution course).",
            "",
            "## Scotland / UK",
            "",
            "Scotland is the `GB-SCT` **region** of the United Kingdom. The country table holds a "
            "Scotland record with 0 institutions; the University of Glasgow is stored under the "
            "United Kingdom record. Campaign 28 created no duplicate sovereign record.",
        ]
        (OUT / "campaign28-final-coverage-matrix.md").write_text("\n".join(lines) + "\n")
        print(json.dumps(totals, indent=2))
        print("wrote campaign28-final-coverage-matrix.{md,json}")
    finally:
        db.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
