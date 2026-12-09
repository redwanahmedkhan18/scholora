"""Campaign 76 — capture the Bangladesh candidate sources through the real pipeline.

This script does **not** invent an evidence system. It creates ordinary `DataVerification` claims
(`NEEDS_REVIEW`) pointing at the two pages that matter, then runs the existing
`services.evidence_capture.capture_claims`, which fetches each page through the SSRF/robots guard,
extracts the *exact sentence* that states the claim's value, records the heading trail, the page's
text fingerprint and the applicable `evidence_scope`, and writes those onto the claim. It never
touches `status`, `verified_at` or `verified_by`: a capture is an observation, never an approval.

Two sources are captured, and they must not be confused:

* **Coventry University's own page** (the institution in Scholara's catalogue): under the
  *Bangladesh* heading it says recruitment is currently paused.
* **IBA's page** (a Danish business academy that delivers Coventry awards): under *Bangladesh* it
  states the three-year bachelor's / 2.25 CGPA rule for postgraduate entry **at IBA**. IBA is not a
  destination Scholara covers, and its statement is not Coventry University's policy - so the claim is
  recorded against an external institution and at the third-party tier, where no read path can present
  it as a university's official rule.

Isolation is mandatory: the script refuses to run unless `SCHOLARA_ISOLATED_DB=1` and
`SCHOLARA_ISOLATED_DB_URL` name a disposable database (see `core/db_isolation.py`).

Usage::

    SCHOLARA_ISOLATED_DB=1 SCHOLARA_ISOLATED_DB_URL=sqlite:///…/c76-evidence.db \\
        python scripts/campaign76_evidence_capture.py --fetch --out capture.json

    # offline replay, for a reproducible re-run (tests use this path)
    ... python scripts/campaign76_evidence_capture.py \\
        --page-file coventry=/tmp/coventry.html --page-file iba=/tmp/iba.html --out capture.json
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Optional

BACKEND = Path(__file__).resolve().parents[1]
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from app.core import db_isolation  # noqa: E402

#: Bind the process to the isolated database BEFORE any app module reads settings.
_TARGET = db_isolation.bootstrap_isolated_environment()
if _TARGET is None:
    raise SystemExit(
        "REFUSED: this script only runs against an isolated database. "
        f"Set {db_isolation.MODE_ENV}=1 and {db_isolation.URL_ENV}=<disposable url>.")

from app.core.database import SessionLocal  # noqa: E402
from sqlalchemy import select  # noqa: E402

# The bootstrap above only works because it ran before this import. Prove it rather than
# assume it: if the engine does not point at the isolated target, stop.
db_isolation.assert_engine_isolated()
from app.models.crm import DataVerification  # noqa: E402
from app.models.cycle import SourceSnapshot  # noqa: E402
from app.models.education import University  # noqa: E402
from app.services import evidence_capture, extraction  # noqa: E402

COVENTRY_URL = "https://www.coventry.ac.uk/international-students-hub/entry-requirements/"
IBA_URL = "https://iba.dk/international/international-qualifications/"

#: What each page says, verbatim. These are the values the pipeline searches for - if a page stops
#: saying it, the capture returns NOT_FOUND and nothing is recorded in its place.
SOURCES = (
    {
        "key": "coventry",
        "url": COVENTRY_URL,
        "entity_type": "university",
        "entity_slug": "coventry-university",
        "field_name": "bangladesh_admissions_status",
        "value": "Recruitment is currently paused",
        "source_type": "TIER_1_OFFICIAL_UNIVERSITY",
        "publisher": "Coventry University (the institution itself)",
        "authority": "OFFICIAL_UNIVERSITY_SOURCE",
        "applies_to": "Coventry University, Bangladesh applicants, all levels (page is the country table)",
        "claim_scope": "Bangladesh applicants to Coventry University: recruitment paused",
    },
    {
        "key": "iba",
        "url": IBA_URL,
        "entity_type": "external_institution",
        "entity_slug": None,
        "field_name": "bangladesh_postgraduate_equivalency",
        "value": "a three-year bachelor\u2019s and obtained at least a Second Class/2.25 CGPA",
        "source_type": "TIER_7_THIRD_PARTY",
        "publisher": "IBA - International Business Academy (Kolding, Denmark); delivers Coventry awards",
        "authority": "OFFICIAL_AFFILIATED_SOURCE",
        "applies_to": "Postgraduate entry at IBA (Denmark) for applicants educated in Bangladesh",
        "claim_scope": "IBA's own postgraduate entry standard for a Bangladeshi three-year bachelor's",
    },
)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _sha256_bytes(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def _page_from_file(url: str, path: Path) -> extraction.Page:
    html = path.read_text(encoding="utf-8", errors="ignore")
    return extraction.Page(url, "OK", extraction.page_title(html), extraction.strip_html(html), html)


def _snapshot(db, spec: dict, page: extraction.Page) -> Dict[str, object]:
    """Record what the page looked like, in the existing snapshot model."""
    text_hash = None
    if page.ok:
        from app.services import evidence_excerpt as ex

        text_hash = ex.text_fingerprint(ex.blocks(page.html))
    row = db.execute(select(SourceSnapshot)
                     .where(SourceSnapshot.source_url == spec["url"])).scalars().first()
    content_hash = _sha256_bytes((page.html or "").encode("utf-8"))
    now = _utcnow()
    if row is None:
        row = SourceSnapshot(source_url=spec["url"], entity_type=spec["entity_type"],
                             entity_id=None, first_seen_at=now)
        db.add(row)
    row.http_status = 200 if page.ok else None
    row.byte_size = len((page.html or "").encode("utf-8")) or None
    row.content_hash = content_hash
    row.text_hash = text_hash
    row.fetched_at = now
    row.last_error = None if page.ok else page.status
    db.flush()
    return {"source_url": spec["url"], "snapshot_id": row.id, "http_status": row.http_status,
            "byte_size": row.byte_size, "content_hash": content_hash, "text_hash": text_hash,
            "page_title": page.title, "fetched_at": now.isoformat()}


def _claim(db, spec: dict, entity_id: Optional[int], note: str) -> DataVerification:
    """Get-or-create the NEEDS_REVIEW claim. A capture never approves one."""
    existing = db.execute(select(DataVerification).where(
        DataVerification.entity_type == spec["entity_type"],
        DataVerification.entity_id == (entity_id if entity_id is not None else 0),
        DataVerification.field_name == spec["field_name"],
        DataVerification.source_url == spec["url"])).scalars().first()
    if existing is not None:
        return existing
    row = DataVerification(
        entity_type=spec["entity_type"], entity_id=(entity_id if entity_id is not None else 0),
        field_name=spec["field_name"], field_value=spec["value"], source_url=spec["url"],
        source_type=spec["source_type"], retrieved_at=_utcnow(), status="NEEDS_REVIEW",
        conflict_with=note,
    )
    db.add(row)
    db.flush()
    return row


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Capture the Campaign 76 Bangladesh sources.")
    parser.add_argument("--fetch", action="store_true", help="fetch the pages live (network)")
    parser.add_argument("--page-file", action="append", default=[], metavar="KEY=PATH",
                        help="replay a saved page instead of fetching (key: coventry|iba)")
    parser.add_argument("--out", default="", help="write the capture artifact to this path")
    args = parser.parse_args(argv)

    saved = {}
    for item in args.page_file:
        key, _, path = item.partition("=")
        saved[key.strip()] = Path(path)
    if not args.fetch and not saved:
        print("REFUSED: pass --fetch or at least one --page-file KEY=PATH", file=sys.stderr)
        return 2

    db = SessionLocal()
    artifact: Dict[str, object] = {
        "campaign": 76,
        "generated_at": _utcnow().isoformat() + "Z",
        "isolated_target": _TARGET.describe(),
        "isolation": {"mode_env": db_isolation.MODE_ENV, "url_env": db_isolation.URL_ENV,
                      "environment_file_ignored": True},
        "sources": [],
        "claims_created_or_reused": [],
        "approvals_performed": 0,
    }
    try:
        for spec in SOURCES:
            entity_id = None
            if spec["entity_slug"]:
                uni = db.execute(select(University)
                                 .where(University.slug == spec["entity_slug"])).scalars().first()
                if uni is None:
                    raise SystemExit(f"REFUSED: {spec['entity_slug']} is not in this database")
                entity_id = uni.id

            if spec["key"] in saved:
                page = _page_from_file(spec["url"], saved[spec["key"]])
                fetch_state = "REPLAYED_FROM_FILE"
            else:
                page = extraction.fetch_page(spec["url"])
                fetch_state = str(page.status)

            snapshot = _snapshot(db, spec, page)
            claim = _claim(db, spec, entity_id, note=(
                f"Campaign 76 capture. Authority: {spec['authority']}. Applies to: "
                f"{spec['applies_to']}. Not reviewed by a human; status stays NEEDS_REVIEW."))
            db.commit()

            report = evidence_capture.capture_claims(
                db, [claim], persist=True,
                fetch_fn=(lambda url, p=page: p))
            result = report.results[0] if report.results else None
            db.refresh(claim)

            artifact["sources"].append({
                **{k: spec[k] for k in ("key", "url", "publisher", "authority", "applies_to",
                                        "claim_scope", "source_type")},
                "fetch_state": fetch_state,
                "snapshot": snapshot,
                "claim": {
                    "id": claim.id, "entity_type": claim.entity_type,
                    "entity_id": claim.entity_id, "field_name": claim.field_name,
                    "field_value": claim.field_value, "status": claim.status,
                    "verified_at": None, "verified_by": None,
                    "evidence_status": claim.evidence_status,
                    "evidence_excerpt": claim.evidence_excerpt,
                    "evidence_location": claim.evidence_location,
                    "evidence_scope": claim.evidence_scope,
                    "evidence_text_hash": claim.evidence_text_hash,
                },
                "capture": result.as_dict() if result is not None else None,
            })
            artifact["claims_created_or_reused"].append(claim.id)
    finally:
        db.close()

    payload = json.dumps(artifact, indent=2, ensure_ascii=False)
    if args.out:
        Path(args.out).write_text(payload + "\n", encoding="utf-8")
        print(f"wrote {args.out}")
    else:
        print(payload)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
