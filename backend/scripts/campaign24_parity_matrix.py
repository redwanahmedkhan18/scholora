"""Campaign 24 — destination parity matrix, measured from the database.

Prints a JSON object and a Markdown table: for every destination row (sovereign country or region),
how much of each capability actually exists, and in what verification state. It counts what is
*usable* (a record the verification policy will let a student see) separately from what is merely
present, because a seeded row is not coverage.

Run against a disposable development database:
  DATABASE_URL=... python scripts/campaign24_parity_matrix.py [--markdown]
"""
from __future__ import annotations

import json
import os
import sys
from collections import Counter, defaultdict

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.core import verification_policy as policy  # noqa: E402
from app.core.database import SessionLocal  # noqa: E402
from app.models.crm import DataVerification  # noqa: E402
from app.models.cycle import AdmissionCycle  # noqa: E402
from app.models.education import (  # noqa: E402
    Country,
    Program,
    ProgramRequirement,
    Scholarship,
    University,
)
from app.services import destinations  # noqa: E402
from sqlalchemy import select  # noqa: E402

ADMISSION_FIELDS = ("admissions_page", "admissions_page_undergraduate", "admissions_page_graduate")


def _claims(db) -> list[DataVerification]:
    return list(db.scalars(select(DataVerification)))


def _country_of_university(db, cache: dict, university_id: int) -> int | None:
    if university_id not in cache:
        uni = db.get(University, university_id)
        cache[university_id] = uni.country_id if uni else None
    return cache[university_id]


def build(db) -> dict:
    conflicts = policy.conflicts_in(db)
    claims = _claims(db)
    uni_cache: dict[int, int | None] = {}

    by_country_claims: dict[int, Counter] = defaultdict(Counter)
    by_country_cycles: dict[int, Counter] = defaultdict(Counter)
    by_country_snaps: dict[int, int] = defaultdict(int)
    for claim in claims:
        if claim.entity_type != "university":
            continue
        country_id = _country_of_university(db, uni_cache, claim.entity_id)
        if country_id is None:
            continue
        by_country_claims[country_id][f"{claim.field_name}:{claim.status}"] += 1

    for cycle in db.scalars(select(AdmissionCycle)):
        if cycle.entity_type != "university":
            continue
        country_id = _country_of_university(db, uni_cache, cycle.entity_id)
        if country_id is not None:
            by_country_cycles[country_id][cycle.status] += 1

    from app.models.cycle import SourceSnapshot

    for snap in db.scalars(select(SourceSnapshot)):
        if snap.entity_id:
            country_id = _country_of_university(db, uni_cache, snap.entity_id)
            if country_id is not None:
                by_country_snaps[country_id] += 1

    rows = []
    for country in db.scalars(select(Country).order_by(Country.kind, Country.name)):
        scope = destinations.university_scope(db, country)
        unis = list(db.scalars(select(University).where(scope))) if scope is not None else []
        uni_ids = [u.id for u in unis]
        usable_unis = [u for u in unis if policy.evaluate_record(db, u, conflicts=conflicts).usable]

        programs = (list(db.scalars(select(Program).where(Program.university_id.in_(uni_ids))))
                    if uni_ids else [])
        usable_programs = [p for p in programs
                           if policy.evaluate_record(db, p, conflicts=conflicts).usable]
        req_ids = [p.id for p in programs]
        reqs = (list(db.scalars(select(ProgramRequirement)
                                .where(ProgramRequirement.program_id.in_(req_ids))))
                if req_ids else [])

        scholarships = (list(db.scalars(select(Scholarship)
                                        .where(Scholarship.university_id.in_(uni_ids))))
                        if uni_ids else [])

        counts = by_country_claims[country.id]
        admissions = {level: sum(counts[f"{field}:VERIFIED"] for field in ADMISSION_FIELDS
                                 if field.endswith(level) or level == "general" and field == "admissions_page")
                      for level in ("general", "undergraduate", "graduate")}
        bd = Counter()
        for key, value in counts.items():
            if key.startswith("bangladesh_eligibility"):
                bd[key.split(":", 1)[1]] += value

        rows.append({
            "destination": country.name,
            "kind": country.kind,
            "iso": country.iso_code,
            "parent": db.get(Country, country.parent_country_id).name if country.parent_country_id else None,
            "institutions": len(unis),
            "institutions_usable": len(usable_unis),
            "verified_identity_claims": counts["official_name:VERIFIED"] + counts["website:VERIFIED"],
            "verified_campus_claims": counts["campus_address:VERIFIED"],
            "admissions_verified": admissions,
            "admissions_pending_review": sum(
                counts[f"{f}:NEEDS_REVIEW"] for f in ADMISSION_FIELDS),
            "programs": len(programs),
            "programs_usable": len(usable_programs),
            "requirements": len(reqs),
            "scholarships": len(scholarships),
            "bangladesh_claims": dict(bd),
            "cycles_verified": by_country_cycles[country.id]["VERIFIED"],
            "cycles_candidates": by_country_cycles[country.id]["CANDIDATE"],
            "monitored_sources": by_country_snaps[country.id],
            "tuition_claims": counts["tuition_annual:VERIFIED"] + counts["tuition_annual:NEEDS_REVIEW"],
        })
    return {
        "destinations": rows,
        "totals": {
            "destinations": len(rows),
            "institutions": sum(r["institutions"] for r in rows),
            "institutions_usable": sum(r["institutions_usable"] for r in rows),
            "programs": sum(r["programs"] for r in rows),
            "programs_usable": sum(r["programs_usable"] for r in rows),
            "cycles_verified": sum(r["cycles_verified"] for r in rows),
            "cycles_candidates": sum(r["cycles_candidates"] for r in rows),
        },
    }


def markdown(matrix: dict) -> str:
    head = ("| Destination | Kind | Institutions (usable) | Identity claims | Admissions (G/UG/PG) | "
            "Programmes (usable) | Bangladesh claims | Cycles (v/c) | Monitored |")
    sep = "|---|---|---|---|---|---|---|---|---|"
    lines = [head, sep]
    for r in matrix["destinations"]:
        a = r["admissions_verified"]
        lines.append(
            f"| {r['destination']} | {r['kind'].title()} | {r['institutions']} ({r['institutions_usable']}) | "
            f"{r['verified_identity_claims']} | {a['general']}/{a['undergraduate']}/{a['graduate']} | "
            f"{r['programs']} ({r['programs_usable']}) | "
            f"{sum(r['bangladesh_claims'].values())} | {r['cycles_verified']}/{r['cycles_candidates']} | "
            f"{r['monitored_sources']} |")
    return "\n".join(lines)


if __name__ == "__main__":
    session = SessionLocal()
    try:
        data = build(session)
    finally:
        session.close()
    if "--markdown" in sys.argv:
        print(markdown(data))
    else:
        print(json.dumps(data, indent=2, default=str))
