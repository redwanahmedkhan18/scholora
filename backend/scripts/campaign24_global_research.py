"""Campaign 24 — first global research batch: official evidence, queued for human review.

What this does: visits the institution's own website and admissions pages, and records *evidence*
as ``NEEDS_REVIEW`` field claims — never as verified facts. A machine cannot approve a claim, so this
script deliberately produces a review queue, not coverage. That is the difference between "we read
the page" and "a person confirmed what it means".

Rules the script enforces:

* only the institution's own HTTPS domain counts; a redirect to another host is recorded as the
  canonical address and logged, never silently followed into a different operator's site;
* a page that answers 403 to automated retrieval is recorded as `unavailable` and produces no claim
  ("Just a moment..." is bot protection, and this project does not try to get around it);
* Bangladesh eligibility is only ever recorded as the honest
  ``INTERNATIONAL_ADMISSIONS_OPEN_BANGLADESH_UNCONFIRMED`` unless the page itself says something
  about Bangladeshi qualifications, which the log records for a reviewer to read;
* a cycle label found on the page becomes a CANDIDATE row, never an approved one.

Run against a disposable dev database:
  DATABASE_URL=... python scripts/campaign24_global_research.py [--json out.json]
"""
from __future__ import annotations

import json
import os
import re
import sys
from datetime import datetime, timezone
from urllib.parse import urlparse

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.core.database import SessionLocal  # noqa: E402
from app.models.crm import DataVerification  # noqa: E402
from app.models.cycle import META_CANDIDATE, AdmissionCycle  # noqa: E402
from app.models.education import University  # noqa: E402
from app.services import cycles, monitor  # noqa: E402

NOW = datetime.now(timezone.utc).replace(tzinfo=None)
SOURCE_TYPE = "TIER_1_OFFICIAL_UNIVERSITY"

#: (institution slug, expected official host, site root, admissions page, optional Bangladesh page)
TARGETS: list[tuple[str, str, str, str, str | None]] = [
    ("university-of-glasgow", "gla.ac.uk", "https://www.gla.ac.uk/",
     "https://www.gla.ac.uk/international/",
     "https://www.gla.ac.uk/international/country/bangladesh/"),
    ("coventry-university", "coventry.ac.uk", "https://www.coventry.ac.uk/",
     "https://www.coventry.ac.uk/international-students-hub/", None),
    ("srh-berlin-university-of-applied-sciences", "srh-university.de",
     "https://www.srh-berlin.de/en/", "https://www.srh-berlin.de/en/", None),
    ("university-of-debrecen", "unideb.hu", "https://edu.unideb.hu/",
     "https://edu.unideb.hu/", None),
    ("university-of-cyberjaya", "cyberjaya.edu.my", "https://www.cyberjaya.edu.my/",
     "https://www.cyberjaya.edu.my/", None),
    ("university-of-limerick", "ul.ie", "https://www.ul.ie/", "https://www.ul.ie/global", None),
    ("arizona-state-university", "asu.edu", "https://www.asu.edu/",
     "https://admission.asu.edu/", None),
    # Known to answer 403 to automated retrieval; kept on the list so the report records why the
    # destination has no new evidence rather than pretending it was never attempted.
    ("university-of-hertfordshire", "herts.ac.uk", "https://www.herts.ac.uk/",
     "https://www.herts.ac.uk/international", None),
    ("university-of-bedfordshire", "beds.ac.uk", "https://www.beds.ac.uk/",
     "https://www.beds.ac.uk/international/", None),
    ("ucsi-university", "ucsiuniversity.edu.my", "https://www.ucsiuniversity.edu.my/",
     "https://www.ucsiuniversity.edu.my/", None),
    ("university-of-wollongong-in-dubai", "uowdubai.ac.ae", "https://www.uowdubai.ac.ae/",
     "https://www.uowdubai.ac.ae/", None),
    ("deakin-university", "deakin.edu.au", "https://www.deakin.edu.au/",
     "https://www.deakin.edu.au/international-students", None),
    ("auckland-university-of-technology", "aut.ac.nz", "https://www.aut.ac.nz/",
     "https://www.aut.ac.nz/international", None),
    ("hanyang-university", "hanyang.ac.kr", "https://www.hanyang.ac.kr/web/eng",
     "https://www.hanyang.ac.kr/web/eng", None),
]

#: Word-boundary patterns. "graduate" as a plain substring matches "under**graduate**", which is how
#: the University of Glasgow's undergraduate page was once recorded as its graduate page.
LEVEL_PATTERNS = (("undergraduate", re.compile(r"undergraduate|bachelor", re.I)),
                  ("graduate", re.compile(r"\bpostgraduate|\bgraduate\b|master", re.I)))

