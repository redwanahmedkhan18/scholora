"""Campaign 26 — prepare the seven University of Glasgow claims for a human reviewer.

The purpose is narrow and deliberately unglamorous: make the review *possible* for a person, and
impossible for a script. This file re-reads each claim's own official source, checks that the page
still says what the claim records, and writes the result as an auditable package. It never writes a
verification status, never sets `verified_by`, and never resolves a claim.

Why a fresh re-validation when Campaign 25B already audited these: the package a reviewer acts on
has to be current *at the moment of review*. A page that changed yesterday is the exact case the
register exists to catch, and a stale package would have the reviewer certify a reading of the page
that no longer exists.

What each claim gets:

* the stored value, the stored source, the stored retrieval timestamp, and the recorded status;
* a live fetch (robots.txt first, own domain only, bounded size, no credentials) with the HTTP status,
  the final URL after redirects and the fetch time;
* an identity check - does the page still belong to the institution named in the claim's entity;
* a field check - does the page still support the *kind* of fact claimed (a page URL, a name, a year,
  a city);
* the passage the reading rests on, verbatim, plus its SHA-256 so the reviewer can tell whether the
  page is the same one this package describes;
* the exact `POST` a DATA_MANAGER would send, and nothing that could be mistaken for having sent it.

Usage:
  DATABASE_URL=... ENVIRONMENT=development python scripts/campaign26_glasgow_review_package.py
        [--json PATH] [--packages DIR]
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.core.database import SessionLocal  # noqa: E402
from app.models.crm import DataVerification  # noqa: E402
from app.models.education import University  # noqa: E402
from app.services import monitor  # noqa: E402

SLUG = "university-of-glasgow"
INSTITUTION_WORDS = re.compile(r"university\s+of\s+glasgow|glasgow\.ac\.uk", re.I)
ADMISSION_WORDS = re.compile(r"admission|apply|application|entry requirement|how to apply", re.I)
LEVEL_WORDS = {
    "admissions_page_undergraduate": re.compile(r"undergraduate|bachelor|first degree|ug\b", re.I),
    "admissions_page_graduate": re.compile(r"postgraduate|graduate|master|phd|doctoral", re.I),
}
PAGE_FIELDS = ("admissions_page", "admissions_page_undergraduate", "admissions_page_graduate")

SUPPORTED = "SUPPORTED_BY_OFFICIAL_SOURCE"
NEEDS_HUMAN = "REQUIRES_HUMAN_JUDGEMENT"
UNAVAILABLE = "SOURCE_UNAVAILABLE"
MOVED = "SOURCE_MOVED_OR_SUPERSEDED"
CONTRADICTED = "CONTRADICTED_BY_OFFICIAL_SOURCE"


def _host(url: str) -> str:
    return (urlparse(url or "").hostname or "").lower().replace("www.", "")


def _own_domain(url: str, uni: University) -> bool:
    allowed = {_host(uni.website), "gla.ac.uk", "glasgow.ac.uk"}
    host = _host(url)
    return any(host == a or host.endswith("." + a) for a in allowed if a)


def _flat(text: str) -> str:
    return " ".join((text or "").split())


def _sha(text: str) -> str:
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()[:32]


def _passage(text: str, pattern: re.Pattern[str], width: int = 220) -> str:
    match = pattern.search(text or "")
    if not match:
        return ""
    start = max(0, match.start() - width)
    end = min(len(text), match.end() + width)
    return _flat(text[start:end])


def _fetch(url: str) -> dict:
    if not monitor.robots_allowed(url):
        raise PermissionError("robots.txt disallows automated retrieval for this path")
    return monitor.fetch(url)


def _judge(claim, uni: University) -> dict:
    """One claim, one live reading. Returns a record, never a decision."""
    field = (claim.field_name or "").strip()
    value = (claim.field_value or "").strip()
    source = (claim.source_url or "").strip()
    record = {
        "claim_id": int(claim.id),
        "field": field,
        "value": value,
        "source": source,
        "source_type": claim.source_type,
        "stored_retrieved_at": claim.retrieved_at.isoformat() if claim.retrieved_at else None,
        "stored_status": claim.status,
        "checked_at": datetime.now(timezone.utc).isoformat(),
        "own_domain": _own_domain(source, uni),
        "classification": None,
        "reading": "",
        "passage": "",
        "passage_sha256": "",
        "http_status": None,
        "final_url": None,
        "robots_allowed": None,
        "error": None,
        "reviewer_note": "",
    }
    if not source:
        record["classification"] = UNAVAILABLE
        record["error"] = "the claim records no source URL"
        return record
    if not record["own_domain"]:
        record["classification"] = NEEDS_HUMAN
        record["error"] = f"{_host(source)} is not an official University of Glasgow domain"
        return record
    try:
        record["robots_allowed"] = True
        page = _fetch(source)
    except PermissionError as exc:
        record["robots_allowed"] = False
        record["classification"] = UNAVAILABLE
        record["error"] = str(exc)
        return record
    except Exception as exc:                                  # noqa: BLE001
        record["classification"] = UNAVAILABLE
        record["error"] = f"fetch failed: {type(exc).__name__}: {exc}"[:200]
        return record

    text = _flat(page.get("text") or "")
    record["http_status"] = page.get("status")
    record["final_url"] = page.get("final_url") or source
    if page.get("status") and int(page["status"]) >= 400:
        record["classification"] = UNAVAILABLE
        record["error"] = f"HTTP {page['status']} on the recorded source"
        return record
    if _host(record["final_url"]) != _host(source):
        record["classification"] = MOVED
        record["reading"] = (f"the recorded URL now redirects to {_host(record['final_url'])}; "
                             f"the identity of the destination is a reviewer's decision")
        return record
    if not INSTITUTION_WORDS.search(text) and not INSTITUTION_WORDS.search(
            _flat(page.get("text") or "")[:4000]):
        record["classification"] = NEEDS_HUMAN
        record["reading"] = ("the page does not name the University of Glasgow in its visible text; "
                            "identity must be confirmed by a person before this is treated as evidence")
        return record

    if field in PAGE_FIELDS:
        level = LEVEL_WORDS.get(field)
        if not ADMISSION_WORDS.search(text):
            record["classification"] = CONTRADICTED
            record["reading"] = "the page no longer discusses admissions or applying"
            return record
        if level is not None and not level.search(text):
            record["classification"] = CONTRADICTED
            record["reading"] = f"the page does not mention the {field.split('_')[-1]} level"
            return record
        record["classification"] = SUPPORTED
        record["reading"] = ("an official University of Glasgow page about applying"
                            + (f", at the {field.split('_')[-1]} level" if level else ""))
        record["passage"] = _passage(text, LEVEL_WORDS.get(field) or ADMISSION_WORDS)
    elif field == "website":
        record["classification"] = SUPPORTED if _host(record["final_url"]) in {
            "gla.ac.uk", "glasgow.ac.uk"} else NEEDS_HUMAN
        record["reading"] = ("the recorded website resolves to the institution's own domain "
                             f"({_host(record['final_url'])})")
        record["passage"] = _passage(text, INSTITUTION_WORDS)
    elif field == "official_name":
        record["classification"] = (SUPPORTED if _flat(value) in text or
                                    _flat(value) in _flat(page.get("text") or "")
                                    else NEEDS_HUMAN)
        record["reading"] = (f"the page states the name as recorded ({value})"
                            if record["classification"] == SUPPORTED
                            else "the page does not state the recorded name in its first view")
        record["passage"] = _passage(text, INSTITUTION_WORDS)
    elif field == "established_year":
        record["classification"] = SUPPORTED if value and value in text else NEEDS_HUMAN
        record["reading"] = (f"the page states the founding year {value}"
                            if record["classification"] == SUPPORTED
                            else f"the page does not state the year {value} in its visible text")
        record["passage"] = _passage(text, re.compile(re.escape(value))) if value in text else ""
    elif field == "city":
        record["classification"] = SUPPORTED if value and re.search(
            re.escape(value), text, re.I) else NEEDS_HUMAN
        record["reading"] = (f"the page names {value}"
                            if record["classification"] == SUPPORTED
                            else f"the page does not name {value} in its visible text")
        record["passage"] = _passage(text, re.compile(re.escape(value), re.I)) \
            if re.search(re.escape(value), text, re.I) else ""
    else:
        record["classification"] = NEEDS_HUMAN
        record["reading"] = f"no automated check exists for the field {field}"
    record["passage_sha256"] = _sha(record["passage"])
    return record


def collect(db) -> dict:
    uni = db.query(University).filter(University.slug == SLUG).first()
    if uni is None:
        raise SystemExit(f"no institution with slug {SLUG} in this database")
    claims = (db.query(DataVerification)
              .filter(DataVerification.entity_type == "university",
                      DataVerification.entity_id == uni.id)
              .order_by(DataVerification.id.asc()).all())
    records = [_judge(claim, uni) for claim in claims]
    return {
        "campaign": "26",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "institution": {"id": int(uni.id), "slug": uni.slug, "name": uni.name,
                        "country_id": uni.country_id, "website": uni.website,
                        "confidence": uni.confidence, "verified_by": uni.verified_by},
        "claim_count": len(records),
        "claims": records,
        "note": ("Prepared for a human DATA_MANAGER. No claim is approved by this script; every "
                 "arguable one is left NEEDS_REVIEW until a named reviewer decides it."),
    }


def markdown(package: dict) -> str:
    uni = package["institution"]
    out = [f"# Campaign 26 review package — {uni['name']}", "",
           f"* Institution record: #{uni['id']} (`{uni['slug']}`)",
           "* Destination: United Kingdom / region: Scotland (`GB-SCT`)",
           f"* Claims in this package: {package['claim_count']}",
           f"* Generated: {package['generated_at']}", "",
           "> **Nothing here is an approval.** Every claim below remains `NEEDS_REVIEW` until a named",
           "> human `DATA_MANAGER` records a decision through",
           "> `POST /api/v1/admin/verification/{id}/resolve`. This package is the evidence a reviewer",
           "> needs; it is not a decision, and no script can turn it into one.", "",
           "## What the reviewer must do", "",
           "1. Open each `Source` below and confirm, in their own reading, the recorded `Value`.",
           "2. If it is stated, `POST` `{\"status\": \"VERIFIED\", \"note\": \"<what you checked>\"}`.",
           "3. If it is not, decide `NEEDS_REVIEW`, `OUTDATED` or `CONFLICTING` **with a note** —",
           "   the note is what a later dispute examines.",
           "4. All seven are required before the institution is presentable: the state is derived",
           "   from the register, so an institution with one pending field stays withheld.", ""]
    for record in package["claims"]:
        out += [f"### Claim {record['claim_id']} — `{record['field']}`", "",
                f"* **Recorded value:** `{record['value']}`",
                f"* **Source:** {record['source'] or '(none recorded)'}",
                f"* **Source type:** `{record['source_type']}`",
                f"* **Stored retrieval time:** {record['stored_retrieved_at']}",
                f"* **Stored status:** `{record['stored_status']}`",
                f"* **Live check:** {record['checked_at']}",
                f"* **HTTP:** {record['http_status']} — final URL "
                f"{record['final_url'] or '(not fetched)'}",
                f"* **robots.txt:** "
                f"{'allowed' if record['robots_allowed'] else ('disallowed' if record['robots_allowed'] is False else 'not consulted')}",
                f"* **Campaign 26 reading:** `{record['classification']}`",
                f"* **Reading:** {record['reading'] or record['error'] or '(none)'}"]
        if record["passage"]:
            out += [f"* **Passage (SHA-256 `{record['passage_sha256']}`):**", "",
                    f"  > {record['passage'][:600]}"]
        if record["error"] and record["error"] != record["reading"]:
            out += [f"* **Problem:** {record['error']}"]
        out += ["", f"* **Reviewer action:** `POST /api/v1/admin/verification/{record['claim_id']}"
                    "/resolve` with `{\"status\": \"…\", \"note\": \"…\"}`", ""]
    out += ["## After the seven decisions", "",
            "The institution's state is re-derived from the register at read time, so it becomes",
            "presentable only when every field is `VERIFIED` and no recorded change is pending.",
            "Nothing else has to be run: `review.recompute_entity_confidence` reads the register.", ""]
    return "\n".join(out)


def main() -> None:
    args = sys.argv[1:]
    json_path = Path(args[args.index("--json") + 1]) if "--json" in args else Path(
        "/home/user/audit-reports/campaign26-glasgow-review-package.json")
    packages = Path(args[args.index("--packages") + 1]) if "--packages" in args else Path(
        "/home/user/audit-reports/campaign26-evidence-packages")
    db = SessionLocal()
    try:
        package = collect(db)
    finally:
        db.close()
    packages.mkdir(parents=True, exist_ok=True)
    json_path.parent.mkdir(parents=True, exist_ok=True)
    json_path.write_text(json.dumps(package, indent=2, ensure_ascii=False))
    md_path = packages / "university-of-glasgow.md"
    md_path.write_text(markdown(package))
    counts: dict[str, int] = {}
    for record in package["claims"]:
        counts[record["classification"]] = counts.get(record["classification"], 0) + 1
    print(f"wrote {md_path}")
    print(f"wrote {json_path}")
    for name, total in sorted(counts.items()):
        print(f"  {name}: {total}")
    print("no verification status was written")


if __name__ == "__main__":
    main()
