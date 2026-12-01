"""Campaign 21 — verified admissions pages for the six institutions that had none.

Each page below was read on the institution's own (or institution-run admissions) domain during this
campaign. Coverage is deliberately uneven: it reflects what the universities actually publish.

  * UTokyo  — one admissions hub on `adm.u-tokyo.ac.jp` that links undergraduate and graduate
    admissions. Recorded as GENERAL; no separate UG/GR URL was verified, so none is invented.
  * Kyoto   — the official "Admissions Guide for International Applicants 2026-2027" publication
    (faculties + graduate schools). GENERAL.
  * Osaka   — the international-student admissions hub (GENERAL) plus the international
    undergraduate page that hub links (UNDERGRADUATE). Graduate admissions are decided per graduate
    school, so no university-wide graduate page is claimed.
  * Hiroshima — the international admissions guide, explicitly "regardless of the fields or levels".
    GENERAL.
  * TUS     — an international undergraduate application page (UNDERGRADUATE) and the 2027
    international application guidebook for master's and doctoral courses (GRADUATE — a single page
    covering both, per its own title). No verified general landing, so none recorded.
  * Science Tokyo — the university's admissions portal, which carries both bachelor's and graduate
    programme announcements. GENERAL. The GSEP programme page is programme-specific and is excluded
    by the same rule that excluded Nagoya's G30 site in Campaign 18.

Idempotent: one row per (institution, field, URL); reruns change nothing.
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

RESEARCH: dict[str, list[tuple[str, str]]] = {
    "the-university-of-tokyo": [
        ("admissions_page", "https://welcome.adm.u-tokyo.ac.jp/admissions"),
    ],
    "kyoto-university": [
        ("admissions_page",
         "https://www.kyoto-u.ac.jp/en/about/publications/printed-materials/"
         "admissions-guide-for-international-applicants"),
    ],
    "the-university-of-osaka": [
        ("admissions_page", "https://www.osaka-u.ac.jp/en/admissions/intl-students"),
        ("admissions_page_undergraduate",
         "https://www.osaka-u.ac.jp/en/admissions/intl-students/Undergraduate-Students"),
    ],
    "hiroshima-university": [
        ("admissions_page",
         "https://www.hiroshima-u.ac.jp/en/international/admissions/admission_guide"),
    ],
    "tokyo-university-of-science": [
        ("admissions_page_undergraduate",
         "https://www.tus.ac.jp/en/admissions/undergraduate/procedure.html"),
        ("admissions_page_graduate",
         "https://www.tus.ac.jp/en/admissions/graduate/pdf/2027_en_gaikoku.pdf"),
    ],
    "institute-of-science-tokyo": [
        ("admissions_page", "https://admissions.isct.ac.jp/en"),
    ],
}


def main() -> None:
    db = SessionLocal()
    try:
        for slug, claims in RESEARCH.items():
            uni = db.query(University).filter(University.slug == slug).first()
            if uni is None:
                print(f"missing {slug} — nothing written")
                continue
            added = 0
            for field, url in claims:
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
            # The general landing also populates the record's own field, keeping its meaning.
            general = next((u for f, u in claims if f == "admissions_page"), None)
            filled = []
            if general and not uni.international_website:
                uni.international_website = general
                filled.append("international_website")
            print(f"{uni.id:>3} {uni.name} | evidence+={added} | fields={filled or 'none'}")
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


if __name__ == "__main__":
    main()
