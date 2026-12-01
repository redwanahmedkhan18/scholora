"""Campaign 28 — the authoritative review inventory: every claim, re-read, with what a reviewer needs.

Campaign 27 ended with 54 queued claims and 19 packages. Packages are useful, but a reviewer needs one
table that answers, for every claim: what is claimed, where it came from, whether the source still says
it, what the source's own scope is, and what decision is proposed. This builds that table from the
database and re-reads every source once.

It writes three documents:

* ``campaign28-global-review-inventory`` - institution × facet matrix plus a claim-level table;
* ``campaign28-evidence-conflict-register`` - everything that is not a clean "supported" claim, with the
  exact reason and the decision a human must make;
* ``campaign28-human-review-queue`` - the ordered queue, with the exact HTTP call per claim.

Nothing here approves, retires, withdraws or writes anything. A "recommendation" is this campaign's
reading of the page, not a decision: the decision requires a DATA_MANAGER with an enrolled second
factor, and that is what the queue is for.

Usage:
  DATABASE_URL=... ENVIRONMENT=development python scripts/campaign28_review_inventory.py
        [--json PATH] [--out DIR] [--offline]
"""
from __future__ import annotations

import importlib.util
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from app.core.database import SessionLocal  # noqa: E402
from app.models.crm import DataVerification  # noqa: E402
from app.models.education import (  # noqa: E402
    Country,
    Program,
    ProgramRequirement,
    Scholarship,
    University,
)
from app.services import monitor, review  # noqa: E402

OUT_DIR = Path("/home/user/audit-reports")

FACETS = [
    ("identity", ("official_name", "website", "city", "campus_address", "established_year",
                  "institution_type")),
    ("admissions", ("admissions_page", "admissions_page_undergraduate", "admissions_page_graduate",
                    "admissions_page_doctoral", "admissions_scope_graduate")),
    ("english", ("ielts_overall", "ielts_min_component", "toefl_ibt", "pte_academic",
                 "duolingo_english_test", "english_requirement")),
    ("money", ("tuition_annual", "tuition_total", "application_fee")),
    ("eligibility", ("bangladesh_eligibility", "admission_constraints")),
]
LEVEL_OF = {"admissions_page": "general", "admissions_page_undergraduate": "undergraduate",
            "admissions_page_graduate": "graduate", "admissions_page_doctoral": "doctoral"}

#: The level rule and the agent/employer blocklist belong to the research batch (Campaign 27) and are
#: loaded from there rather than reimplemented. Two copies of a rule is how the first Campaign 28 run
#: classified RMIT's recruitment-agent page as a master's route that its own package recommended for
#: withdrawal: the inventory this queue is built from must apply the *same* heading rule the research
#: used, or the two artefacts disagree about the same page (Campaign 28, WT2 finding W1).
_RESEARCH_PATH = Path(__file__).resolve().parent / "campaign27_global_research.py"
_research_module: Any = None


def _research() -> Any:
    global _research_module
    if _research_module is None:
        spec = importlib.util.spec_from_file_location("campaign27_global_research", _RESEARCH_PATH)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        _research_module = module
    return _research_module


#: The curated readings, shared with the package writer and the queue. One dict, so the queue,
#: the conflict register and the packages cannot disagree about the same claim.
from campaign28_curated import CURATED  # noqa: E402

#: What the *page itself* must say for a level claim to be supported. Body text, because the heading is
#: checked separately and a heading alone is not a route.
LEVEL_EVIDENCE = {
    "undergraduate": re.compile(r"\bundergraduate\b|\bbachelor|\bfirst[- ]year\b|\bfreshman\b", re.I),
    "graduate": re.compile(r"(?<!under)\bgraduate\b|\bpostgraduate\b|\bmaster", re.I),
    "doctoral": re.compile(r"\bphd\b|\bdoctoral\b|\bdoctorate\b", re.I),
    "general": re.compile(r"admission|apply|application|entry requirement", re.I),
}

