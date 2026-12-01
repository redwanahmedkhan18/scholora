"""Campaign 25 — record official evidence for one institution, and only what the page states.

This is the repeatable half of the campaign: a declarative table of
``(slug, field, value, source, must_contain)`` where ``must_contain`` is the phrase that has to be on
the page before the claim is written. If the phrase is not there, nothing is recorded - the script
never writes a claim it could not find the words for.

Two rules it enforces that the Campaign 24 batch got wrong:

* **An absence is not a claim.** Nothing here records "we did not find a Bangladesh statement": that
  is a finding for the review package, not evidence in the register, and a register row asserting an
  absence can never be verified as a fact about the institution.
* **robots.txt is consulted first**, and the source must be the institution's own domain.

Everything is written as ``NEEDS_REVIEW`` with no reviewer. This script cannot verify anything.

  DATABASE_URL=... ENVIRONMENT=development python scripts/campaign25_institution_evidence.py
        [--institution SLUG] [--dry-run]
"""
from __future__ import annotations

import os
import re
import sys
from datetime import datetime, timezone
from urllib.parse import urlparse

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.core.database import SessionLocal  # noqa: E402
from app.models.crm import DataVerification  # noqa: E402
from app.models.education import University  # noqa: E402
from app.services import monitor, review  # noqa: E402
from sqlalchemy import select  # noqa: E402

TIER_1 = "TIER_1_OFFICIAL_UNIVERSITY"

#: (institution slug, field, recorded value, source URL, phrase the page must contain)
EVIDENCE: list[tuple[str, str, str, str, str]] = [
    # University of Glasgow — the campaign's selected institution. Each row is a statement read on
    # the institution's own domain; the phrase is what the reviewer will look for too.
    ("university-of-glasgow", "established_year", "1451",
     "https://www.gla.ac.uk/explore/",
     "The University of Glasgow has been changing the world since 1451"),
    # The home page states the institution's own postal address in its footer block
    # ("University of Glasgow / Glasgow, G12 8QQ, Scotland"); the city is the first line's locality.
    ("university-of-glasgow", "city", "Glasgow",
     "https://www.gla.ac.uk/",
     "Glasgow, G12 8QQ, Scotland"),

    # University of Texas at Arlington — Campaign 25B. The catalogue carried an IELTS figure from a
    # third-party aggregator (6.0), which the institution's own page contradicts: it states 6.5. The
    # official pages are recorded here; the third-party row stays in the register as history for a
    # reviewer to reject, so the disagreement is visible rather than overwritten.
    ("university-of-texas-at-arlington", "ielts_overall", "6.5",
     "https://www.uta.edu/admissions/apply/international-undergraduate/international-freshmen",
     "For IELTS, we require a minimum score of 6.5"),
    ("university-of-texas-at-arlington", "admissions_page",
     "https://www.uta.edu/admissions/apply",
     "https://www.uta.edu/admissions/apply",
     "Apply - Admissions - The University of Texas at Arlington"),
    ("university-of-texas-at-arlington", "admissions_page_undergraduate",
     "https://www.uta.edu/admissions/apply/international-undergraduate/international-freshmen",
     "https://www.uta.edu/admissions/apply/international-undergraduate/international-freshmen",
     "International First-year Students"),
    ("university-of-texas-at-arlington", "admissions_page_graduate",
     "https://www.uta.edu/admissions/apply/international-graduate",
     "https://www.uta.edu/admissions/apply/international-graduate",
     "International Graduate"),
]


_TAG = re.compile(r"(?is)<(script|style|noscript)[^>]*>.*?</\1>")
_ANY = re.compile(r"(?s)<[^>]+>")


def _flat(value: str) -> str:
    return " ".join((value or "").lower().split())


def _visible_text(html: str, limit: int = 400_000) -> str:
    """Every word a reader would see, not just the first bands ``html_bands`` keeps.

    ``cycles.html_bands`` bounds the body at 20,000 characters because cycle detection only needs
    the top of a page. A postal address lives in the footer, past that bound, so the phrase check for
    an address-like claim has to read the whole document.
    """
    return _flat(_ANY.sub(" ", _TAG.sub(" ", (html or "")[:limit])))


def _fetch(url: str) -> dict:
    if not monitor.robots_allowed(url):
        raise PermissionError("robots.txt disallows automated retrieval for this path")
    return monitor.fetch(url)


def _record(db, uni: University, field: str, value: str, url: str, excerpt: str) -> str:
    existing = db.scalar(select(DataVerification).where(
        DataVerification.entity_type == "university",
        DataVerification.entity_id == uni.id,
        DataVerification.field_name == field,
        DataVerification.source_url == url))
    if existing is not None:
        return "present"
    db.add(DataVerification(
        entity_type="university", entity_id=uni.id, field_name=field, field_value=value,
        source_url=url[:600], source_type=TIER_1,
        retrieved_at=datetime.now(timezone.utc).replace(tzinfo=None),
        verified_at=None, verified_by=None, status="NEEDS_REVIEW"))
    db.flush()
    return "recorded"


def main() -> None:
    only = sys.argv[sys.argv.index("--institution") + 1] if "--institution" in sys.argv else None
    dry = "--dry-run" in sys.argv
    db = SessionLocal()
    written = skipped = 0
    try:
        cache: dict[str, dict] = {}
        for slug, field, value, url, phrase in EVIDENCE:
            if only and slug != only:
                continue
            uni = db.scalar(select(University).where(University.slug == slug))
            if uni is None:
                print(f"{slug}: not in this catalogue")
                continue
            expected_host = (urlparse(uni.website or uni.source_url or url).hostname or "").lower()
            page = cache.get(url)
            if page is None:
                try:
                    page = _fetch(url)
                except Exception as exc:                      # noqa: BLE001
                    print(f"{slug} {field}: source unavailable ({type(exc).__name__}: {exc})")
                    continue
                cache[url] = page
            host = (urlparse(page["final_url"]).hostname or "").lower().replace("www.", "")
            if page["status"] >= 400 or not (host == expected_host.replace("www.", "")
                                            or host.endswith("." + expected_host.replace("www.", ""))):
                print(f"{slug} {field}: not on the institution's own domain "
                      f"({page['final_url']}, HTTP {page['status']}) - nothing recorded")
                continue
            page_text = _visible_text(page["text"])
            if _flat(phrase) not in page_text:
                print(f"{slug} {field}: the page does not contain {phrase!r} - nothing recorded")
                skipped += 1
                continue
            if dry:
                print(f"{slug} {field}: WOULD record {value!r} from {url}")
                continue
            outcome = _record(db, uni, field, value, page["final_url"], phrase)
            print(f"{slug} {field}: {outcome} {value!r} from {page['final_url']}")
            if outcome == "recorded":
                written += 1
                review.refresh_entity_state(db, "university", uni.id, "system:campaign25-evidence")
        if not dry:
            db.commit()
    finally:
        db.close()
    print(f"\nwritten={written} skipped={skipped} dry_run={dry}")


if __name__ == "__main__":
    main()
