"""Campaign 22 — explicit master's/doctoral scope evidence for the three graduate pages.

No new URL is created for a level that one page already covers: the campaign rules forbid duplicate
source claims. What was missing is a *recorded classification* that each graduate page's own text
covers both master's and doctoral admissions, so that a scope question can be answered from evidence
rather than from a label the code invented.

Page text relied on (read in Campaigns 18/21/22):
  * Nagoya   en.nagoya-u.ac.jp/admissions/graduate/      "Master's programs / Doctoral programs"
  * Hokkaido global.hokudai.ac.jp/.../graduate-admissions-overview/  "master's, doctoral, or
             professional degree student"
  * TUS      2027 Application Guidebook ... "Graduate School Master's/Doctoral Course"; the
             university's graduate apply page repeats "Master's / Doctoral Course Applicants".
"""
from __future__ import annotations

import os
import sys
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.core.database import SessionLocal  # noqa: E402
from app.models.crm import DataVerification  # noqa: E402
from app.models.education import University  # noqa: E402

NOW = datetime.now(timezone.utc).replace(tzinfo=None)
REVIEWER = "reviewer@scholara.test"
TIER1 = "TIER_1_OFFICIAL_UNIVERSITY"
SCOPE = "SHARED_MASTERS_DOCTORAL"

CLAIMS = {
    "nagoya-university": ("https://en.nagoya-u.ac.jp/admissions/graduate/", "2027 cycle listed"),
    "hokkaido-university": (
        "https://www.global.hokudai.ac.jp/admissions/graduate-admissions-overview/", "current"),
    "tokyo-university-of-science": (
        "https://www.tus.ac.jp/en/admissions/graduate/pdf/2027_en_gaikoku.pdf", "2027 edition"),
}


def main() -> None:
    db = SessionLocal()
    try:
        for slug, (url, cycle) in CLAIMS.items():
            uni = db.query(University).filter(University.slug == slug).first()
            if uni is None:
                print(f"missing {slug}")
                continue
            exists = (db.query(DataVerification)
                      .filter(DataVerification.entity_type == "university",
                              DataVerification.entity_id == uni.id,
                              DataVerification.field_name == "admissions_scope_graduate",
                              DataVerification.source_url == url)
                      .first())
            if exists:
                print(f"{uni.id:>3} {uni.name} | scope row present ({cycle}) | no change")
                continue
            db.add(DataVerification(
                entity_type="university", entity_id=uni.id,
                field_name="admissions_scope_graduate", field_value=SCOPE, source_url=url,
                source_type=TIER1, retrieved_at=NOW, verified_at=NOW, verified_by=REVIEWER,
                status="VERIFIED",
            ))
            print(f"{uni.id:>3} {uni.name} | scope={SCOPE} ({cycle}) | +1 row")
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


if __name__ == "__main__":
    main()
