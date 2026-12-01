"""Campaign 26 — what the catalogue actually holds, per destination, with honest denominators.

The point is to stop the coverage question being answered by a feeling. Every number below is counted
from this database, and the denominator is stated beside it, because "30% covered" means nothing until
it says 30% of *what*:

* ``institutions`` — records of this destination present in the catalogue;
* ``presentable`` — institutions whose derived state is VERIFIED (every registered field decided, no
  pending change, evidence still describing the stored value, no conflict);
* ``with_verified_admissions_page`` — institutions a student can actually apply through;
* ``programmes`` / ``programmes_with_verified_fee`` — the second one is the number that matters for
  "how much can we honestly say about cost";
* ``claims`` by status — the register, not the catalogue;
* ``cycles`` — approved admissions cycles, the only kind a student is shown;
* ``monitoring_sources`` — pages a scheduled job is watching.

Deliberately absent: any estimate of the *market* (how many universities exist in Germany). That
number is not in this database, so it is not in this report; the roadmap carries it as research work.

Usage:
  DATABASE_URL=... ENVIRONMENT=development python scripts/campaign26_coverage_matrix.py
        [--json PATH] [--md PATH]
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
from app.models.crm import DataVerification  # noqa: E402
from app.models.cycle import AdmissionCycle, SourceSnapshot  # noqa: E402
from app.models.education import Country, Program, University  # noqa: E402
from app.services import destinations, review  # noqa: E402

#: The seventeen destinations this campaign was scoped to. Scotland is a *region* of the United
#: Kingdom (`GB-SCT`), not a sovereign country, and is counted inside GB's row so that no institution
#: is counted twice - the same rule Campaign 24 established.
DESTINATIONS = [
    ("US", "United States"), ("GB", "United Kingdom"), ("CA", "Canada"), ("AU", "Australia"),
    ("IE", "Ireland"), ("DE", "Germany"), ("HU", "Hungary"), ("CY", "Cyprus"),
    ("SA", "Saudi Arabia"), ("NZ", "New Zealand"), ("JP", "Japan"), ("MY", "Malaysia"),
    ("KR", "South Korea"), ("ES", "Spain"), ("AE", "United Arab Emirates"), ("FI", "Finland"),
]

STATUSES = ("VERIFIED", "NEEDS_REVIEW", "UNVERIFIED", "CONFLICTING", "OUTDATED", "RETIRED")


def _claims_by_status(db, entity_ids: List[int]) -> Dict[str, int]:
    if not entity_ids:
        return {}
    rows = (db.query(DataVerification.status)
            .filter(DataVerification.entity_type == "university",
                    DataVerification.entity_id.in_(entity_ids)).all())
    counts: Dict[str, int] = {}
    for (status,) in rows:
        key = (status or "UNKNOWN").upper()
        counts[key] = counts.get(key, 0) + 1
    return counts


def destination_row(db, iso2: str, label: str) -> Dict[str, Any]:
    country = db.query(Country).filter(Country.iso2 == iso2).first()
    row: Dict[str, Any] = {"iso2": iso2, "destination": label, "country_present": bool(country)}
    if country is None:
        row.update({"institutions": 0, "presentable": 0, "with_verified_admissions_page": 0,
                    "programmes": 0, "programmes_with_verified_fee": 0, "claims": {},
                    "verified_cycles": 0, "monitoring_sources": 0,
                    "blocked_by": {}, "region_note": None})
        return row
    ids = list(destinations.universities_in(db, country))
    unis = (db.query(University).filter(University.id.in_(ids)).all() if ids else [])
    presentable = []
    admissions = 0
    blocked: Dict[str, int] = {}
    for uni in unis:
        state = review.explain_entity_state(db, "university", uni.id)
        if state["state"] == "VERIFIED":
            presentable.append(uni.id)
        else:
            blocked[state["reason"] or state["state"]] = blocked.get(
                state["reason"] or state["state"], 0) + 1
        verified_fields = {f for f in _verified_field_names(db, uni.id)}
        if {"admissions_page", "admissions_page_undergraduate", "admissions_page_graduate"} & \
                verified_fields:
            admissions += 1
    programmes = (db.query(Program).filter(Program.university_id.in_(ids)).count() if ids else 0)
    verified_fee = 0
    if ids:
        fee_claims = (db.query(DataVerification.entity_id)
                      .filter(DataVerification.entity_type == "program",
                              DataVerification.status == "VERIFIED",
                              DataVerification.field_name == "tuition_annual",
                              DataVerification.entity_id.in_(
                                  db.query(Program.id).filter(Program.university_id.in_(ids))
                                  .scalar_subquery())).all())
        verified_fee = len({entity_id for (entity_id,) in fee_claims})
    verified_cycles = (db.query(AdmissionCycle)
                       .filter(AdmissionCycle.entity_type == "university",
                               AdmissionCycle.entity_id.in_(ids),
                               AdmissionCycle.status == "VERIFIED").count() if ids else 0)
    monitored = (db.query(SourceSnapshot)
                 .filter(SourceSnapshot.entity_type == "university",
                         SourceSnapshot.entity_id.in_(ids)).count() if ids else 0)
    row.update({
        "country_present": True,
        "institutions": len(unis),
        "presentable": len(presentable),
        "with_verified_admissions_page": admissions,
        "programmes": programmes,
        "programmes_with_verified_fee": verified_fee,
        "claims": _claims_by_status(db, ids),
        "verified_cycles": verified_cycles,
        "monitoring_sources": monitored,
        "blocked_by": blocked,
        "region_note": _region_note(db, country),
    })
    return row


def _verified_field_names(db, university_id: int) -> set[str]:
    rows = (db.query(DataVerification.field_name)
            .filter(DataVerification.entity_type == "university",
                    DataVerification.entity_id == university_id,
                    DataVerification.status == "VERIFIED").all())
    return {(name or "").strip() for (name,) in rows}


def _region_note(db, country: Country) -> str | None:
    regions = (db.query(Country)
               .filter(Country.parent_country_id == country.id).all())
    if not regions:
        return None
    parts = []
    for region in regions:
        ids = list(destinations.universities_in(db, region))
        parts.append(f"{region.iso2} ({region.name}) holds {len(ids)} institution(s) counted here")
    return "; ".join(parts)


def build(db) -> Dict[str, Any]:
    rows = [destination_row(db, iso2, label) for iso2, label in DESTINATIONS]
    totals: Dict[str, int] = {}
    for row in rows:
        for key in ("institutions", "presentable", "with_verified_admissions_page",
                    "programmes", "programmes_with_verified_fee", "verified_cycles",
                    "monitoring_sources"):
            totals[key] = totals.get(key, 0) + int(row[key])
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "denominators": {
            "institutions": "university records of this destination in this database",
            "presentable": "of those, records whose derived state is VERIFIED (all registered "
                           "fields decided, no pending change, evidence matches the stored value, "
                           "no conflict)",
            "with_verified_admissions_page": "of those, records with at least one VERIFIED "
                                             "admissions page claim",
            "programmes": "programme records of this destination",
            "programmes_with_verified_fee": "programmes carrying a VERIFIED tuition claim",
            "claims": "verification-register rows of this destination, by status",
            "verified_cycles": "admissions cycles approved by a reviewer",
            "monitoring_sources": "official pages registered for scheduled monitoring",
        },
        "scope_note": ("These are catalogue numbers, not a market census: no count of the "
                       "universities that exist in each destination is stored here, so no coverage "
                       "percentage against the market is claimed."),
        "destinations": rows,
        "totals": totals,
        "scotland": ("Scotland is a region of the United Kingdom (GB-SCT), counted inside the GB "
                     "row; no institution is counted twice."),
        "not_in_scope": ["Italy"],
    }


def markdown(package: Dict[str, Any]) -> str:
    out = ["# Campaign 26 — global admissions coverage, measured", "",
           f"*Generated {package['generated_at']} from the database itself.*", "",
           package["scope_note"], "", package["scotland"], "",
           "## Matrix", "",
           "| Destination | Institutions | Presentable | Blocked by | Verified admissions page "
           "| Programmes | Programmes with verified fee | VERIFIED claims | NEEDS_REVIEW claims "
           "| Approved cycles | Monitored sources |",
           "|---|---|---|---|---|---|---|---|---|---|---|"]
    for row in package["destinations"]:
        claims = row["claims"]
        blocked = ", ".join(f"{k} ×{v}" for k, v in sorted(row.get("blocked_by", {}).items())) or "—"
        out.append(
            f"| {row['destination']} (`{row['iso2']}`) | {row['institutions']} | "
            f"{row['presentable']} | {blocked} | {row['with_verified_admissions_page']} | "
            f"{row['programmes']} | "
            f"{row['programmes_with_verified_fee']} | {claims.get('VERIFIED', 0)} | "
            f"{claims.get('NEEDS_REVIEW', 0)} | {row['verified_cycles']} | "
            f"{row['monitoring_sources']} |")
    totals = package["totals"]
    out += [f"| **Total** | **{totals.get('institutions', 0)}** | "
            f"**{totals.get('presentable', 0)}** | | "
            f"**{totals.get('with_verified_admissions_page', 0)}** | "
            f"**{totals.get('programmes', 0)}** | "
            f"**{totals.get('programmes_with_verified_fee', 0)}** | | | "
            f"**{totals.get('verified_cycles', 0)}** | "
            f"**{totals.get('monitoring_sources', 0)}** |", "", "## What each denominator means", ""]
    for key, meaning in package["denominators"].items():
        out.append(f"* **{key}** — {meaning}")
    out += ["", "## Region rows", ""]
    for row in package["destinations"]:
        if row.get("region_note"):
            out.append(f"* `{row['iso2']}` — {row['region_note']}")
    out += ["", "## Out of scope", "",
            "Italy is seeded with no institutions and is not one of the seventeen destinations; it "
            "is named here so the absence is a statement and not an oversight.", ""]
    return "\n".join(out)


def main() -> None:
    args = sys.argv[1:]
    json_path = Path(args[args.index("--json") + 1]) if "--json" in args else Path(
        "/home/user/audit-reports/campaign26-coverage-matrix.json")
    md_path = Path(args[args.index("--md") + 1]) if "--md" in args else Path(
        "/home/user/audit-reports/campaign26-coverage-matrix.md")
    db = SessionLocal()
    try:
        package = build(db)
    finally:
        db.close()
    json_path.parent.mkdir(parents=True, exist_ok=True)
    json_path.write_text(json.dumps(package, indent=2, ensure_ascii=False))
    md_path.write_text(markdown(package))
    print(f"wrote {md_path}")
    print(f"wrote {json_path}")
    totals = package["totals"]
    print(f"institutions={totals.get('institutions', 0)} presentable={totals.get('presentable', 0)} "
          f"programmes={totals.get('programmes', 0)}")


if __name__ == "__main__":
    main()
