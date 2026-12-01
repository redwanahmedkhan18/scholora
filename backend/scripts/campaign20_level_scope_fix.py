"""Campaign 20 — correct two admissions-page scopes mislabelled as "general".

Campaign 17 recorded Waseda's and Tohoku's admissions pages under `admissions_page` (general) even
though the pages themselves are level-specific:

  * Waseda  `waseda.jp/inst/admission/en/undergraduate/english` — English-based *undergraduate*
    programmes (International Admissions Office). Mislabel made a general page look available.
  * Tohoku  `tohoku.ac.jp/en/admissions/admission_graduate.html` — *Graduate* Admission.

Reclassifying (not re-verifying): the source URL, timestamp and reviewer are unchanged; only the
scope the page was verified for is corrected. A student asking for undergraduate admissions at
Tohoku must not be handed the graduate page labelled "general".

Idempotent: rerunning finds nothing to change.
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.core.database import SessionLocal  # noqa: E402
from app.models.crm import DataVerification  # noqa: E402
from app.models.education import University  # noqa: E402

FIXES = {
    "waseda-university": ("admissions_page_undergraduate",
                          "https://www.waseda.jp/inst/admission/en/undergraduate/english"),
    "tohoku-university": ("admissions_page_graduate",
                          "https://www.tohoku.ac.jp/en/admissions/admission_graduate.html"),
}


def main() -> None:
    db = SessionLocal()
    try:
        for slug, (target_field, url) in FIXES.items():
            uni = db.query(University).filter(University.slug == slug).first()
            if uni is None:
                print(f"missing {slug}")
                continue
            rows = (db.query(DataVerification)
                    .filter(DataVerification.entity_type == "university",
                            DataVerification.entity_id == uni.id,
                            DataVerification.field_name == "admissions_page",
                            DataVerification.source_url == url).all())
            exists = (db.query(DataVerification)
                      .filter(DataVerification.entity_type == "university",
                              DataVerification.entity_id == uni.id,
                              DataVerification.field_name == target_field,
                              DataVerification.source_url == url).first())
            for r in rows:
                r.field_name = target_field
            print(f"{uni.id:>3} {uni.name} | reclassified {len(rows)} row(s) -> {target_field}"
                  f"{' (duplicate already present)' if exists else ''}")
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


if __name__ == "__main__":
    main()
