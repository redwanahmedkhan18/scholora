"""Campaign 27 — register the Debrecen study-gap rule as a *claim awaiting review*, not a verdict.

Campaign 25B found this rule and deliberately left it out of the register: none of the four
`bangladesh_eligibility` outcomes can hold "at most two years for foundation/undergraduate entry, four
for graduate entry" without saying something false. Campaign 27 gave the rule a home
(`admission_constraints`), so it can now be recorded with its own evidence and its own decision.

What this script does, in order:

1. re-fetches the institution's own page (robots.txt first, own domain only);
2. looks for the exact sentences it is about to record, and refuses to write anything if they are not
   there - a rule that has changed is not the rule in this file;
3. registers one `DataVerification` claim (`admission_constraints`) as **NEEDS_REVIEW**, with the
   institution's own wording as the evidence value;
4. registers the structured rows that point at that claim, so the reader can answer with a number.

It never approves, never stamps a reviewer, and is idempotent: running it twice writes nothing new.
A reviewer decides with `POST /admin/verification/{claim_id}/resolve`, and until then the constraint is
invisible to students - which is exactly what `app/services/constraints.py` enforces.

Usage:
  DATABASE_URL=... ENVIRONMENT=development python scripts/campaign27_constraints_register.py [--dry-run]
"""
from __future__ import annotations

import os
import sys
from datetime import datetime, timezone
from typing import Any, Dict, List
from urllib.parse import urlparse

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.core.database import SessionLocal  # noqa: E402
from app.models.crm import AdmissionConstraint, DataVerification  # noqa: E402
from app.models.education import University  # noqa: E402
from app.services import monitor  # noqa: E402

SLUG = "university-of-debrecen"
SOURCE = "https://edu.unideb.hu/p/application-and-admission"
TIER1 = "TIER_1_OFFICIAL_UNIVERSITY"

#: The sentences the rows below are extracted from. Every one must appear on the live page, or nothing
#: is written: this is the guard against recording a rule the institution has since changed.
REQUIRED_PHRASES = (
    "citizens of bangladesh",
    "study gap",
    "foundation and undergraduate programs: max. 2 years",
    "graduate programs: max. 4 years",
)

OFFICIAL_LABEL = ("In order to eliminate the administrative difficulties experienced by the University "
                  "in relation to citizens of Bangladesh, Pakistan, Syria, Afghanistan, Burma and "
                  "Yemen, the following study gap rule shall apply, for all study fields: Foundation "
                  "and undergraduate programs: max. 2 years; Graduate programs: max. 4 years")

ROWS: List[Dict[str, Any]] = [
    {"constraint_kind": "STUDY_GAP_MAX_YEARS", "admissions_level": "undergraduate", "value_int": 2,
     "value_text": "foundation and undergraduate programmes",
     "official_label": "Foundation and undergraduate programs: max. 2 years"},
    {"constraint_kind": "STUDY_GAP_MAX_YEARS", "admissions_level": "graduate", "value_int": 4,
     "value_text": "graduate programmes",
     "official_label": "Graduate programs: max. 4 years"},
]


def _flat(text: str) -> str:
    return " ".join((text or "").replace("\xa0", " ").split())


def fetch_source() -> str:
    if not monitor.robots_allowed(SOURCE):
        raise SystemExit("robots.txt disallows automated retrieval of the source")
    page = monitor.fetch(SOURCE)
    if not page.get("status") or int(page["status"]) >= 400:
        raise SystemExit(f"source did not answer usefully: HTTP {page.get('status')}")
    host = (urlparse(page.get("final_url") or SOURCE).hostname or "").lower()
    if not (host == "unideb.hu" or host.endswith(".unideb.hu")):
        raise SystemExit(f"source redirected off the institution's domain ({host})")
    return _flat(page.get("text") or "")


def register(db, *, dry_run: bool) -> Dict[str, Any]:
    uni = db.query(University).filter(University.slug == SLUG).first()
    if uni is None:
        raise SystemExit(f"no institution with slug {SLUG} in this database")
    text = fetch_source().lower()
    missing = [phrase for phrase in REQUIRED_PHRASES if phrase not in text]
    if missing:
        raise SystemExit(f"the page no longer states: {missing}; nothing was written")

    existing = (db.query(DataVerification)
                .filter(DataVerification.entity_type == "university",
                        DataVerification.entity_id == uni.id,
                        DataVerification.field_name == "admission_constraints",
                        DataVerification.source_url == SOURCE).first())
    created = 0
    if existing is None:
        claim = DataVerification(
            entity_type="university", entity_id=uni.id, field_name="admission_constraints",
            field_value=OFFICIAL_LABEL, source_url=SOURCE, source_type=TIER1,
            retrieved_at=datetime.now(timezone.utc), verified_at=None, verified_by=None,
            status="NEEDS_REVIEW")
        if not dry_run:
            db.add(claim)
            db.flush()
        created += 1
    else:
        claim = existing

    made_rows = 0
    for spec in ROWS:
        present = (db.query(AdmissionConstraint)
                   .filter(AdmissionConstraint.entity_type == "university",
                           AdmissionConstraint.entity_id == uni.id,
                           AdmissionConstraint.constraint_kind == spec["constraint_kind"],
                           AdmissionConstraint.admissions_level == spec["admissions_level"],
                           AdmissionConstraint.nationality_iso2 == "BD").count())
        if present:
            continue
        made_rows += 1
        if dry_run:
            continue
        db.add(AdmissionConstraint(
            verification_id=claim.id if getattr(claim, "id", None) else None,
            entity_type="university", entity_id=uni.id, nationality_iso2="BD",
            constraint_kind=spec["constraint_kind"], admissions_level=spec["admissions_level"],
            value_int=spec["value_int"], value_text=spec["value_text"],
            official_label=spec["official_label"], evidence_excerpt=OFFICIAL_LABEL,
            source_url=SOURCE, source_type=TIER1, retrieved_at=datetime.now(timezone.utc)))
    if not dry_run:
        db.commit()
    return {"institution": uni.slug, "claim_created": created, "rows_created": made_rows,
            "claim_id": getattr(claim, "id", None), "dry_run": dry_run,
            "status": "NEEDS_REVIEW"}


def main() -> None:
    dry_run = "--dry-run" in sys.argv[1:]
    db = SessionLocal()
    try:
        result = register(db, dry_run=dry_run)
    finally:
        db.close()
    print(result)
    print("A reviewer decides with POST /admin/verification/{claim_id}/resolve; until then the "
          "constraint is invisible to students.")


if __name__ == "__main__":
    main()
