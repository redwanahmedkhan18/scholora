"""Campaign 27 — the coverage matrix, counted from the register with its denominators stated.

Every number is read from this database at one moment, and every number is defined here rather than in
a footnote. The distinctions the matrix refuses to blur:

* a **record** is not an **institution**, and an **institution** is not an **institution a student can
  use**: a catalogue row exists, an identity-register is complete, and an admissions route is verified
  are three different milestones, reported separately;
* a **source page** is not a **claim**: the research register counts pages that answered, this file
  counts claims a reviewer approved;
* a **claim** is not a **student-facing answer**: `verified_answers` counts admissions routes a student
  can actually follow (one per institution per level), which is the smallest unit of usefulness;
* **aliases are not institutions**: nothing here counts a former name as an extra university.

Usage:
  DATABASE_URL=... ENVIRONMENT=development python scripts/campaign27_coverage_matrix.py
        [--json PATH] [--md PATH] [--research PATH]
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
from app.models.crm import AdmissionConstraint, DataVerification  # noqa: E402
from app.models.cycle import AdmissionCycle  # noqa: E402
from app.models.education import Country, Program, Scholarship, University  # noqa: E402
from app.services import admissions, destinations, review  # noqa: E402

DESTINATIONS = ["US", "GB", "CA", "AU", "IE", "DE", "HU", "CY", "SA", "NZ", "JP", "MY", "KR", "ES",
                "AE", "FI"]

LEVEL_FIELDS = {
    "undergraduate": "admissions_page_undergraduate",
    "graduate": "admissions_page_graduate",
    "doctoral": "admissions_page_doctoral",
}
ADMISSIONS_FIELDS = ("admissions_page",) + tuple(LEVEL_FIELDS.values())
ENGLISH_FIELDS = ("ielts_overall", "ielts_min_component", "toefl_ibt", "pte_academic",
                  "duolingo_english_test", "english_requirement")
TUITION_FIELDS = ("tuition_annual", "tuition_total", "application_fee")

#: The numeric columns of a destination row, in the order the matrix prints them. The totals row and
#: the table share this list so a column can never appear in one and be silently zero in the other.
METRIC_KEYS = (
    "institutions", "identity_verified", "with_verified_admissions_page", "undergraduate",
    "graduate", "doctoral", "programme_level", "bangladesh_verified", "bangladesh_conditions",
    "english_verified", "tuition_verified", "scholarship_verified", "cycles_verified",
    "verified_answers", "pending_reviews", "unavailable_sources",
)

DENOMINATORS = {
    "institutions": "university records of this destination in this catalogue (aliases excluded)",
    "identity_verified": "institutions whose register-derived state is VERIFIED: every core field "
                         "decided, no pending change, evidence still describes the stored value, no "
                         "conflict. Cohort-conditional fields (Bangladesh eligibility, published "
                         "conditions) are derived separately and do not count here.",
    "with_verified_admissions_page": "institutions holding at least one VERIFIED admissions-page "
                                     "claim at any level",
    "undergraduate / graduate / doctoral": "institutions holding a VERIFIED admissions-page claim for "
                                           "that level. A general or international admissions page is "
                                           "never counted as an undergraduate, master's or doctoral "
                                           "route.",
    "programme_level": "programme records carrying at least one VERIFIED programme-scoped claim "
                       "(tuition, requirement, intake or eligibility). Institution-level claims are "
                       "never counted here.",
    "bangladesh_verified": "institutions holding a VERIFIED Bangladesh-specific eligibility claim. "
                           "Generic international admissions never counts.",
    "bangladesh_conditions": "approved nationality-scoped conditions (e.g. a study-gap maximum) "
                             "recorded for Bangladeshi applicants",
    "english_verified": "VERIFIED English-language requirement claims (institution or programme "
                        "scope)",
    "tuition_verified": "VERIFIED fee claims on programmes or institutions",
    "scholarship_verified": "VERIFIED scholarship claims",
    "cycles_verified": "admissions cycles a reviewer approved",
    "verified_answers": "admissions routes a student can currently follow: one per institution per "
                        "verified level (this is the smallest unit of usefulness, and the number that "
                        "answers 'how much can a student use here?')",
    "pending_reviews": "register rows awaiting a human decision, plus cycle candidates",
    "unavailable_sources": "official pages the research attempt could not read (robots refusal, HTTP "
                           "error, unreachable), counted from the research register",
}


def _claims(db, entity_type: str, ids: List[int], *, fields=None, status="VERIFIED"):
    if not ids:
        return {}
    query = (db.query(DataVerification)
             .filter(DataVerification.entity_type == entity_type,
                     DataVerification.entity_id.in_(ids),
                     DataVerification.status == status))
    if fields is not None:
        query = query.filter(DataVerification.field_name.in_(list(fields)))
    return {(row.entity_id, row.field_name): row for row in query.all()}


def _research_stats(research_path: Path) -> Dict[str, Dict[str, int]]:
    """Unavailable pages per destination, from the research register (if it exists)."""
    stats: Dict[str, Dict[str, int]] = {}
    if not research_path.exists():
        return stats
    try:
        package = json.loads(research_path.read_text())
    except Exception:                                            # noqa: BLE001
        return stats
    for dest in package.get("destinations", []):
        code = dest.get("destination")
        # One count per institution whose own site could not be read, plus one per *level attempt*
        # that was refused by robots.txt or could not be reached at all. A 404 on a conventional path
        # guess is not an unavailable source: nothing was promised there.
        unavailable = 0
        for inst in dest.get("institutions", []):
            home = inst.get("homepage") or {}
            # A homepage that answered 403 or could not be reached is an unavailable source: the
            # institution's own site refused us, which is a fact about coverage, not a 404 on a guess.
            if home.get("error") or (home.get("status") and int(home["status"]) >= 400):
                unavailable += 1
            for level_row in (inst.get("levels") or {}).values():
                for attempt in level_row.get("attempts", []):
                    error = str(attempt.get("error") or "")
                    if "robots" in error or (error and not attempt.get("status")):
                        unavailable += 1
        stats[code] = {"unavailable_sources": unavailable}
    return stats


def destination_row(db, country: Country, research: Dict[str, int]) -> Dict[str, Any]:
    ids = list(destinations.universities_in(db, country))
    unis = db.query(University).filter(University.id.in_(ids)).all() if ids else []
    rows = {"institutions": len(unis), "identity_verified": 0, "with_verified_admissions_page": 0,
            "undergraduate": 0, "graduate": 0, "doctoral": 0, "programme_level": 0,
            "bangladesh_verified": 0, "bangladesh_conditions": 0, "english_verified": 0,
            "tuition_verified": 0, "scholarship_verified": 0, "cycles_verified": 0,
            "verified_answers": 0, "pending_reviews": 0,
            "unavailable_sources": int(research.get("unavailable_sources", 0))}
    if not ids:
        return rows
    verified = _claims(db, "university", ids)
    for uni in unis:
        if review.explain_entity_state(db, "university", uni.id)["state"] == "VERIFIED":
            rows["identity_verified"] += 1
        present = {(field) for (entity_id, field), _row in verified.items() if entity_id == uni.id}
        if present & set(ADMISSIONS_FIELDS):
            rows["with_verified_admissions_page"] += 1
        for level, field in LEVEL_FIELDS.items():
            if field in present:
                rows[level] += 1
        if "bangladesh_eligibility" in present:
            rows["bangladesh_verified"] += 1
        rows["english_verified"] += len(present & set(ENGLISH_FIELDS))
        rows["tuition_verified"] += len(present & set(TUITION_FIELDS))
        rows["verified_answers"] += len(admissions.admissions_links(db, uni.id))

    programme_ids = [p.id for p in db.query(Program).filter(Program.university_id.in_(ids)).all()]
    programme_claims = _claims(db, "program", programme_ids)
    rows["programme_level"] = len({entity_id for (entity_id, _f) in programme_claims})
    rows["tuition_verified"] += len({entity_id for (entity_id, field) in programme_claims
                                     if field in TUITION_FIELDS})
    english_programme = {(entity_id, field) for (entity_id, field) in programme_claims
                         if field in ENGLISH_FIELDS}
    rows["english_verified"] += len(english_programme)
    scholarship_ids = [s.id for s in db.query(Scholarship)
                       .filter(Scholarship.country_id == country.id).all()]
    rows["scholarship_verified"] = len(_claims(db, "scholarship", scholarship_ids))

    rows["cycles_verified"] = (db.query(AdmissionCycle)
                               .filter(AdmissionCycle.entity_type == "university",
                                       AdmissionCycle.entity_id.in_(ids),
                                       AdmissionCycle.status == "VERIFIED").count())
    rows["bangladesh_conditions"] = (db.query(AdmissionConstraint)
                                     .filter(AdmissionConstraint.entity_type == "university",
                                             AdmissionConstraint.entity_id.in_(ids),
                                             AdmissionConstraint.nationality_iso2 == "BD")
                                     .join(DataVerification,
                                           AdmissionConstraint.verification_id == DataVerification.id)
                                     .filter(DataVerification.status == "VERIFIED").count())
    # Counted per entity type on purpose: a single `entity_id IN (universities + programmes)` filter
    # matches a *programme* claim whose id coincides with a university id, which inflated the total by
    # ~80% in the first run of this matrix. An id is only unique within its own table.
    pending = 0
    if ids:
        pending += (db.query(DataVerification)
                    .filter(DataVerification.entity_type == "university",
                            DataVerification.entity_id.in_(ids),
                            DataVerification.status == "NEEDS_REVIEW").count())
    if programme_ids:
        pending += (db.query(DataVerification)
                    .filter(DataVerification.entity_type == "program",
                            DataVerification.entity_id.in_(programme_ids),
                            DataVerification.status == "NEEDS_REVIEW").count())
    pending_cycles = (db.query(AdmissionCycle)
                      .filter(AdmissionCycle.entity_type == "university",
                              AdmissionCycle.entity_id.in_(ids),
                              AdmissionCycle.status == "CANDIDATE").count())
    rows["pending_reviews"] = pending + pending_cycles
    return rows


def build(db, research_path: Path) -> Dict[str, Any]:
    research = _research_stats(research_path)
    countries = {c.iso2: c for c in db.query(Country).all()}
    rows: List[Dict[str, Any]] = []
    for iso2 in DESTINATIONS:
        country = countries.get(iso2)
        if country is None:
            rows.append({"iso2": iso2, "country": None,
                         "note": "no country row in this database",
                         **{key: 0 for key in DENOMINATORS if key != "institutions"}})
            continue
        rows.append({"iso2": iso2, "country": country.name,
                     **destination_row(db, country, research.get(iso2, {}))})
    totals: Dict[str, int] = {}
    for row in rows:
        # Every numeric metric a row carries, not only the keys in ``DENOMINATORS``: that dict labels
        # the combined "undergraduate / graduate / doctoral" column in words, so a loop over its keys
        # silently summed none of the three and printed a total of 0 beside Japanese rows 4/3/0
        # (Campaign 28, WT2 finding W2).
        for key, value in row.items():
            if isinstance(value, bool) or not isinstance(value, int):
                continue
            totals[key] = totals.get(key, 0) + int(value)
    scotland = countries.get("GB-SCT") or next(
        (c for c in countries.values() if (c.iso_code or "").upper() == "GB-SCT"), None)
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "denominators": DENOMINATORS,
        "destinations": rows,
        "totals": totals,
        "scotland": {
            "present": bool(scotland),
            "institutions": len(destinations.universities_in(db, scotland)) if scotland else 0,
            "note": "Scotland is the GB-SCT region of the United Kingdom. Its institutions are "
                    "counted inside the GB row and never as a separate country.",
        },
        "scope_note": ("These are catalogue and register counts, not a market census: the number of "
                       "universities that exist in each destination is not stored here, so no "
                       "percentage against the market is claimed."),
    }


def markdown(package: Dict[str, Any]) -> str:
    out = ["# Campaign 27 — global admissions coverage matrix", "",
           f"*Generated {package['generated_at']} from the register.*", "",
           package["scope_note"], "",
           f"*Scotland: `GB-SCT` region present = {package['scotland']['present']}, "
           f"{package['scotland']['institutions']} institution(s) counted inside GB.*", "",
           "## Matrix", "",
           "| Destination | Institutions | Identity verified | Any verified admissions page | UG | "
           "Master's | Doctoral | Programme-level | Bangladesh verified | BD conditions | English "
           "verified | Tuition verified | Scholarships verified | Cycles verified | Verified answers | "
           "Pending reviews | Unavailable sources |",
           "|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|"]
    for row in package["destinations"]:
        out.append(
            f"| {row.get('country') or row['iso2']} (`{row['iso2']}`) | {row['institutions']} | "
            f"{row['identity_verified']} | {row['with_verified_admissions_page']} | "
            f"{row['undergraduate']} | {row['graduate']} | {row['doctoral']} | "
            f"{row['programme_level']} | {row['bangladesh_verified']} | "
            f"{row['bangladesh_conditions']} | {row['english_verified']} | "
            f"{row['tuition_verified']} | {row['scholarship_verified']} | "
            f"{row['cycles_verified']} | {row['verified_answers']} | {row['pending_reviews']} | "
            f"{row['unavailable_sources']} |")
    totals = package["totals"]
    out.append("| **Total** | " + " | ".join(
        f"**{totals.get(key, 0)}**" for key in METRIC_KEYS) + " |")
    out += ["", "## What each column counts (the denominators)", ""]
    for key, meaning in package["denominators"].items():
        out.append(f"* **{key}** — {meaning}")
    out.append("")
    return "\n".join(out)


def main() -> None:
    args = sys.argv[1:]
    json_path = Path(args[args.index("--json") + 1]) if "--json" in args else Path(
        "/home/user/audit-reports/campaign27-coverage-matrix.json")
    md_path = Path(args[args.index("--md") + 1]) if "--md" in args else Path(
        "/home/user/audit-reports/campaign27-coverage-matrix.md")
    research_path = Path(args[args.index("--research") + 1]) if "--research" in args else Path(
        "/home/user/audit-reports/campaign27-global-research-register.json")
    db = SessionLocal()
    try:
        package = build(db, research_path)
    finally:
        db.close()
    json_path.parent.mkdir(parents=True, exist_ok=True)
    json_path.write_text(json.dumps(package, indent=2, ensure_ascii=False))
    md_path.write_text(markdown(package))
    print(f"wrote {md_path}")
    print(f"wrote {json_path}")
    totals = package["totals"]
    print("totals:", {key: totals.get(key, 0) for key in
                      ("institutions", "identity_verified", "verified_answers", "pending_reviews")})


if __name__ == "__main__":
    main()