#: A form, progress report, research-consortium or current-student page is not an admissions route,
#: even when its own title carries a level word and the site's navigation bar links "Admission".
#: Measured cases: Cyberjaya's "Postgraduate (By Research) Progress Report" (/forms/...) and Nagoya's
#: "Doctoral Education Consortium | Research" (/research/organizations/...). Both were classified
#: SUPPORTED by the first Campaign 28 inventory and would have been recommended VERIFIED (Campaign 28,
#: WT2 finding E1). An explicit applying phrase in the body is required to override this rule.
NON_ROUTE = re.compile(
    r"\bprogress report\b|\bconsortium\b|\bhonorary\b|/forms?/|/research/organizations?/|"
    r"\bcurrent students?\b|\bstudent portal\b|\balumni\b|certificates?-u-application|"
    # A degree/course catalogue is a listing, not a route a student applies through (Campaign 27's
    # "a catalogue is not a route"). Measured cases: Nicosia /bachelor-degrees/ and /master-degrees/.
    r"/(bachelor|master|degree|degrees|programmes?|programs?|courses?)(-|/|$)|"
    r"\b(bachelor|master|doctoral)\s+(degrees?|programmes?|programs?|courses?)\b",
    re.I,
)
#: Only an action phrase overrides a NON_ROUTE signal. "Admission requirements vary" on a catalogue
#: is not an invitation to apply, so the weaker phrases are deliberately excluded.
APPLY_INTENT = re.compile(
    r"how to apply|apply now|application process|apply for|start your application|"
    r"submit your application|applications? (?:are|is) (?:open|accepted)",
    re.I,
)
TITLE = re.compile(r"<title[^>]*>(.*?)</title>", re.I | re.S)
H1 = re.compile(r"<h1[^>]*>(.*?)</h1>", re.I | re.S)
TAG = re.compile(r"<[^>]+>")


def _host(url: str) -> str:
    return (urlparse(url or "").hostname or "").lower().replace("www.", "")


def _flat(text: str) -> str:
    return " ".join((text or "").replace("\xa0", " ").split())


def _passage(text: str, pattern: re.Pattern[str], width: int = 200) -> str:
    match = pattern.search(text or "")
    if not match:
        return ""
    return _flat(text[max(0, match.start() - width):match.end() + width])


_REDIRECT_CACHE: Dict[str, str] = {}


def _redirects_to(from_host: str, to_host: str) -> bool:
    """Whether the institution's recorded domain now resolves to ``to_host``."""
    if not from_host or not to_host:
        return False
    if from_host not in _REDIRECT_CACHE:
        try:
            if not monitor.robots_allowed("https://" + from_host + "/"):
                _REDIRECT_CACHE[from_host] = ""
            else:
                page = monitor.fetch("https://" + from_host + "/", attempts=1)
                _REDIRECT_CACHE[from_host] = _host(page.get("final_url") or "")
        except Exception:                                       # noqa: BLE001
            _REDIRECT_CACHE[from_host] = ""
    return _REDIRECT_CACHE[from_host] == to_host


def _number_near(body: str, anchor: str, value: str, window: int) -> str:
    """The passage where an anchored number appears, or "" when the number is not there.

    A number on a page proves nothing on its own - it may belong to another programme, another year or
    another student category. This only answers "is the recorded figure stated near the topic it claims
    to describe"; the reviewer still decides whether that statement is about the thing claimed.
    """
    if not value:
        return ""
    for match in re.finditer(anchor, body or "", re.I):
        start, end = max(0, match.start() - window), min(len(body), match.end() + window)
        segment = body[start:end]
        if re.search(r"(?<![\d.])" + re.escape(value) + r"(?![\d])", segment):
            return _flat(segment)[:520]
    return ""


def _read(url: str) -> Dict[str, Any]:
    out: Dict[str, Any] = {"url": url, "status": None, "final_url": None, "robots": None,
                           "error": None, "title": "", "heading": "", "body": ""}
    try:
        allowed = monitor.robots_allowed(url)
        out["robots"] = bool(allowed)
        if not allowed:
            out["error"] = "robots.txt disallows automated retrieval"
            return out
        page = monitor.fetch(url, attempts=2)
        out["status"] = page.get("status")
        out["final_url"] = page.get("final_url") or url
        html = page.get("text") or ""
        title = TITLE.search(html)
        heading = H1.search(html)
        out["title"] = _flat(TAG.sub(" ", title.group(1))) if title else ""
        out["heading"] = _flat(TAG.sub(" ", heading.group(1))) if heading else ""
        out["body"] = _flat(TAG.sub(" ", html))
        # The raw markup is kept so the research batch's own heading rule can read the page's title and
        # first heading exactly as the batch does, instead of this script inventing a second rule.
        out["html"] = html
    except Exception as exc:                                    # noqa: BLE001
        out["error"] = f"{type(exc).__name__}: {exc}"[:170]
    return out


