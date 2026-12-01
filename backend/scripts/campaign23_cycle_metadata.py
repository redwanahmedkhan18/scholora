"""Campaign 23 — record the cycles that the official sources actually state.

Only three sources publish an explicit cycle in their own official title/text, and only those are
recorded. Nagoya, Hokkaido and every other admissions page stays UNDETERMINED rather than being handed
the current year.

  Kyoto       "ADMISSIONS GUIDE for INTERNATIONAL APPLICANTS 2026-2027"  -> 2026-2027
  TUS         "2027 Application Guidebook for International Students"   -> 2027
  Hiroshima   "Admission Information for International Students 2026-2027" -> 2026-2027

Lifecycle is left UNDETERMINED: none of these pages state application dates, and an academic-year label
is not an application window.
"""
from __future__ import annotations

import os
import sys
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.core.database import SessionLocal  # noqa: E402
from app.models.crm import DataVerification  # noqa: E402
from app.models.cycle import META_VERIFIED, AdmissionCycle  # noqa: E402
from app.services import cycles  # noqa: E402

NOW = datetime.now(timezone.utc).replace(tzinfo=None)
REVIEWER = "reviewer@scholara.test"

CLAIMS = [
    ("kyoto-university", "admissions_page", "2026-2027"),
    ("hiroshima-university", "admissions_page", "2026-2027"),
    ("tokyo-university-of-science", "admissions_page_graduate", "2027"),
]


def main() -> None:
    db = SessionLocal()
    try:
        for slug, field, label in CLAIMS:
            from app.models.education import University

            uni = db.query(University).filter(University.slug == slug).first()
            if uni is None:
                print(f"missing {slug}")
                continue
            dv = (db.query(DataVerification)
                  .filter(DataVerification.entity_type == "university",
                          DataVerification.entity_id == uni.id,
                          DataVerification.field_name == field)
                  .first())
            if dv is None:
                print(f"{uni.name}: no verified {field} claim — cycle not recorded")
                continue
            exists = (db.query(AdmissionCycle)
                      .filter(AdmissionCycle.verification_id == dv.id,
                              AdmissionCycle.official_label == label)
                      .first())
            if exists:
                print(f"{uni.id:>3} {uni.name} | cycle {label} present | no change")
                continue
            reading = cycles.normalize_label(label)
            db.add(AdmissionCycle(
                verification_id=dv.id, entity_type="university", entity_id=uni.id,
                field_name=field, official_label=label, normalized=reading["normalized"],
                cycle_format=reading["format"], start_year=reading["start_year"],
                end_year=reading["end_year"], lifecycle=cycles.lifecycle_from_dates(),
                status=META_VERIFIED, evidence_excerpt=dv.source_url, source_url=dv.source_url,
                reviewed_by=REVIEWER, reviewed_at=NOW,
            ))
            print(f"{uni.id:>3} {uni.name} | cycle {label} ({reading['format']}) | +1 row")
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


if __name__ == "__main__":
    main()
