"""Campaign 18 — verified international admissions pages for Nagoya and Hokkaido.

Six pages, each read on the institution's own domain during this campaign. Nothing is inferred:

  * Nagoya's three pages are all under `en.nagoya-u.ac.jp`, the university's English site.
    The G30 portal (`admissions.g30.nagoya-u.ac.jp`) was seen but is not recorded: it is one
    programme's admissions site, not the institution's admissions landing page.
  * Hokkaido's three pages are under `global.hokudai.ac.jp`, its official international site.
  * The graduate pages are recorded at graduate level only. Hokkaido's covers master's, doctoral
    and professional degrees (and says research students are screened separately); Nagoya's
    distinguishes master's and doctoral programmes. Neither is presented as undergraduate.

Only two fields change: `international_website` on each record (currently empty) and one
`data_verifications` row per verified page. Nothing else is touched, and an existing VERIFIED value
is never overwritten.

Idempotent by construction: rows are deduped on (entity, field, source URL), so reruns add nothing.

Run against a disposable development database:
  DATABASE_URL=postgresql+psycopg://postgres:drillpw@127.0.0.1:5435/scholara_restore \
      ENVIRONMENT=development python scripts/campaign18_admissions_import.py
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

PAGES: dict[str, dict] = {
    "nagoya-university": {
        "institution": "Nagoya University",
        "landing": ("https://en.nagoya-u.ac.jp/admissions/", "Admissions | Nagoya University"),
        "pages": [
            ("admissions_page", "https://en.nagoya-u.ac.jp/admissions/",
             "Admissions | Nagoya University", "landing: undergraduate and graduate pathways"),
            ("admissions_page_undergraduate", "https://en.nagoya-u.ac.jp/admissions/undergraduate/",
             "Undergraduate programs | Admissions | Nagoya University",
             "undergraduate: G30 English-taught and Japanese-taught pathways"),
            ("admissions_page_graduate", "https://en.nagoya-u.ac.jp/admissions/graduate/",
             "Graduate programs | Admissions | Nagoya University",
             "graduate: master's and doctoral programmes"),
        ],
    },
    "hokkaido-university": {
        "institution": "Hokkaido University",
        "landing": ("https://www.global.hokudai.ac.jp/admissions/", "Admissions – Hokkaido University"),
        "pages": [
            ("admissions_page", "https://www.global.hokudai.ac.jp/admissions/",
             "Admissions – Hokkaido University", "landing: undergraduate and graduate pathways"),
            ("admissions_page_undergraduate",
             "https://www.global.hokudai.ac.jp/admissions/undergraduate-admissions-overview/",
             "Undergraduate Admissions Overview – Hokkaido University",
             "undergraduate: MJSP and ISP in English, Japanese-taught programmes, "
             "international qualification-based admission guidelines"),
            ("admissions_page_graduate",
             "https://www.global.hokudai.ac.jp/admissions/graduate-admissions-overview/",
             "Graduate Admissions Overview – Hokkaido University",
             "graduate: master's, doctoral and professional degrees"),
        ],
    },
}


def main() -> None:
    db = SessionLocal()
    try:
        for slug, spec in PAGES.items():
            uni = db.query(University).filter(University.slug == slug).first()
            if uni is None:
                print(f"missing {spec['institution']} ({slug}) — nothing written")
                continue

            changed = []
            if not uni.international_website:
                uni.international_website = spec["landing"][0]
                changed.append("international_website")

            added = 0
            for field, url, _title, _scope in spec["pages"]:
                exists = (db.query(DataVerification)
                          .filter(DataVerification.entity_type == "university",
                                  DataVerification.entity_id == uni.id,
                                  DataVerification.field_name == field,
                                  DataVerification.source_url == url)
                          .first())
                if exists:
                    continue
                db.add(DataVerification(
                    entity_type="university", entity_id=uni.id, field_name=field,
                    field_value=url, source_url=url, source_type=TIER1,
                    retrieved_at=NOW, verified_at=NOW, verified_by=REVIEWER, status="VERIFIED",
                ))
                added += 1
            print(f"{uni.id:>3} {uni.name} | fields={changed or 'none'} | evidence+={added}")
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


if __name__ == "__main__":
    main()
