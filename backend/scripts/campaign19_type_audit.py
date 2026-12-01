"""Campaign 19 — audit of `institution_type` for all 14 Japanese institutions.

Each existing VERIFIED type claim was re-checked against **the page that claim was recorded
against**. Only one of the five Campaign 16 claims survived that test, and one held the wrong value:

  * Kyoto — retained, but re-based: the campuses page never states the type; the university's own
    "Kyoto University at a Glance" publication does ("the second oldest national university in
    Japan").
  * Ritsumeikan — corrected: it is **private**, and the admissions page does not say so; the
    English-medium programme page does ("leading comprehensive private university in western Japan").
  * The University of Tokyo, Osaka, Hiroshima — withdrawn: their recorded sources (access/campus
    pages) do not state an institutional type at all.

Withdrawals keep the row and its history; they clear `status`, `verified_at` and `verified_by`
rather than deleting evidence of what was once claimed.

Idempotent: rerunning changes nothing, because each action checks the current state first.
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

KYOTO_GLANCE = ("https://www.kyoto-u.ac.jp/sites/default/files/inline-files/"
                "08_kyoto_university_at_a_glance-a3b0a69f19bbcb110d838510611c85d7.pdf")
RITSUMEIKAN_EUG = "https://en.ritsumei.ac.jp/e-ug/"

# slug -> (action, value, source_url, evidence quote from that page)
AUDIT: dict[str, tuple[str, str | None, str | None, str]] = {
    "the-university-of-tokyo": (
        "withdraw", None, None,
        "recorded source (library access page) states no institutional type"),
    "the-university-of-osaka": (
        "withdraw", None, None, "recorded source (access page) states no institutional type"),
    "hiroshima-university": (
        "withdraw", None, None, "recorded source (access page) states no institutional type"),
    "kyoto-university": (
        "rebuild", "PUBLIC", KYOTO_GLANCE,
        "'The second oldest national university in Japan' (Kyoto University at a Glance)"),
    "ritsumeikan-university": (
        "correct", "PRIVATE", RITSUMEIKAN_EUG,
        "'a leading comprehensive private university in western Japan' (Ritsumeikan, English-medium "
        "undergraduate programmes)"),
}


def main() -> None:
    db = SessionLocal()
    try:
        for slug, (action, value, source, quote) in AUDIT.items():
            uni = db.query(University).filter(University.slug == slug).first()
            if uni is None:
                print(f"missing {slug} — nothing to audit")
                continue

            claims = (db.query(DataVerification)
                      .filter(DataVerification.entity_type == "university",
                              DataVerification.entity_id == uni.id,
                              DataVerification.field_name == "institution_type")
                      .all())

            if action == "withdraw":
                withdrawn = 0
                for c in claims:
                    if c.status == "VERIFIED":
                        c.status = "UNVERIFIED"      # history kept, claim no longer asserted
                        c.verified_at = None
                        c.verified_by = None
                        withdrawn += 1
                print(f"{uni.id:>3} {uni.name} | withdrawn={withdrawn} | {quote}")
                continue

            # rebuild/correct: retire the existing claim, then assert the sourced one.
            retired = 0
            for c in claims:
                if c.status == "VERIFIED" and (c.field_value != value or c.source_url != source):
                    c.status = "OUTDATED"
                    retired += 1
            fresh = (db.query(DataVerification)
                     .filter(DataVerification.entity_type == "university",
                             DataVerification.entity_id == uni.id,
                             DataVerification.field_name == "institution_type",
                             DataVerification.source_url == source,
                             DataVerification.status == "VERIFIED")
                     .first())
            added = 0
            if fresh is None:
                db.add(DataVerification(
                    entity_type="university", entity_id=uni.id, field_name="institution_type",
                    field_value=value, source_url=source, source_type=TIER1,
                    retrieved_at=NOW, verified_at=NOW, verified_by=REVIEWER, status="VERIFIED",
                ))
                added = 1
            if uni.institution_type != value:
                uni.institution_type = value
            print(f"{uni.id:>3} {uni.name} | {action} to {value} | retired={retired} "
                  f"added={added} | {quote}")
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


if __name__ == "__main__":
    main()
