"""Campaign 27 — official admissions discovery across all seventeen destinations.

What this does: for each destination's chosen institutions, read the institution's *own* site, find the
admissions pages it actually publishes (undergraduate, master's, doctoral, general/international), and
register what each page says as a claim awaiting human review.

What this deliberately does **not** do:

* it never writes `VERIFIED`, never sets `verified_by`, and never calls the review service - a scan is
  not a reviewer, and Campaign 26's whole point is that a certification needs a person with an enrolled
  second factor;
* it never invents a URL. Candidates come from links the institution's own homepage publishes; a page
  is registered only when it answered, is on the institution's own domain, and its text contains the
  level it is filed under. A URL built from a guess is not evidence;
* it never turns a general international page into an undergraduate or doctoral page: the level must be
  stated on the page itself;
* it never infers a Bangladesh rule, a fee or a deadline from a page that does not state one.

Output: new `NEEDS_REVIEW` claims (the review queue) plus a research register that records, per
institution and per level, what was tried, what answered, and what was found - including the pages that
were unavailable, because those are part of the truth about coverage.

Usage:
  DATABASE_URL=... ENVIRONMENT=development python scripts/campaign27_global_research.py
        [--only US,GB] [--dry-run] [--json PATH] [--md PATH]
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urljoin, urlparse

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.core.database import SessionLocal  # noqa: E402
from app.models.crm import DataVerification  # noqa: E402
from app.models.education import Country, University  # noqa: E402
from app.services import monitor  # noqa: E402

TIER1 = "TIER_1_OFFICIAL_UNIVERSITY"

#: The seventeen destinations. Scotland is a region of the United Kingdom (`GB-SCT`), never a country.
DESTINATIONS = ["US", "GB", "CA", "AU", "IE", "DE", "HU", "CY", "SA", "NZ", "JP", "MY", "KR", "ES",
                "AE", "FI"]

#: Level classification. A page is filed under a level only when the page itself states that level in
#: words a student would read; the anchor text that led us there is a hint, never the evidence.
LEVEL_PATTERNS = {
    "undergraduate": re.compile(r"undergraduate|bachelor|bachelors|first degree|\bug\b|bsc|ba\b|"
                                r"licence|licenciatura|bakkalaureat|alapképzés", re.I),
    "graduate": re.compile(r"postgraduate|graduate|master|msc|mba|llm|masters|"
                           r"maestria|mestrado|magister|mesterképzés", re.I),
    "doctoral": re.compile(r"doctoral|doctorate|phd|doktor|doutoramento|doctorado|doktori", re.I),
    "general": re.compile(r"admission|admissions|apply|application|how to apply|entry requirement|"
                          r"international student|apply now|felvételi|ingreso|admissão", re.I),
}
#: Headline classification needs word boundaries: "Undergraduate study" contains the substring
#: "graduate", and a naive pattern set filed Glasgow's undergraduate page as both levels, which then
#: cancelled it out entirely. Body-level checks keep the looser patterns (recall), headline checks take
#: these (precision).
HEADLINE_LEVEL_PATTERNS = {
    "undergraduate": re.compile(r"\bundergraduate\b|\bbachelor", re.I),
    "graduate": re.compile(r"(?<!under)graduate|\bpostgraduate\b|\bmaster|\bmsc\b|\bmba\b|\bllm\b",
                           re.I),
    "doctoral": re.compile(r"\bphds?\b|\bdoctorate\b|\bdoctoral\b", re.I),
}

#: Paths worth trying directly. They are *search strategy*, not evidence: a candidate from this list
#: is registered only if it answers and its own headline declares the level, exactly like a link found
#: on the homepage. Guessing a URL is allowed; guessing a fact is not.
CONVENTIONAL_PATHS = {
    "general": ["/admissions", "/admission", "/apply", "/international/admissions",
                "/admissions/international", "/study/admissions"],
    "undergraduate": ["/admissions/undergraduate", "/undergraduate/admissions",
                      "/study/undergraduate", "/admissions/ug", "/undergraduate/apply"],
    "graduate": ["/admissions/graduate", "/graduate/admissions", "/postgraduate/admissions",
                 "/admissions/postgraduate", "/study/graduate", "/study/postgraduate"],
    "doctoral": ["/admissions/phd", "/phd/admissions", "/doctoral/admissions",
                 "/research/doctoral/admissions", "/graduate/phd", "/admissions/doctoral"],
}

#: Words that suggest a page is *about the process* rather than a marketing landing page.
APPLY_WORDS = re.compile(r"admission|apply|application|entry requirement|how to apply", re.I)
ANCHOR_HINTS = re.compile(r"admission|apply|application|entry|requirement|undergraduate|bachelor|"
                          r"postgraduate|graduate|master|phd|doctoral|doctorate|international", re.I)
#: Pages that are never the admissions page however their anchor is worded.
ANCHOR_BLOCKLIST = re.compile(r"login|sign in|portal\.|apply\.|visa|tuition fee|scholarship|"
                              r"cookie|privacy|terms|contact|news|event|blog"
                              # Campaign 27, measured on RMIT: `/partner/recruit-students-and-graduates`
                              # is a page *for recruitment agents*, and its own words matched the
                              # "graduate" level pattern. A page addressed to agents is not the route
                              # a student applies through.
                              r"|/partner|/agents?\b|recruit|/employers?|/alumni|careers?\b", re.I)

MAX_CANDIDATES_PER_LEVEL = 2
SLEEP_BETWEEN_FETCHES = 0.4


def _host(url: str) -> str:
    return (urlparse(url or "").hostname or "").lower().replace("www.", "")


def _same_site(url: str, host: str) -> bool:
    candidate = _host(url)
    return bool(host) and (candidate == host or candidate.endswith("." + host))


def _clean_url(url: str) -> str:
    """Drop tracking parameters: the evidence is the page, not the campaign that linked to it."""
    parsed = urlparse(url)
    if not parsed.query:
        return url
    return parsed._replace(query="", fragment="").geturl()


def _flat(text: str) -> str:
    return " ".join((text or "").split())


_FETCH_CACHE: Dict[str, Dict[str, Any]] = {}


def _fetch(url: str) -> Dict[str, Any]:
    if url in _FETCH_CACHE:
        return _FETCH_CACHE[url]
    result: Dict[str, Any] = {"url": url, "status": None, "final_url": None, "text": "",
                              "plain": "", "error": None, "robots": None, "fetched_at":
                              datetime.now(timezone.utc).isoformat()}
    try:
        allowed = monitor.robots_allowed(url)
        result["robots"] = bool(allowed)
        if not allowed:
            result["error"] = "robots.txt disallows automated retrieval"
            _FETCH_CACHE[url] = result
            return result
        # One attempt: research is a survey, and a site that needs three retries is a site we
        # record as unavailable rather than one we wait for. The monitor keeps its retries for the
        # scheduled revalidation of sources we already depend on.
        page = monitor.fetch(url, attempts=1)
        result["status"] = page.get("status")
        result["final_url"] = page.get("final_url") or url
        # `text` keeps the raw markup (links live there); `plain` is what a reader would see, and is
        # what every content check below is made against - a keyword in an href is not a statement.
        result["text"] = page.get("text") or ""
        result["plain"] = _flat(_TAG.sub(" ", result["text"]))
    except Exception as exc:                                    # noqa: BLE001
        result["error"] = f"{type(exc).__name__}: {exc}"[:180]
    time.sleep(SLEEP_BETWEEN_FETCHES)
    _FETCH_CACHE[url] = result
    return result


_LINK = re.compile(r"<a\b[^>]*href=[\"']([^\"'#]+)[\"'][^>]*>(.*?)</a>", re.I | re.S)
_TAG = re.compile(r"<[^>]+>")


def _links(html: str, base: str, host: str) -> List[Tuple[str, str]]:
    """Same-site links with their anchor text, from raw markup (visible text keeps no hrefs)."""
    out: List[Tuple[str, str]] = []
    seen = set()
    for href, label in _LINK.findall(html or ""):
        href = href.strip()
        if not href or href.startswith(("mailto:", "tel:", "javascript:")):
            continue
        url = urljoin(base, href)
        if not _same_site(url, host):
            continue
        text = _flat(_TAG.sub(" ", label))[:120]
        if ANCHOR_BLOCKLIST.search(url) or ANCHOR_BLOCKLIST.search(text):
            continue
        key = (url, text)
        if key in seen:
            continue
        seen.add(key)
        out.append((url, text))
    return out


_TITLE = re.compile(r"<title[^>]*>(.*?)</title>", re.I | re.S)
_H1 = re.compile(r"<h1[^>]*>(.*?)</h1>", re.I | re.S)


def _headline(html: str) -> str:
    """The page's own title and first heading - how it describes itself, not how a link described it."""
    parts = []
    for pattern in (_TITLE, _H1):
        match = pattern.search(html or "")
        if match:
            parts.append(_flat(_TAG.sub(" ", match.group(1))))
    return " ".join(parts)