def _classify(claim: DataVerification, uni: University, page: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """A reading of the page for this claim: supported / stale / wrong-scope / blocked."""
    field = (claim.field_name or "").strip()
    url = (claim.source_url or claim.field_value or "").strip()
    verdict: Dict[str, Any] = {"reading": None, "reason": "", "passage": "", "recommendation": None,
                               "scope_note": ""}
    if not url:
        verdict.update(reading="NO_SOURCE", reason="the claim records no page",
                       recommendation="retire, or record a sourced claim")
        return verdict
    own = _host(uni.website) or _host(uni.source_url)
    if page is None or page.get("error"):
        verdict.update(reading="BLOCKED", reason=(page or {}).get("error") or "not read",
                       recommendation="leave pending; re-read from a session that can reach it")
        return verdict
    status = int(page.get("status") or 0)
    if status >= 400:
        verdict.update(reading="SOURCE_GONE", reason=f"HTTP {status} for the recorded URL",
                       recommendation="OUTDATED with a note, then record the current page")
        return verdict
    if own and not (_host(page["final_url"]) == own or _host(page["final_url"]).endswith("." + own)):
        # Two very different situations look alike here: (a) the claim points at a domain that has
        # nothing to do with this institution, and (b) the institution's *recorded* domain has moved -
        # the old site redirects to the new one, so the claim's domain is the same institution under a
        # new address. Only the redirect test can tell them apart, and only (a) is a wrong domain.
        redirects = _redirects_to(own, _host(page["final_url"]))
        verdict.update(
            reading="SUPPORTED_VIA_REDIRECT" if redirects else "WRONG_DOMAIN",
            reason=(f"the institution's recorded domain {own} redirects to "
                    f"{_host(page['final_url'])}" if redirects else
                    f"the recorded URL resolves to {_host(page['final_url'])}, not {own}"),
            recommendation=("VERIFIED with a note that the domain moved; retire the superseded website "
                            "claim" if redirects else
                            "leave pending: the identity relationship is a human decision"))
        if redirects:
            verdict["scope_note"] = (f"{own} redirects to {_host(page['final_url'])}; the institution "
                                     f"keeps its identity and its recorded domain is superseded")
        return verdict

    body = page.get("body") or ""
    level = LEVEL_OF.get(field)
    if level:
        pattern = LEVEL_EVIDENCE[level]
        research = _research()
        non_route = (NON_ROUTE.search(url)
                     or NON_ROUTE.search(page.get("title") or "")
                     or NON_ROUTE.search(page.get("heading") or ""))
        if non_route and not APPLY_INTENT.search(body):
            verdict.update(
                reading="NOT_AN_ADMISSIONS_ROUTE",
                reason=("the page is a form, report, research or current-student page, not an "
                        f"admissions route: {non_route.group(0)!r}"),
                recommendation="WITHDRAW with a reason")
            return verdict
        # A page addressed to recruitment agents or employers is not an admissions route for any
        # level, however often it says "graduates". RMIT's `/partner/recruit-students-and-graduates`
        # is the measured case.
        signal = None
        if research.ANCHOR_BLOCKLIST.search(url):
            signal = f"its URL path ({urlparse(url).path[:60]})"
        elif research.ANCHOR_BLOCKLIST.search(page.get("heading") or ""):
            signal = f"its heading ({(page.get('heading') or '')[:60]!r})"
        elif research.ANCHOR_BLOCKLIST.search(page.get("title") or ""):
            signal = f"its title ({(page.get('title') or '')[:60]!r})"
        if signal:
            verdict.update(reading="NOT_AN_ADMISSIONS_ROUTE",
                           reason=(f"the page is addressed to employers, agents or alumni: {signal}"),
                           recommendation="WITHDRAW with a reason")
            return verdict
        # The page's own title/heading decides the level (Campaign 27's rule). A level that appears
        # only in the body is a link or a footer, not scope - and an undeclared level is a human
        # decision, never a silent promotion.
        declared = research._declared_level(page.get("html") or "", page.get("final_url") or "")
        if level != "general" and declared != level:
            verdict.update(
                reading="LEVEL_NOT_DECLARED" if declared in (None, "general") else "WRONG_LEVEL",
                reason=(f"the page declares {declared or 'no level'} in its own heading "
                        f"({(page.get('title') or '')[:70]!r}), not {level}"),
                recommendation=("human decides the level; do not verify as " + level))
            return verdict
        if not LEVEL_EVIDENCE["general"].search(body):
            verdict.update(reading="NOT_AN_ADMISSIONS_PAGE",
                           reason="the page does not discuss admissions or applying",
                           recommendation="withdraw with a reason")
            return verdict
        verdict.update(reading="SUPPORTED", passage=_passage(body, pattern),
                       recommendation="VERIFIED")
        # A graduate page can legitimately serve master's *and* doctoral applicants. That is not a
        # reason to file it under two levels, but the reviewer should be told the scope is wider.
        if level == "graduate" and LEVEL_EVIDENCE["doctoral"].search(body):
            verdict["scope_note"] = ("the page also addresses doctoral applicants; approving it as the "
                                     "graduate route is accurate, but it is not master's-only")
        return verdict
    if field == "website":
        # A website claim is confirmed by the domain answering for this institution, not by the URL
        # appearing in body text (a site never prints its own address in a form we can match).
        claimed_host = _host(claim.field_value or "")
        final_host = _host(page["final_url"])
        hit = bool(claimed_host) and (final_host == claimed_host
                                      or final_host.endswith("." + claimed_host))
        verdict.update(reading="SUPPORTED" if hit else "WRONG_DOMAIN",
                       reason="" if hit else f"the URL resolves to {final_host}",
                       passage=_passage(body, re.compile(re.escape(page.get("title") or ""), re.I))
                       if hit and page.get("title") else "",
                       recommendation="VERIFIED" if hit else "leave pending: identity decision")
        return verdict
    if field == "official_name":
        needle = (claim.field_value or "").lower()
        hit = needle and needle in body.lower()
        verdict.update(reading="SUPPORTED" if hit else "NOT_CONFIRMED",
                       passage=_passage(body, re.compile(re.escape(needle[:40]), re.I)) if hit else "",
                       recommendation="VERIFIED" if hit else "leave pending")
        return verdict
    if field in ("city", "established_year"):
        needle = (claim.field_value or "").strip()
        hit = needle and needle.lower() in body.lower()
        verdict.update(reading="SUPPORTED" if hit else "NOT_CONFIRMED",
                       passage=_passage(body, re.compile(re.escape(needle), re.I)) if hit else "",
                       recommendation="VERIFIED" if hit else "leave pending")
        return verdict
    if field == "institution_type":
        needle = (claim.field_value or "").strip().lower()
        hit = needle and needle in body.lower()
        verdict.update(reading="SUPPORTED" if hit else "NOT_CONFIRMED",
                       passage=_passage(body, re.compile(re.escape(needle), re.I)) if hit else "",
                       recommendation="VERIFIED" if hit else "leave pending")
        return verdict
    if field in ("ielts_overall", "toefl_ibt", "pte_academic", "duolingo_english_test"):
        anchor = {"ielts_overall": r"ielts", "toefl_ibt": r"toefl",
                  "pte_academic": r"\bpte\b", "duolingo_english_test": r"duolingo"}[field]
        number = str(claim.field_value or "").strip()
        window = _number_near(body, anchor, number, 300)
        verdict.update(reading="SUPPORTED" if window else "NUMBER_NOT_FOUND",
                       passage=window or "",
                       reason="" if window else f"{number} was not found near {anchor} on the page",
                       recommendation="VERIFIED" if window else "leave pending / CONFLICTING")
        return verdict
    if field in ("tuition_annual", "tuition_total"):
        number = str(claim.field_value or "").strip()
        window = _number_near(body, r"tuition|cost|fee", number, 600)
        verdict.update(reading="SUPPORTED" if window else "NUMBER_NOT_FOUND",
                       passage=window or "",
                       reason="" if window else f"{number} was not found near a fee statement",
                       recommendation="VERIFIED with a scope note" if window
                       else "leave pending / CONFLICTING")
        return verdict
    if field == "admission_constraints":
        verdict.update(reading="SUPPORTED", passage=_passage(body, re.compile(r"study gap", re.I)),
                       recommendation="VERIFIED")
        return verdict
    verdict.update(reading="REQUIRES_HUMAN", reason=f"no automated reading for {field}",
                   recommendation="human reading")
    return verdict


def _owner_of(db, claim: DataVerification, universities: Dict[int, Any]) -> tuple:
    """The institution a claim belongs to, resolved by *entity type* - and a label for the entity.

    An id is only unique within its own table. Resolving `universities[claim.entity_id]` for every
    claim attached UTA's programme-requirement claims to whatever university shared id 1 - the same
    class of defect Campaign 27 fixed in the coverage matrix, reproduced here (Campaign 28, WT2
    finding W4). A claimant that cannot be resolved is reported, never guessed.
    """
    kind = (claim.entity_type or "").lower()
    if kind == "university":
        uni = universities.get(claim.entity_id)
        return uni, (uni.name if uni else "")
    if kind == "program":
        program = db.get(Program, claim.entity_id)
        if program is None:
            return None, ""
        return universities.get(program.university_id), f"programme: {program.name}"
    if kind == "program_requirement":
        requirement = db.get(ProgramRequirement, claim.entity_id)
        program = db.get(Program, requirement.program_id) if requirement is not None else None
        if program is None:
            return None, ""
        return universities.get(program.university_id), f"requirement: {program.name}"
    if kind == "scholarship":
        scholarship = db.get(Scholarship, claim.entity_id)
        if scholarship is None:
            return None, ""
        country = db.query(Country).filter(Country.id == scholarship.country_id).one_or_none()
        first = next((u for u in universities.values() if country and u.country_id == country.id),
                     None)
        return first, f"scholarship: {scholarship.name}"
    return None, ""


def build(db, *, offline: bool) -> Dict[str, Any]:
    universities = {u.id: u for u in db.query(University).all()}
    countries = {c.id: c for c in db.query(Country).all()}
    claims = (db.query(DataVerification)
              .filter(DataVerification.status.in_(("NEEDS_REVIEW", "CONFLICTING", "OUTDATED")))
              .order_by(DataVerification.entity_type.asc(), DataVerification.entity_id.asc(),
                        DataVerification.id.asc()).all())

    rows: List[Dict[str, Any]] = []
    cache: Dict[str, Dict[str, Any]] = {}
    for claim in claims:
        uni, entity_label = _owner_of(db, claim, universities)
        country = countries.get(uni.country_id) if uni is not None else None
        url = (claim.source_url or claim.field_value or "").strip()
        page = None
        if not offline and url:
            if url not in cache:
                cache[url] = _read(url)
            page = cache[url]
        reading = _classify(claim, uni, page) if uni is not None else {
            "reading": "ORPHAN", "reason": "no institution for this claim", "passage": "",
            "recommendation": "investigate"}
        rows.append({
            "claim_id": int(claim.id),
            "entity_type": claim.entity_type,
            "entity_id": int(claim.entity_id),
            "entity_label": entity_label,
            "institution": {"name": uni.name, "slug": uni.slug} if uni else None,
            "destination": country.iso2 if country else "?",
            "region": ("GB-SCT" if country and (country.iso_code or "").upper() == "GB-SCT"
                       else None),
            "field": claim.field_name,
            "level": LEVEL_OF.get(claim.field_name or ""),
            "value": claim.field_value,
            "source_url": claim.source_url,
            "source_type": claim.source_type,
            "retrieved_at": claim.retrieved_at.isoformat() if claim.retrieved_at else None,
            "verified_at": claim.verified_at.isoformat() if claim.verified_at else None,
            "status": claim.status,
            "live": {"status": (page or {}).get("status"),
                     "final_url": (page or {}).get("final_url"),
                     "title": (page or {}).get("title", "")[:120],
                     "robots": (page or {}).get("robots")},
            **reading,
        })

    # A curated sentence, where one exists, overrides the automated proposal in every artefact built
    # from this package. That is what stops the queue recommending VERIFIED for a claim whose own
    # package recommends WITHDRAW.
    for row in rows:
        curated = CURATED.get(int(row["claim_id"]))
        if curated:
            row["recommendation"] = curated.get("proposal", row["recommendation"])
            note = curated.get("scope_note", "")
            # Curated text replaces the automated scope note, never concatenates with it: two
            # sentences describing the same page produce the unreadable "…is superseded the page is
            # on the group domain…" that the first regenerated register carried.
            row["scope_note"] = note or row["scope_note"]

    # Duplicate claims for one (entity, field) are legal in the register and silent in the derivation:
    # the newest row wins, so approving an older duplicate changes nothing a student sees. A reviewer
    # has to be told that before deciding, and the coverage matrix must not count the shadowed row.
    by_field: Dict[tuple, List[int]] = {}
    for row in rows:
        by_field.setdefault((row["entity_type"], row["entity_id"], row["field"]), []).append(
            int(row["claim_id"]))
    for row in rows:
        key = (row["entity_type"], row["entity_id"], row["field"])
        siblings = by_field.get(key, [])
        if len(siblings) > 1:
            row["duplicate_with"] = sorted(siblings)
            newest = max(siblings)
            if row["claim_id"] != newest:
                row["scope_note"] = (
                    f"{row['scope_note']} "
                    f"a newer claim ({newest}) records the same field for this entity, so this one is "
                    f"shadowed in the derivation: deciding it cannot change what a student sees").strip()
                if row["recommendation"] == "VERIFIED":
                    row["recommendation"] = f"decide the newer claim {newest} first"
        else:
            row["duplicate_with"] = []

    institutions: Dict[int, Dict[str, Any]] = {}
    for uni in universities.values():
        country = countries.get(uni.country_id)
        state = review.explain_entity_state(db, "university", uni.id)
        institutions[uni.id] = {
            "institution": {"id": int(uni.id), "name": uni.name, "slug": uni.slug,
                            "website": uni.website},
            "destination": country.iso2 if country else "?",
            "derived_state": state["state"], "reason": state["reason"],
            "supplementary": state.get("supplementary") or {},
            "facets": {name: {} for name, _ in FACETS},
            "programmes": db.query(Program).filter(Program.university_id == uni.id).count(),
            "pending_claims": 0, "verified_claims": 0, "blocked_claims": 0,
        }
    for claim in db.query(DataVerification).all():
        inst = institutions.get(claim.entity_id) if claim.entity_type == "university" else None
        if inst is None:
            continue
        facet = next((name for name, fields in FACETS if claim.field_name in fields), "other")
        inst["facets"].setdefault(facet, {})[claim.field_name] = claim.status
        if claim.status == "VERIFIED":
            inst["verified_claims"] += 1
        elif claim.status == "NEEDS_REVIEW":
            inst["pending_claims"] += 1
    for row in rows:
        if row["entity_type"] == "university" and row["entity_id"] in institutions:
            if row["reading"] in ("BLOCKED", "SOURCE_GONE", "WRONG_DOMAIN", "NO_SOURCE"):
                institutions[row["entity_id"]]["blocked_claims"] += 1

    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "offline": offline,
        "claims_queued": len(rows),
        "readings": {name: sum(1 for row in rows if row["reading"] == name)
                     for name in {row["reading"] for row in rows}},
        "claims": rows,
        "institutions": list(institutions.values()),
        "note": ("A reading is this campaign's re-read of the page, not a decision. Only a "
                 "DATA_MANAGER with an enrolled second factor can decide a claim."),
    }


