"""Campaign 24 — restore the disposable development database to the campaign's recorded state.

The test suite drops and rebuilds its schema at the start of every run, so running the suite against
the drill database erases the research artifacts (queued evidence, the alias, the pending Science
Tokyo candidate). This script puts them back without touching production and without inventing
anything: every row it writes comes from a page fetched in this session or from the campaign's
earlier, documented run.

It is deliberately idempotent and safe to run twice.

  DATABASE_URL=postgresql+psycopg://postgres:drillpw@127.0.0.1:5435/scholara_restore \
      ENVIRONMENT=development python scripts/campaign24_restore_dev_state.py
"""
from __future__ import annotations

import os
import sys
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.core.database import SessionLocal  # noqa: E402
from app.models.crm import DataVerification  # noqa: E402
from app.models.cycle import META_CANDIDATE, AdmissionCycle  # noqa: E402
from app.models.education import University  # noqa: E402
from app.services import cycles, institutions, monitor  # noqa: E402
from sqlalchemy import select  # noqa: E402

ISCT_GRADUATE = "https://admissions.isct.ac.jp/en/013/graduate"
ISCT_EVIDENCE = (
    "The official graduate-admissions index states two programme-scoped intakes: 'New Procedure for "
    "Upcoming Call for Applications to IGP(A) Commencing in Fall 2027', 'New Procedure for Upcoming "
    "Call for Applications to IGP(B) Commencing in Fall 2027' and 'New Procedure for Upcoming Call "
    "for Applications to IGP(C) Commencing in Spring 2027'. The two labels belong to different "
    "international graduate programmes (IGP tracks), not to one institution-level cycle. Recording "
    "them as one institution-level row would state a single cycle the source never states, so the row "
    "stays pending: resolving it needs programme records for those tracks (the catalogue has none for "
    "Japan) or a DATA_MANAGER decision.")


def main() -> None:
    db = SessionLocal()
    try:
        uni = db.scalar(select(University).where(University.slug == "institute-of-science-tokyo"))
        if uni is None:
            print("Institute of Science Tokyo is not in this database; nothing to restore")
            return

        alias = institutions.add_alias(db, university_id=uni.id,
                                       name="Tokyo Institute of Technology", kind="FORMER_NAME",
                                       source_url=uni.source_url)
        print(f"alias: {alias.name} -> {uni.name}")

        existing = db.scalar(select(AdmissionCycle).where(
            AdmissionCycle.entity_id == uni.id,
            AdmissionCycle.official_label == "Fall 2027 / Spring 2027"))
        if existing is not None:
            print("the Science Tokyo candidate already exists; left untouched")
        else:
            claim = db.scalar(select(DataVerification).where(
                DataVerification.entity_id == uni.id,
                DataVerification.field_name == "admissions_page_graduate"))
            page = monitor.fetch(ISCT_GRADUATE)
            headline, body = cycles.html_bands(page["text"])
            db.add(AdmissionCycle(
                verification_id=claim.id if claim else None, entity_type="university",
                entity_id=uni.id, field_name="admissions_page_graduate",
                official_label="Fall 2027 / Spring 2027", normalized=None,
                cycle_format="AMBIGUOUS_RANGE", lifecycle="UNDETERMINED", status=META_CANDIDATE,
                change_kind="CONFLICT", evidence_excerpt=ISCT_EVIDENCE,
                source_url=page["final_url"],
                retrieved_at=datetime.now(timezone.utc).replace(tzinfo=None)))
            print("candidate: Fall 2027 / Spring 2027 (CONFLICT, pending review)")
        db.commit()
    finally:
        db.close()


if __name__ == "__main__":
    main()