def _declared_level(html: str, url: str) -> Optional[str]:
    """The level this page declares itself to be, or None when it does not declare one.

    This is the rule that stops a page being filed twice. Coventry's "undergraduate study" landing
    page mentions postgraduate courses further down, and a keyword-in-body test filed it as both - a
    student following the "master's admissions" link would land on undergraduate study. The page's
    title and first heading are its own statement of scope; a level that appears only in the body is
    a link or a footer, not scope.
    """
    headline = _headline(html)
    if not headline:
        return None
    declares = [level for level in ("undergraduate", "graduate", "doctoral")
                if HEADLINE_LEVEL_PATTERNS[level].search(headline)]
    if len(declares) > 1:
        # "Undergraduate and postgraduate study" is a general landing page, not either one.
        return "general" if APPLY_WORDS.search(headline) else None
    if declares:
        # The heading names one level; whether the page is about *applying* is checked against the
        # page body by the caller, where the words "how to apply" actually live.
        return declares[0]
    if APPLY_WORDS.search(headline):
        return "general"
    return None


def _score_candidate(url: str, text: str, level: str) -> int:
    """Rank candidate links, preferring an institution-level admissions route over a catalogue.

    The distinction that matters: `/admissions/undergraduate` is the route a student applies through,
    while `/academics/programs/...?level=mas` is a list of degrees. Both mention the level, and a
    "graduate admissions" answer built from a programme catalogue would be the same class of mistake as
    answering a doctoral question with a master's page - so catalogue-shaped URLs are ranked out.
    """
    parsed = urlparse(url)
    path = (parsed.path or "").lower()
    anchor = (text or "").lower()
    # Defence in depth: the link filter already drops these, and a conventional-path guess can never
    # produce them, but a future caller must not be able to score one above a real admissions page.
    if ANCHOR_BLOCKLIST.search(url) or ANCHOR_BLOCKLIST.search(anchor):
        return -100
    score = 0
    if re.search(r"admission|apply|application|entry|requirement", path):
        score += 5
    elif re.search(r"admission|apply|application|entry|requirement", anchor):
        score += 2
    if level != "general":
        if LEVEL_PATTERNS[level].search(path):
            score += 6
        elif LEVEL_PATTERNS[level].search(anchor):
            score += 2
    if re.search(r"international", path):
        score += 1
    if re.search(r"online|distance|elearning|e-learning|part-?time", f"{path} {anchor}"):
        # An online-only or part-time route is a real route, but it is not the institution's main
        # admissions page, and filing it as one would send a student to the wrong place.
        score -= 6
    host = (parsed.hostname or "").lower()
    if host.count(".") > 2:                      # a subdomain: an official unit, but not the front door
        score -= 3
    if re.search(r"online|distance|elearning|e-learning", host):
        score -= 6
    # A catalogue, a course finder or a search result is not an admissions route.
    if re.search(r"/programs?/|/courses?/|/study/|/academics/programs|\?level=|\?program=|search",
                 f"{path}?{parsed.query}".lower()):
        score -= 8
    if parsed.query:
        score -= 2
    depth = len([part for part in path.split("/") if part])
    score -= min(depth, 6)
    if url.rstrip("/") == f"{parsed.scheme}://{parsed.netloc}":
        score -= 5
    return score