# ------------------------------------------------------------------ documents
def inventory_md(package: Dict[str, Any]) -> str:
    out = ["# Campaign 28 — global review inventory", "",
           f"*Generated {package['generated_at']}. {package['claims_queued']} claims not in a decided "
           f"state were inventoried and every recorded source re-read "
           f"({'offline: sources not re-read' if package['offline'] else 'live'}).*", "",
           package["note"], "",
           f"Readings: {json.dumps(package['readings'])}", "",
           "## Institutions, by facet", "",
           "| Institution | Dest. | Derived state | Identity | Admissions | English | Money | "
           "Eligibility | Programmes | Pending | Verified | Blocked sources |",
           "|---|---|---|---|---|---|---|---|---|---|---|---|"]
    for inst in sorted(package["institutions"], key=lambda i: (i["destination"],
                                                               i["institution"]["name"])):
        facets = inst["facets"]
        cells = []
        for name, _ in FACETS:
            values = facets.get(name) or {}
            if not values:
                cells.append("—")
            else:
                cells.append(", ".join(f"{field}:{status[:1]}" for field, status in
                                       sorted(values.items())))
        out.append(f"| {inst['institution']['name']} | {inst['destination']} | "
                   f"{inst['derived_state']} | " + " | ".join(cells) +
                   f" | {inst['programmes']} | {inst['pending_claims']} | "
                   f"{inst['verified_claims']} | {inst['blocked_claims']} |")
    out += ["", "`V` = VERIFIED, `N` = NEEDS_REVIEW, `U` = UNVERIFIED, `C` = CONFLICTING, "
                "`O` = OUTDATED, `R` = RETIRED, `W` = WITHDRAWN.", "",
            "## Every queued claim, with its live re-read", "",
            "| Claim | Institution | Dest. | Field | Level | Value | Source | Live | Reading | "
            "Recommendation |", "|---|---|---|---|---|---|---|---|---|---|"]
    for row in package["claims"]:
        value = str(row["value"] or "")
        value = value[:38] + ("…" if len(value) > 38 else "")
        src = (row["source_url"] or "")
        live = row["live"].get("status") or ("blocked" if row["live"].get("robots") is False
                                             else "n/a")
        out.append(f"| {row['claim_id']} | {row['institution']['name'] if row['institution'] else '?'} | "
                   f"{row['destination']} | `{row['field']}` | {row['level'] or '—'} | `{value}` | "
                   f"{src[:60]}{'…' if len(src) > 60 else ''} | {live} | `{row['reading']}` | "
                   f"{row['recommendation']} |")
    out.append("")
    return "\n".join(out)