#: A page must *be* an admissions page, not merely mention admissions somewhere: a site root is not
#: evidence that international admissions are open, so no Bangladesh claim may follow from one.
ADMISSIONS_PATH = re.compile(r"admission|apply|application|international|entry|study|entry-requirements",
                             re.I)


def _fetch(url: str) -> dict:
    """Fetch only where the site's robots.txt allows it. Raises when it does not."""
    if not monitor.robots_allowed(url):
        raise PermissionError("robots.txt disallows automated retrieval for this path")
    return monitor.fetch(url)


def _host(url: str) -> str:
    return (urlparse(url).hostname or "").lower().replace("www.", "")


def _flat_name(value: str) -> str:
    return " ".join((value or "").lower().replace("the ", " ").split())


def _host_matches(url: str, expected: str) -> bool:
    host = _host(url)
    return host == expected or host.endswith("." + expected)


def _claim(db, uni, field: str, value: str, url: str, excerpt: str) -> str:
    """Record one NEEDS_REVIEW claim, idempotently, and say whether it was new."""
    existing = (db.query(DataVerification)
                .filter(DataVerification.entity_type == "university",
                        DataVerification.entity_id == uni.id,
                        DataVerification.field_name == field,
                        DataVerification.source_url == url)
                .first())
    if existing is not None:
        return "present"
    db.add(DataVerification(
        entity_type="university", entity_id=uni.id, field_name=field, field_value=value[:4000],
        source_url=url[:600], source_type=SOURCE_TYPE, retrieved_at=NOW, verified_at=None,
        verified_by=None, status="NEEDS_REVIEW"))
    db.flush()
    return "recorded"


def _cycle_candidate(db, uni, claim_url: str, reading: dict) -> str:
    label = reading.get("official_label") or ""
    if not label:
        return "none"
    existing = (db.query(AdmissionCycle)
                .filter(AdmissionCycle.entity_type == "university",
                        AdmissionCycle.entity_id == uni.id,
                        AdmissionCycle.source_url == claim_url,
                        AdmissionCycle.official_label == label)
                .first())
    if existing is not None:
        return "present"
    db.add(AdmissionCycle(
        entity_type="university", entity_id=uni.id, field_name="admissions_page",
        official_label=label, normalized=reading.get("normalized"),
        cycle_format=reading.get("format"), start_year=reading.get("start_year"),
        end_year=reading.get("end_year"), intake=reading.get("intake"),
        round_label=reading.get("round_label"),
        lifecycle=cycles.lifecycle_from_dates(), status=META_CANDIDATE,
        change_kind="CONFLICT" if reading.get("conflict") else "NEW",
        evidence_excerpt=reading.get("evidence_excerpt"), source_url=claim_url,
        retrieved_at=NOW))
    db.flush()
    return "candidate"