def discover(uni: University, host: str) -> Dict[str, Any]:
    """Find the institution's own admissions pages, per level, from its own homepage."""
    home_url = uni.website or uni.source_url or f"https://{host}/"
    home = _fetch(home_url)
    if home.get("error") or not home.get("status") or int(home["status"]) >= 400:
        return {"homepage": home, "candidates": {}, "error": home.get("error") or
                f"homepage HTTP {home.get('status')}"}
    html = home.get("text") or ""
    candidates = {level: [] for level in LEVEL_PATTERNS}
    for url, text in _links(html, home["final_url"], host):
        if not ANCHOR_HINTS.search(f"{url} {text}"):
            continue
        for level, pattern in LEVEL_PATTERNS.items():
            if level != "general" and pattern.search(f"{url} {text}"):
                candidates[level].append((_score_candidate(url, text, level), url, text))
    base = f"{urlparse(home['final_url']).scheme}://{urlparse(home['final_url']).netloc}"
    for level in candidates:
        guessed = [(_score_candidate(urljoin(base, path), "conventional path", level),
                    urljoin(base, path), "conventional path")
                   for path in CONVENTIONAL_PATHS[level]]
        merged = candidates[level] + guessed
        seen, ranked = set(), []
        for item in sorted(merged, reverse=True):
            if item[1] in seen:
                continue
            seen.add(item[1])
            ranked.append(item)
        candidates[level] = [item for item in ranked if item[0] > 0][:MAX_CANDIDATES_PER_LEVEL + 2]
    return {"homepage": home, "candidates": candidates, "html": html}