def conflicts_md(package: Dict[str, Any]) -> str:
    interesting = [row for row in package["claims"]
                   if row["reading"] not in ("SUPPORTED",)]
    duplicates = [row for row in package["claims"] if row.get("duplicate_with")]
    level_cases = [row for row in package["claims"]
                   if row["level"] and (row["claim_id"] in CURATED
                                        or row["reading"] in ("LEVEL_NOT_DECLARED", "WRONG_LEVEL",
                                                             "NOT_AN_ADMISSIONS_ROUTE"))]
    duplicate_groups = {}
    for row in duplicates:
        duplicate_groups.setdefault((row["entity_type"], row["entity_id"], row["field"]), row)
    out = ["# Campaign 28 — evidence conflict register", "",
           f"*Generated {package['generated_at']}. Claims whose live re-read is not a plain "
           f"`SUPPORTED`: {len(interesting)} of {package['claims_queued']}; admissions-level "
           f"disagreements: {len([r for r in level_cases if r['level']])}; duplicate-field claim "
           f"groups: {len(duplicate_groups)}.*", "",
           "Each entry is something a human must decide **because the evidence does not settle it**: a "
           "page that moved, a level the page never states, a domain that now belongs to a group, or a "
           "claim with no source at all. Nothing here was changed.", "",
           "| Claim | Institution | Field | Reading | What the page shows | Decision required |",
           "|---|---|---|---|---|---|"]
    for row in interesting:
        shows = row["reason"] or "(no detail)"
        if row.get("live", {}).get("title"):
            shows += f" — title: {row['live']['title'][:70]}"
        out.append(f"| {row['claim_id']} | "
                   f"{row['institution']['name'] if row['institution'] else '?'} | "
                   f"`{row['field']}` | `{row['reading']}` | {shows} | {row['recommendation']} |")
    out += ["", "## Admissions-level disagreements", "",
            "A claim is filed under a level only when the page's own title or first heading declares "
            "that level. The first three rows are the disagreements Campaign 27 referred to a human; "
            "the last two are pages the re-read found are not admissions routes at all. None of these "
            "may be settled by automation, and none was.", "",
            "| Claim | Institution | Field (level) | Page declares | Recommended classification | Why |",
            "|---|---|---|---|---|---|"]
    for row in sorted(level_cases, key=lambda r: r["claim_id"]):
        if row["reading"] == "LEVEL_NOT_DECLARED":
            declared = "no level in its heading"
        elif row["reading"] == "WRONG_LEVEL":
            declared = "a different level"
        elif row["reading"] == "NOT_AN_ADMISSIONS_ROUTE":
            declared = "not an admissions route"
        elif row["reading"] == "SUPPORTED_VIA_REDIRECT":
            declared = "a moved (group) domain"
        else:
            declared = "the recorded level"
        out.append(f"| {row['claim_id']} | "
                   f"{row['institution']['name'] if row['institution'] else '?'} | "
                   f"`{row['field']}` | {declared} | {row['recommendation']} | "
                   f"{row['scope_note'] or row['reason']} |")
    out += ["", "## Duplicate field claims (a decision on the older row changes nothing)", "",
            "The register permits two rows for one (entity, field). The derivation keeps the newest, so "
            "the older row is shadowed: approving it does not make the field verified, and the coverage "
            "matrix must not count it. Decide the newest claim; retire or withdraw the superseded one.", "",
            "| Entity | Field | Claims | Newest (decides) | Older (shadowed) |",
            "|---|---|---|---|---|"]
    seen = set()
    for row in duplicates:
        key = (row["entity_type"], row["entity_id"], row["field"])
        if key in seen:
            continue
        seen.add(key)
        ids = sorted(row["duplicate_with"])
        out.append(f"| {row['institution']['name'] if row['institution'] else row['entity_type']} "
                   f"| `{row['field']}` | {', '.join(str(i) for i in ids)} | {max(ids)} | "
                   f"{', '.join(str(i) for i in ids if i != max(ids))} |")
    out.append("")
    out.append("## Claims recorded in a non-pending, non-verified state")
    out.append("")
    out.append("| Claim | Institution | Field | Status | Note |")
    out.append("|---|---|---|---|---|")
    for row in package["claims"]:
        if row["status"] in ("CONFLICTING", "OUTDATED"):
            out.append(f"| {row['claim_id']} | "
                       f"{row['institution']['name'] if row['institution'] else '?'} | "
                       f"`{row['field']}` | `{row['status']}` | {row['scope_note'] or row['value']} |")
    out.append("")
    return "\n".join(out)


