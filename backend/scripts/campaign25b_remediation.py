"""Campaign 25B — the residual fixes the claim audit found, recorded the way the product records them.

Three things happen here, and none of them approves anything:

1. **A value correction is staged, not applied.** Ritsumeikan's register held
   ``institution_type = PRIVATE`` (correct, and stated by the institution's own home page) while the
   stored column said ``PUBLIC`` (a demonstration default). The disagreement was invisible while the
   entity carried an import-stamped ``VERIFIED``; the moment any review touched the record the
   derivation exposed it and the institution was withheld. The fix is a ``CatalogueChange`` that keeps
   both values for a reviewer to decide - not a write to the column.
2. **A corrected evidence row is registered** for that field, sourced at the page that actually states
   it ("Ritsumeikan University is a comprehensive private university …"), because the older row cites
   an admissions page that never says it. The old row stays as history.
3. **Absence observations are retired** rather than deleted or approved.

Idempotent; safe to run twice.

  DATABASE_URL=... ENVIRONMENT=development python scripts/campaign25b_remediation.py [--dry-run]
"""
from __future__ import annotations

import os
import sys
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.core.database import SessionLocal  # noqa: E402
from app.models.crm import DataVerification  # noqa: E402
from app.models.education import University  # noqa: E402
from app.services import catalogue_changes, monitor, review  # noqa: E402
from sqlalchemy import select  # noqa: E402

TIER_1 = "TIER_1_OFFICIAL_UNIVERSITY"
ACTOR = "system:campaign25b-remediation"

#: (slug, field, value, source, phrase the page must contain)
CORRECTIONS: list[tuple[str, str, str, str, str]] = [
    ("ritsumeikan-university", "institution_type", "PRIVATE",
     "https://en.ritsumei.ac.jp/",
     "Ritsumeikan University is a comprehensive private university"),
]


#: (slug, field, value that marks the row) — rows that assert an observed absence.
ABSENCES: list[tuple[str, str, str]] = [
    ("ritsumeikan-university", "bangladesh_eligibility",
     "INTERNATIONAL_ADMISSIONS_OPEN_BANGLADESH_UNCONFIRMED"),
]

ABSENCE_REASON = (
    "asserts an observed absence (the admissions page says nothing about Bangladesh). An absence is "
    "not evidence about the institution, no reviewer can verify it as a fact, and while it sat "
    "unverified it would have blocked any future review of this record. Retired, not deleted: the "
    "value, source and timestamp are kept for the audit trail.")


def _retire_absences(db) -> None:
    for slug, field, value in ABSENCES:
        uni = db.scalar(select(University).where(University.slug == slug))
        if uni is None:
            continue
        rows = list(db.scalars(select(DataVerification).where(
            DataVerification.entity_type == "university", DataVerification.entity_id == uni.id,
            DataVerification.field_name == field, DataVerification.field_value == value,
            DataVerification.status.in_(["UNVERIFIED", "NEEDS_REVIEW"]))))
        for row in rows:
            out = review.retire_field(db, row, actor_email=ACTOR, note=ABSENCE_REASON)
            print(f"{slug} {field}: retired claim {row.id} (was {out['previous_field_status']}), "
                  f"entity {out['entity_status']}")
        if not rows:
            print(f"{slug} {field}: no unverified absence row to retire")


def _fetch(url: str) -> dict:
    if not monitor.robots_allowed(url):
        raise PermissionError("robots.txt disallows automated retrieval for this path")
    return monitor.fetch(url)


def main() -> None:
    dry = "--dry-run" in sys.argv
    db = SessionLocal()
    try:
        for slug, field, value, url, phrase in CORRECTIONS:
            uni = db.scalar(select(University).where(University.slug == slug))
            if uni is None:
                print(f"{slug}: not in this catalogue")
                continue
            page = _fetch(url)
            flat = " ".join(page["text"].split()).lower()
            if phrase.lower() not in flat:
                print(f"{slug} {field}: the page does not contain {phrase!r} - nothing recorded")
                continue

            stored = getattr(uni, field, None)
            existing = db.scalar(select(DataVerification).where(
                DataVerification.entity_type == "university", DataVerification.entity_id == uni.id,
                DataVerification.field_name == field, DataVerification.source_url == url))
            if existing is None:
                if dry:
                    print(f"{slug} {field}: WOULD register {value!r} from {url}")
                else:
                    db.add(DataVerification(
                        entity_type="university", entity_id=uni.id, field_name=field,
                        field_value=value, source_url=url[:600], source_type=TIER_1,
                        retrieved_at=datetime.now(timezone.utc).replace(tzinfo=None),
                        verified_at=None, verified_by=None, status="NEEDS_REVIEW"))
                    db.flush()
                    print(f"{slug} {field}: evidence registered {value!r} from {url}")
            else:
                print(f"{slug} {field}: evidence already registered")

            pending = db.scalar(select(catalogue_changes.CatalogueChange).where(
                catalogue_changes.CatalogueChange.entity_type == "university",
                catalogue_changes.CatalogueChange.entity_id == uni.id,
                catalogue_changes.CatalogueChange.field_name == field,
                catalogue_changes.CatalogueChange.status == "PENDING"))
            if pending is not None:
                print(f"{slug} {field}: a change from {pending.previous_value!r} to "
                      f"{pending.new_value!r} is already pending review")
            elif (stored or "") == value:
                print(f"{slug} {field}: the stored value already matches; no change to stage")
            elif dry:
                print(f"{slug} {field}: WOULD stage change {stored!r} -> {value!r}")
            else:
                change = catalogue_changes.record(
                    db, entity_type="university", entity_id=uni.id, field_name=field,
                    previous=stored, new=value, source_url=url, source_type=TIER_1,
                    actor=ACTOR)
                print(f"{slug} {field}: change staged {stored!r} -> {value!r} "
                      f"(classification {getattr(change, 'classification', None)})")
        if not dry:
            _retire_absences(db)
            db.commit()
            for slug, *_ in CORRECTIONS:
                uni = db.scalar(select(University).where(University.slug == slug))
                if uni is not None:
                    derived = review.explain_entity_state(db, "university", uni.id)
                    print(f"{slug}: entity {uni.confidence} | derived {derived['state']} "
                          f"({derived['reason']}) fields={derived['fields']}")
    finally:
        db.close()


if __name__ == "__main__":
    main()