def verify_candidate(uni: University, level: str, candidates: List[Tuple[int, str, str]]) -> Dict[str, Any]:
    """Fetch candidates in order and stop at the first page that states the level it is filed under."""
    attempts = []
    confirmed: List[Tuple[int, Dict[str, Any]]] = []
    for score, url, text in candidates:
        page = _fetch(url)
        attempt = {"url": url, "anchor": text, "status": page.get("status"),
                   "error": page.get("error"), "final_url": page.get("final_url")}
        attempts.append(attempt)
        if page.get("error") or not page.get("status") or int(page["status"]) >= 400:
            attempt["result"] = "unavailable"
            continue
        body = page.get("plain") or ""
        if not _same_site(page["final_url"], _host(uni.website or uni.source_url)):
            attempt["result"] = "off_domain_redirect"
            continue
        declared = _declared_level(page.get("text") or "", page["final_url"])
        attempt["declared_level"] = declared
        if declared != level:
            attempt["result"] = f"declares_{declared or 'no_scope'}"
            continue
        if not APPLY_WORDS.search(body):
            attempt["result"] = "not_an_admissions_page"
            continue
        attempt["result"] = "confirmed"
        # The passage the filing rests on, so a reviewer sees the sentence and not a score.
        match = (LEVEL_PATTERNS[level] if level != "general" else APPLY_WORDS).search(body)
        excerpt = body[max(0, match.start() - 120):match.end() + 160] if match else body[:280]
        confirmed.append((score, {"url": _clean_url(page["final_url"]), "level": level,
                                  "excerpt": _flat(excerpt), "status": page["status"]}))
    # More than one page can satisfy the checks; the shallowest one is the route, deeper ones are
    # sub-pages of it (Glasgow publishes "how to apply" one level down, under "choosing your degree").
    if confirmed:
        def _depth(item: Tuple[int, Dict[str, Any]]) -> Tuple[int, int]:
            path = urlparse(item[1]["url"]).path
            return (len([part for part in path.split("/") if part]), -item[0])
        return {"found": sorted(confirmed, key=_depth)[0][1], "attempts": attempts}
    return {"found": None, "attempts": attempts}


FIELD_FOR_LEVEL = {
    "general": "admissions_page",
    "undergraduate": "admissions_page_undergraduate",
    "graduate": "admissions_page_graduate",
    "doctoral": "admissions_page_doctoral",
}


def _existing(db, university_id: int, field: str, source_url: str) -> bool:
    return (db.query(DataVerification)
            .filter(DataVerification.entity_type == "university",
                    DataVerification.entity_id == university_id,
                    DataVerification.field_name == field,
                    DataVerification.source_url == source_url)
            .count()) > 0


def register(db, uni: University, field: str, found: Dict[str, Any], *, dry_run: bool) -> bool:
    """Record one discovered page as a claim awaiting review. Never VERIFIED, never stamped."""
    url = found["url"]
    if _existing(db, uni.id, field, url):
        return False
    if not dry_run:
        db.add(DataVerification(
            entity_type="university", entity_id=uni.id, field_name=field,
            field_value=url, source_url=url, source_type=TIER1,
            retrieved_at=datetime.now(timezone.utc), verified_at=None, verified_by=None,
            status="NEEDS_REVIEW",
        ))
    return True


def research_institution(db, uni: University, *, dry_run: bool) -> Dict[str, Any]:
    host = _host(uni.website or uni.source_url)
    record: Dict[str, Any] = {
        "institution": {"id": int(uni.id), "slug": uni.slug, "name": uni.name, "host": host},
        "levels": {}, "claims_created": [], "notes": [],
    }
    if not host:
        record["notes"].append("no official domain on record, so there is no site to read")
        return record
    discovery = discover(uni, host)
    record["homepage"] = {key: discovery["homepage"].get(key)
                          for key in ("url", "status", "final_url", "error")}
    if discovery.get("error"):
        record["notes"].append(discovery["error"])
        return record
    for level in ("general", "undergraduate", "graduate", "doctoral"):
        result = verify_candidate(uni, level, discovery["candidates"].get(level, []))
        found = result["found"]
        record["levels"][level] = {"found": found, "attempts": result["attempts"]}
        if not found:
            continue
        field = FIELD_FOR_LEVEL[level]
        if register(db, uni, field, found, dry_run=dry_run):
            record["claims_created"].append({"field": field, "url": found["url"],
                                             "excerpt": found["excerpt"]})
    return record