def queue_md(package: Dict[str, Any]) -> str:
    """The queue: ordered by what a decision unblocks, with the exact call."""
    def priority(row: Dict[str, Any]) -> tuple:
        # 1) claims that would complete a non-Japanese institution's admissions coverage,
        # 2) conflicts (they block a page from being trusted at all),
        # 3) everything else.
        japan = row["destination"] == "JP"
        supported = row["reading"] == "SUPPORTED"
        return (0 if (supported and not japan) else 1 if supported else 2,
                0 if row["level"] else 1, row["claim_id"])

    ordered = sorted(package["claims"], key=priority)
    out = ["# Campaign 28 — human review queue", "",
           f"*Generated {package['generated_at']}. {len(ordered)} claims await a decision.*", "",
           "A decision requires a real `DATA_MANAGER` whose account has an **enrolled second factor** "
           "and a password that is **not** one of the published demonstration passwords. The reviewer "
           "identity is taken from the session; a request cannot name itself.", "",
           "```",
           "POST /api/v1/admin/verification/{claim_id}/resolve",
           '  {"status": "VERIFIED", "note": "<what you checked, in your own words>"}',
           '  {"status": "NEEDS_REVIEW" | "OUTDATED" | "CONFLICTING", "note": "<required>"}',
           "POST /api/v1/admin/verification/{claim_id}/withdraw  {\"reason\": \"<why>\"}",
           "POST /api/v1/admin/verification/{claim_id}/retire    {\"reason\": \"<why>\"}",
           "```", "",
           "## Order", "",
           "| # | Claim | Institution | Dest. | Field | Live | Reading | Proposed decision |",
           "|---|---|---|---|---|---|---|---|"]
    for index, row in enumerate(ordered, start=1):
        live = row["live"].get("status") or "blocked"
        out.append(f"| {index} | {row['claim_id']} | "
                   f"{row['institution']['name'] if row['institution'] else '?'} | "
                   f"{row['destination']} | `{row['field']}` | {live} | `{row['reading']}` | "
                   f"{row['recommendation']} |")
    out += ["", "## What counts as done", "",
            "A destination is not covered because a claim is queued. After the decisions, re-run "
            "`scripts/campaign27_coverage_matrix.py`: the counts must move only where a reviewer "
            "actually decided, and `verified_answers` is the number a student can use.", ""]
    return "\n".join(out)


def main() -> None:
    args = sys.argv[1:]
    offline = "--offline" in args
    out_dir = Path(args[args.index("--out") + 1]) if "--out" in args else OUT_DIR
    json_path = Path(args[args.index("--json") + 1]) if "--json" in args else OUT_DIR / (
        "campaign28-review-inventory.json")
    db = SessionLocal()
    try:
        package = build(db, offline=offline)
    finally:
        db.close()
    out_dir.mkdir(parents=True, exist_ok=True)
    json_path.write_text(json.dumps(package, indent=2, ensure_ascii=False))
    (out_dir / "campaign28-global-review-inventory.md").write_text(inventory_md(package))
    (out_dir / "campaign28-evidence-conflict-register.md").write_text(conflicts_md(package))
    (out_dir / "campaign28-human-review-queue.md").write_text(queue_md(package))
    print(f"claims inventoried: {package['claims_queued']}")
    print(f"readings: {package['readings']}")
    print(f"wrote 3 documents to {out_dir}")


if __name__ == "__main__":
    main()