def research_one(db, slug: str, expected_host: str, root: str, admissions: str,
                 bangladesh_url: str | None) -> dict:
    uni = db.query(University).filter(University.slug == slug).first()
    if uni is None:
        return {"slug": slug, "state": "not in catalogue"}
    record: dict = {"slug": slug, "name": uni.name, "findings": [], "state": "researched"}
    claims = {"website": "none", "official_name": "none", "admissions": "none",
              "levels": {}, "bangladesh": "none", "cycle": "none"}

    try:
        site = _fetch(root)
    except Exception as exc:                       # noqa: BLE001 - a source problem is a finding
        record.update(state="source unavailable", error=f"{type(exc).__name__}: {exc}")
        return {**record, "claims": claims}

    final_root = site["final_url"]
    if site["status"] >= 400:
        record.update(state=f"source unavailable (HTTP {site['status']})")
        return {**record, "claims": claims}
    if not _host_matches(final_root, expected_host):
        record["findings"].append(f"root redirects to a different host: {final_root}")

    headline, _body = cycles.html_bands(site["text"])
    claims["website"] = _claim(db, uni, "website", final_root, final_root, headline or final_root)
    # The full official name has to appear; matching its first word made "University" enough
    # evidence for any university page in the world.
    stated = _flat_name(uni.name)
    if stated in _flat_name(f"{headline} {site['text']}"):
        claims["official_name"] = _claim(db, uni, "official_name", uni.name, final_root, headline)
    else:
        record["findings"].append("the page does not state the catalogue's full name")

    try:
        page = _fetch(admissions)
    except Exception as exc:                       # noqa: BLE001
        record["findings"].append(f"admissions page unavailable: {type(exc).__name__}")
        page = None

    if page is not None and page["status"] >= 400:
        record["findings"].append(
            f"admissions page answered HTTP {page['status']} "
            f"({'bot protection' if page['status'] == 403 else 'not found'})")
        page = None

    if page is not None:
        # A home page is not an admissions page. Rather than record the site root as one - which
        # makes "the admissions page is X" a claim no source ever made - follow one admissions-looking
        # link from it, and record nothing at all when there is none.
        if urlparse(page["final_url"]).path.rstrip("/") in ("", "/en", "/en/home", "/home"):
            for link in monitor.discover_guides(page["final_url"], page["text"], limit=60):
                path = urlparse(link).path or "/"
                if re.search(r"admission|apply", path, re.I) and _host_matches(link, expected_host):
                    try:
                        candidate = _fetch(link)
                    except Exception:                                  # noqa: BLE001
                        continue
                    if candidate["status"] < 400:
                        page = candidate
                        break
            else:
                record["findings"].append(
                    "no admissions page found from the home page: no admissions claim recorded")
                page = None

    if page is not None:
        final_admissions = page["final_url"]
        if not _host_matches(final_admissions, expected_host):
            record["findings"].append(
                f"admissions redirects to a different host: {final_admissions}")
        else:
            a_head, a_body = cycles.html_bands(page["text"])
            joined = f"{a_head} {a_body}"
            low = joined.lower()
            if any(word in low for word in ("admission", "apply", "application")):
                claims["admissions"] = _claim(
                    db, uni, "admissions_page", final_admissions, final_admissions,
                    a_head[:300] or final_admissions)

                reading = cycles.extract_cycle(a_head, a_body)
                if reading is not None:
                    claims["cycle"] = _cycle_candidate(db, uni, final_admissions, reading)
                    record["findings"].append(
                        f"cycle stated on the page: {reading.get('official_label')!r}")

                bangladesh_mentioned = any(
                    token in low for token in ("bangladesh", "hsc", "higher secondary"))
                record["findings"].append(
                    "page mentions Bangladesh/HSC (for the reviewer, not recorded as a claim - an "
                    "absence is a finding, not evidence)" if bangladesh_mentioned
                    else "no Bangladesh-specific statement on the page (finding only, no claim)")

                claim_url = final_admissions
                if bangladesh_url:
                    try:
                        bd_page = _fetch(bangladesh_url)
                    except Exception:                                   # noqa: BLE001
                        bd_page = None
                    if bd_page is not None and bd_page["status"] < 400:
                        claim_url = bd_page["final_url"]
                        bd_head, bd_body = cycles.html_bands(bd_page["text"])
                        bd_low = f"{bd_head} {bd_body}".lower()
                        if any(t in bd_low for t in ("bangladesh", "hsc", "higher secondary")):
                            record["findings"].append(
                                "country page for Bangladesh exists and names Bangladesh")
                # Campaign 25 removed the Bangladesh row this batch used to write here. A page that
                # says "international applicants may apply" and nothing about Bangladesh is a
                # *finding* for the reviewer, not evidence in the register: the claim's value is an
                # absence, so no reviewer can verify it as a fact, and while it sits at NEEDS_REVIEW
                # it keeps the institution at NEEDS_REVIEW for ever. Absence is represented by having
                # no claim at all, which the eligibility service already reports honestly.
                if bangladesh_url:
                    record["findings"].append(
                        f"Bangladesh-specific official page: {claim_url} (reviewer to read it)")

                used_level_urls: set[str] = set()
                for level, pattern in LEVEL_PATTERNS:
                    wanted = (f"admissions_page_{level}")
                    for link in monitor.discover_guides(final_admissions, page["text"], limit=40):
                        if not pattern.search(link) or link in used_level_urls:
                            continue
                        try:
                            level_page = _fetch(link)
                        except Exception:                               # noqa: BLE001
                            continue
                        if level_page["status"] >= 400 or not _host_matches(
                                level_page["final_url"], expected_host):
                            continue
                        h, b = cycles.html_bands(level_page["text"])
                        if level_page["final_url"] in used_level_urls:
                            break
                        used_level_urls.add(level_page["final_url"])
                        claims["levels"][level] = _claim(
                            db, uni, wanted, level_page["final_url"], level_page["final_url"],
                            h[:300] or level_page["final_url"])
                        break
    db.commit()
    return {**record, "claims": claims}


def main() -> None:
    db = SessionLocal()
    results = []
    try:
        for slug, host, root, admissions, bd_url in TARGETS:
            result = research_one(db, slug, host, root, admissions, bd_url)
            results.append(result)
            print(f"{result['slug']:<46} {result['state']:<40} {result.get('claims')}")
        db.commit()
    finally:
        db.close()
    out = sys.argv[sys.argv.index("--json") + 1] if "--json" in sys.argv else None
    if out:
        with open(out, "w", encoding="utf-8") as handle:
            json.dump(results, handle, indent=2)
        print(f"\nlog written to {out}")


if __name__ == "__main__":
    main()