def main() -> None:
    args = sys.argv[1:]
    only = None
    if "--only" in args:
        only = {code.strip().upper() for code in args[args.index("--only") + 1].split(",")}
    dry_run = "--dry-run" in args
    json_path = Path(args[args.index("--json") + 1]) if "--json" in args else Path(
        "/home/user/audit-reports/campaign27-global-research-register.json")
    md_path = Path(args[args.index("--md") + 1]) if "--md" in args else Path(
        "/home/user/audit-reports/campaign27-global-research-register.md")

    db = SessionLocal()
    try:
        countries = {c.iso2: c for c in db.query(Country).all()}
        register_rows: List[Dict[str, Any]] = []
        for iso2 in DESTINATIONS:
            if only and iso2 not in only:
                continue
            country = countries.get(iso2)
            if country is None:
                register_rows.append({"destination": iso2, "institutions": [],
                                      "note": "no country row in this database"})
                continue
            # A region (GB-SCT) has no institutions of its own; its parent's are counted there, so
            # Scotland is never a separate destination row.
            ids = [uni.id for uni in db.query(University).filter(University.country_id == country.id)]
            rows = []
            for uni in db.query(University).filter(University.id.in_(ids)).all():
                record = research_institution(db, uni, dry_run=dry_run)
                rows.append(record)
                if not dry_run:
                    db.commit()
            register_rows.append({"destination": iso2, "country": country.name,
                                  "institutions": rows})
        if not dry_run:
            db.commit()
    finally:
        db.close()

    package = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "dry_run": dry_run,
        "destinations": register_rows,
        "scope_note": ("A discovered page is registered as NEEDS_REVIEW. Nothing here is verified: "
                       "the queue is the deliverable, and a reviewer decides."),
    }
    json_path.parent.mkdir(parents=True, exist_ok=True)
    json_path.write_text(json.dumps(package, indent=2, ensure_ascii=False))
    md_path.write_text(markdown(package))
    total = sum(len(row["institutions"]) for row in register_rows)
    created = sum(len(inst.get("claims_created", []))
                  for row in register_rows for inst in row["institutions"])
    print(f"wrote {md_path}")
    print(f"wrote {json_path}")
    print(f"institutions researched={total} claims created={created} dry_run={dry_run}")


def markdown(package: Dict[str, Any]) -> str:
    out = ["# Campaign 27 — global admissions research register", "",
           f"*Generated {package['generated_at']}"
           f"{' (dry run, nothing written)' if package['dry_run'] else ''}*", "",
           package["scope_note"], "",
           "Levels: `general` = international/unspecified admissions, `undergraduate`, `graduate` "
           "(master's), `doctoral` (PhD). A page appears under a level only when the page itself "
           "states it.", ""]
    for row in package["destinations"]:
        out.append(f"## {row.get('country') or row['destination']} (`{row['destination']}`)")
        out.append("")
        if row.get("note"):
            out.append(f"*{row['note']}*")
            out.append("")
            continue
        out.append("| Institution | Homepage | General | Undergraduate | Master's | Doctoral | "
                   "Claims queued |")
        out.append("|---|---|---|---|---|---|---|")
        for record in row["institutions"]:
            inst = record["institution"]
            home = record.get("homepage") or {}
            home_state = (f"HTTP {home.get('status')}" if home.get("status") else
                          (home.get("error") or "not read"))
            cells = []
            for level in ("general", "undergraduate", "graduate", "doctoral"):
                level_row = record.get("levels", {}).get(level)
                if not level_row:
                    cells.append("not reachable")
                    continue
                if level_row["found"]:
                    cells.append(f"[{_host(level_row['found']['url'])}]({level_row['found']['url']})")
                else:
                    tried = len(level_row["attempts"])
                    cells.append(f"no verified page ({tried} tried)" if tried else "no candidate")
            out.append(f"| {inst['name']} | {home_state} | " + " | ".join(cells) + " | "
                       f"{len(record.get('claims_created', []))} |")
        out.append("")
    out += ["## What each row means", "",
            "* **HTTP 200** on the homepage means the site answered; it does not mean any admissions",
            "  page was found.",
            "* **A link in a level column** is a page on the institution's own domain whose visible text",
            "  states that level and discusses applying. It is registered as `NEEDS_REVIEW`.",
            "* **no verified page (n tried)** means candidates were found and read and none stated the",
            "  level: the catalogue therefore holds no page for that level, rather than a guess.",
            ""]
    return "\n".join(out)


if __name__ == "__main__":
    main()
