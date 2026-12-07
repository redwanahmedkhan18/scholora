"""Prepare the existing catalogue for human evidence review.

**What was missing.** The review workflow was complete — a queue, per-field decisions, withdrawal,
retirement, audit, and an MFA-bound reviewer role — but it had almost nothing to review: three rows
in `data_verifications` against 23 universities, 55 programmes, 55 requirement sets and 15
scholarships. Nothing turned a catalogue row into a *claim with a source*, so a reviewer had no
starting point.

**What this module does.** For one institution it walks from the university's own official website,
finds the pages that a human would open (admissions, tuition, scholarships, deadlines), captures a
fingerprint of each page as evidence, and writes *candidate claims* — always `NEEDS_REVIEW`, never
`VERIFIED` — that point at the page and the snapshot that support them.

**What it deliberately never does.**

* It never approves anything. There is no code path here that writes `VERIFIED`; the only way a
  claim becomes verified is an authorised human calling ``POST /verification/{id}/resolve``.
* It never invents a URL. The only seed is the university's own catalogue ``website``; every other
  URL is a link *found on that site*. A path is never constructed from a domain plus a guess.
* It never proposes Bangladesh eligibility. That axis is listed in ``NEVER_AUTO`` and no code path
  produces a claim for it, because a general international-admissions page does not establish it.
* It never widens scope: a programme claim stays on its programme, a degree-level claim keeps its
  level, and a university-wide page is not allowed to certify a programme-specific figure.

Everything is bounded: a page budget per institution, a bounded excerpt, and a delay between
requests so that preparing 23 institutions is polite to 23 third-party servers.
"""
from __future__ import annotations

import hashlib
import logging
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.crm import DataVerification, SourceCheck
from app.models.cycle import SourceSnapshot
from app.models.education import Program, ProgramRequirement, University

log = logging.getLogger(__name__)

#: Page kinds worth opening for an admissions decision. ``programs``/``scholarships`` are searched
#: for too, but only the four below can attest a catalogue figure.
PAGE_CATEGORIES = ("entry_requirements", "tuition", "scholarships", "deadlines", "programmes")

#: Axes no machine may propose. Bangladesh eligibility is established only from an institution's own
#: statement about Bangladeshi applicants; a general international page is not evidence for it, and
#: inferring it is exactly the failure the platform is built to avoid.
NEVER_AUTO = ("bangladesh_eligibility",)

#: When a first pass finds courses but not the page that actually decides an application, the crawl
#: asks for that page directly. These are the categories a student's eligibility depends on, in the
#: order they must be searched, and each extra pass is a separate, small page budget.
FOCUS_ORDER = ("entry_requirements", "tuition", "deadlines", "scholarships")
FOCUS_BUDGET = 4

#: URL/title markers per page kind. Specific markers outrank generic ones, because a generic word
#: can appear on any page under a parent: ``/admissions/apply/fee-waivers`` is a fee page, not
#: an admissions-requirements page, and ``/study/fees`` is a fee page, not a course listing.
#: Non-English markers are here because the platform answers for 17 destination scopes: a
#: monolingual matcher silently finds nothing on a Hungarian, German, Spanish, Korean or Japanese
#: site, which is exactly what the first measurement showed.
_SPECIFIC_MARKERS: Tuple[Tuple[str, str], ...] = (
    ("entry_requirements", "entry-requirement"), ("entry_requirements", "entry_requirement"),
    ("entry_requirements", "entryrequirements"), ("entry_requirements", "admission-requirement"),
    ("entry_requirements", "admissions-requirement"), ("entry_requirements", "admission-criteria"),
    ("entry_requirements", "requirement"), ("entry_requirements", "eligib"),
    ("entry_requirements", "ielts"), ("entry_requirements", "toefl"),
    ("entry_requirements", "english-language"), ("entry_requirements", "english-requirement"),
    ("entry_requirements", "zulassung"), ("entry_requirements", "felveteli"),
    ("entry_requirements", "felvételi"), ("entry_requirements", "requisitos"),
    ("entry_requirements", "admision"), ("entry_requirements", "admisión"),
    ("entry_requirements", "ingreso"), ("entry_requirements", "iphak"),
    ("tuition", "tuition"), ("tuition", "fee"), ("tuition", "fees"), ("tuition", "cost"),
    ("tuition", "afford"), ("tuition", "pricing"), ("tuition", "studienkosten"),
    ("tuition", "gebuhren"), ("tuition", "gebühren"), ("tuition", "koltseg"),
    ("tuition", "coste"), ("tuition", "arancel"),
    ("scholarships", "scholarship"), ("scholarships", "bursary"),
    ("scholarships", "financial-aid"), ("scholarships", "financialaid"),
    ("scholarships", "stipendium"), ("scholarships", "osztondij"),
    ("scholarships", "beca"), ("scholarships", "becas"),
    ("deadlines", "deadline"), ("deadlines", "intake"), ("deadlines", "closing-date"),
    ("deadlines", "application-date"), ("deadlines", "apply-by"),
    ("deadlines", "bewerbungsfrist"), ("deadlines", "jelentkezesi"),
    ("deadlines", "admissions-calendar"),
)

#: Generic container words: worth reading, but never enough to beat a specific marker.
_GENERIC_MARKERS: Tuple[Tuple[str, str], ...] = (
    ("entry_requirements", "admission"), ("entry_requirements", "apply"),
    ("entry_requirements", "bewerbung"), ("entry_requirements", "apply-now"),
    ("tuition", "finance"), ("tuition", "funding-fees"),
    ("scholarships", "funding"), ("scholarships", "stipend"),
    ("programmes", "courses"), ("programmes", "course"), ("programmes", "programmes"),
    ("programmes", "programs"), ("programmes", "study"), ("programmes", "degree"),
    ("programmes", "studium"), ("programmes", "kepzes"), ("programmes", "képzés"),
    ("programmes", "estudios"), ("programmes", "pregrado"), ("programmes", "postgrado"),
    ("programmes", "gakubu"), ("programmes", "hakgwa"),
)

_WEIGHT = {**{m: 3 for _c, m in _SPECIFIC_MARKERS}, **{m: 1 for _c, m in _GENERIC_MARKERS}}
_OWNER = {**{m: c for c, m in _SPECIFIC_MARKERS}, **{m: c for c, m in _GENERIC_MARKERS}}

#: Order used only to break an exact tie.
_CATEGORY_ORDER = ("entry_requirements", "tuition", "scholarships", "deadlines", "programmes")

#: Stable, explicit outcomes for one page. ``POLICY_BLOCKED`` is our own decision not to read a page
#: (robots.txt); it is not the network's fault and must not look like one.
OK = "OK"
ACCESS_DENIED = "ACCESS_DENIED"
HTTP_ERROR = "HTTP_ERROR"
NETWORK_FAILURE = "NETWORK_FAILURE"
POLICY_BLOCKED = "POLICY_BLOCKED"
INVALID_URL = "INVALID_URL"

_EXCERPT_LIMIT = 600


@dataclass
class PageEvidence:
    """One fetched official page, with the fingerprint that makes it evidence."""

    category: str
    url: str
    outcome: str
    http_status: Optional[int] = None
    title: str = ""
    content_hash: Optional[str] = None
    text_hash: Optional[str] = None
    byte_size: Optional[int] = None
    excerpt: Optional[str] = None
    fetched_at: Optional[datetime] = None
    claims: List[Dict[str, Any]] = field(default_factory=list)

    @property
    def ready(self) -> bool:
        """A page is reviewable when it was read *and* there is something to review."""
        return self.outcome == OK and bool(self.claims)

    def as_dict(self) -> Dict[str, Any]:
        return {
            "category": self.category, "url": self.url, "outcome": self.outcome,
            "http_status": self.http_status, "title": self.title[:160],
            "content_hash": self.content_hash, "text_hash": self.text_hash,
            "byte_size": self.byte_size, "fetched_at": _iso(self.fetched_at),
            "excerpt": self.excerpt, "claims": len(self.claims), "ready": self.ready,
        }


def _iso(value: Optional[datetime]) -> Optional[str]:
    return value.replace(tzinfo=None).isoformat() if value else None


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


# --------------------------------------------------------------------- addressing
def official_start(university: University) -> Optional[str]:
    """The institution's own homepage, from the catalogue — never a constructed path.

    Returning ``None`` rather than guessing is the point: a fabricated ``domain+"/admissions"`` is
    how a plausible-looking but wrong citation gets created.
    """
    raw = (getattr(university, "website", "") or "").strip()
    if not raw.startswith(("http://", "https://")):
        return None
    host = re.sub(r"^https?://", "", raw).split("/")[0].strip().lower()
    return f"https://{host}" if host.count(".") >= 1 else None


def classify(url: str, title: str = "") -> Optional[str]:
    """Which review category a discovered page belongs to, from its URL and title only.

    Scored, not first-match: a specific marker (``fee``, ``requirement``, ``scholarship``) outranks a
    generic one (``apply``, ``study``), so a fee page nested under ``/admissions/apply`` keeps its
    real category instead of inheriting its parent's.
    """
    haystack = f"{url} {title}".lower()
    scores: Dict[str, int] = {}
    for marker, weight in _WEIGHT.items():
        if marker in haystack:
            category = _OWNER[marker]
            scores[category] = scores.get(category, 0) + weight
    if not scores:
        return None
    best = max(scores.values())
    tied = [c for c in _CATEGORY_ORDER if scores.get(c) == best]
    return tied[0] if tied else None


def _outcome_of(page: Any) -> Tuple[str, Optional[int]]:
    """Translate an ``extraction.Page`` status into this module's vocabulary."""
    status = str(getattr(page, "status", "") or "")
    if status == "OK":
        # ``extraction.Page`` collapses every 2xx to OK and does not keep the code, so record the
        # code the fetch implied rather than leaving the evidence without one.
        return OK, getattr(page, "http_status", None) or 200
    if status == "BLOCKED_BY_ROBOTS":
        return POLICY_BLOCKED, None
    match = re.match(r"^HTTP_(\d{3})$", status)
    if match:
        code = int(match.group(1))
        return (ACCESS_DENIED if code in (401, 403, 406, 429) else HTTP_ERROR), code
    if status.startswith("ERROR_"):
        return NETWORK_FAILURE, None
    if status.startswith("BLOCKED_"):
        return POLICY_BLOCKED, None
    return NETWORK_FAILURE, None


# ------------------------------------------------------------------ claim building
def _requirement_claims(db: Session, university: University, url: str) -> List[Dict[str, Any]]:
    """Programme-requirement figures this institution's programmes record.

    Each claim keeps its *own* programme and requirement row: a university-wide admissions page can
    support a figure only for the programme whose requirement row records it, and the reviewer is
    asked to confirm exactly that pairing.
    """
    out: List[Dict[str, Any]] = []
    rows = db.execute(
        select(ProgramRequirement)
        .join(Program, ProgramRequirement.program_id == Program.id)
        .where(Program.university_id == university.id, Program.is_published.is_(True))
    ).scalars().all()
    for req in rows:
        for field_name, value in (("ielts_overall", req.ielts_overall),
                                  ("toefl_ibt", req.toefl_ibt),
                                  ("min_cgpa", req.min_cgpa)):
            if value in (None, "", 0):
                continue
            out.append({"entity_type": "program_requirement", "entity_id": req.id,
                        "field_name": field_name, "field_value": str(value), "source_url": url})
    return out


def _tuition_claims(db: Session, university: University, url: str) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    rows = db.execute(
        select(Program).where(Program.university_id == university.id,
                              Program.is_published.is_(True))
    ).scalars().all()
    for program in rows:
        if program.tuition_annual:
            out.append({"entity_type": "program", "entity_id": program.id,
                        "field_name": "tuition_annual",
                        "field_value": str(program.tuition_annual), "source_url": url})
    return out


def claims_for(db: Session, university: University, category: str) -> List[Dict[str, Any]]:
    """Catalogue figures a page of this kind could attest. Never includes a NEVER_AUTO axis."""
    if category == "entry_requirements":
        return _requirement_claims(db, university, "")
    if category == "tuition":
        return _tuition_claims(db, university, "")
    # deadlines: no approved cycle exists to attest, and scholarships are provider-scoped, so a
    # discovered page yields no candidate figure. Returning nothing is the honest answer.
    return []


# ------------------------------------------------------------------- preparation
def prepare(db: Session, university: University, *, persist: bool = False,
            discover_fn: Optional[Any] = None, now: Optional[datetime] = None,
            max_pages: int = 6, pause: float = 0.0, focused: bool = True) -> Dict[str, Any]:
    """Discover, fetch and fingerprint this institution's official pages.

    ``persist=False`` (the default) performs **no database write at all**: it is the audit mode, and
    the only mode this campaign runs against production data.

    ``focused`` adds one targeted search per category the first pass missed (see ``FOCUS_ORDER``).
    Measured against the live sites, a single two-level crawl spends its whole page budget on course
    listings and fee pages and never reaches the entry-requirements page — the one a Bangladeshi
    applicant actually needs — so the budget is spent deliberately instead.
    """
    start = official_start(university)
    stamp = now or _now()
    if not start:
        return {"university_id": university.id, "university": university.name,
                "start_url": None, "outcome": "NO_OFFICIAL_START", "pages": [], "claims": 0}

    if discover_fn is None:
        from app.services import extraction
        discover_fn = extraction.discover

    pages: List[PageEvidence] = []
    seen: set[str] = set()

    def walk(intents: Sequence[str], budget: int) -> List[Any]:
        try:
            return discover_fn(start, intents=intents, max_pages=budget)
        except Exception as exc:                              # noqa: BLE001
            log.warning("evidence discovery failed for %s (%s): %s",
                        university.slug, intents[0], type(exc).__name__)
            return []

    discovered = list(walk(("entry_requirements", "tuition", "scholarships", "deadlines",
                            "programs"), max_pages))
    if focused and discovered:
        found = {classify(str(getattr(p, "url", "") or ""), str(getattr(p, "title", "") or ""))
                 for p in discovered if str(getattr(p, "status", "")) == "OK"}
        for wanted in FOCUS_ORDER:
            if wanted in found:
                continue
            extra = walk((wanted,), FOCUS_BUDGET)
            for page in extra:
                url = str(getattr(page, "url", "") or "")
                if (classify(url, str(getattr(page, "title", "") or "")) == wanted
                        and str(getattr(page, "status", "")) == "OK"):
                    discovered.append(page)

    for page in discovered:
        url = str(getattr(page, "url", "") or "")
        key = url.split("?")[0].rstrip("/")
        if not url or key in seen:
            continue
        seen.add(key)
        outcome, http_status = _outcome_of(page)
        category = classify(url, str(getattr(page, "title", "") or ""))
        if category is None:
            continue
        html = str(getattr(page, "html", "") or "")
        text = str(getattr(page, "text", "") or "")
        # A page we could not read gets no fingerprint: a hash of an absent body would look like
        # evidence of content we never saw.
        readable = outcome == OK
        item = PageEvidence(
            category=category, url=url, outcome=outcome, http_status=http_status,
            title=str(getattr(page, "title", "") or ""),
            content_hash=(hashlib.sha256(html.encode("utf-8", "ignore")).hexdigest()
                          if readable and html else None),
            text_hash=(hashlib.sha256(text.encode("utf-8", "ignore")).hexdigest()
                       if readable and text else None),
            byte_size=len(html.encode("utf-8", "ignore")) if readable and html else None,
            excerpt=(text[:_EXCERPT_LIMIT] or None) if readable else None,
            fetched_at=stamp,
        )
        if readable:
            item.claims = [{**c, "source_url": url}
                           for c in claims_for(db, university, category)]
        pages.append(item)
        if pause:
            time.sleep(pause)

    if persist:
        _persist(db, university, pages, actor=university.name)

    return {
        "university_id": university.id, "university": university.name, "start_url": start,
        "outcome": "PREPARED", "pages": [p.as_dict() for p in pages],
        "claims": sum(len(p.claims) for p in pages),
        "ready_pages": sum(1 for p in pages if p.ready),
        "persisted": bool(persist),
    }


def _persist(db: Session, university: University, pages: Iterable[PageEvidence], actor: str) -> None:
    """Record the evidence, and the candidate claims it supports. Never a verification."""
    for item in pages:
        check = db.query(SourceCheck).filter(SourceCheck.url == item.url).first()
        if check is None:
            check = SourceCheck(url=item.url)
            db.add(check)
        check.state = "OK" if item.outcome == OK else (
            "BLOCKED" if item.outcome in (ACCESS_DENIED, POLICY_BLOCKED) else "UNREACHABLE")
        check.http_status = item.http_status
        check.note = f"{item.outcome}: {item.category}"[:300]
        check.checked_at = item.fetched_at

        snapshot = db.query(SourceSnapshot).filter(SourceSnapshot.source_url == item.url).first()
        if snapshot is None:
            snapshot = SourceSnapshot(source_url=item.url, first_seen_at=item.fetched_at)
            db.add(snapshot)
        snapshot.entity_type = "university"
        snapshot.entity_id = university.id
        snapshot.content_hash = item.content_hash
        snapshot.text_hash = item.text_hash
        snapshot.http_status = item.http_status
        snapshot.byte_size = item.byte_size
        snapshot.fetched_at = item.fetched_at

        if item.outcome != OK:
            continue
        for claim in item.claims:
            exists = db.execute(
                select(DataVerification.id).where(
                    DataVerification.entity_type == claim["entity_type"],
                    DataVerification.entity_id == claim["entity_id"],
                    DataVerification.field_name == claim["field_name"],
                    DataVerification.source_url == claim["source_url"],
                )
            ).first()
            if exists:
                continue
            db.add(DataVerification(
                entity_type=claim["entity_type"], entity_id=claim["entity_id"],
                field_name=claim["field_name"], field_value=claim["field_value"],
                source_url=claim["source_url"],
                source_type="TIER_1_OFFICIAL_UNIVERSITY",
                retrieved_at=item.fetched_at,
                # A claim awaiting a human. Never VERIFIED: that word is the reviewer's to write.
                status="NEEDS_REVIEW",
            ))
    log.info("evidence prepared for %s by %s (%d pages)", university.slug, actor, len(list(pages)))


# ------------------------------------------------------------------------ the plan
def plan(db: Session, *, limit: int = 200) -> Dict[str, Any]:
    """Inventory only — no network, no writes. What is reviewable, and what is missing.

    This is the queue a reviewer opens: per institution, which categories already have captured
    evidence and how much of the register is still undecided.
    """
    universities = db.execute(
        select(University).where(University.is_published.is_(True)).order_by(University.name)
    ).scalars().all()
    snapshots = {s.source_url: s for s in db.execute(select(SourceSnapshot)).scalars()}
    checks = {c.url: c for c in db.execute(select(SourceCheck)).scalars()}
    claim_rows = db.execute(select(DataVerification)).scalars().all()

    pending: Dict[int, int] = {}
    decided: Dict[int, int] = {}
    unattributed = 0
    owners = _entity_owners(db)
    for row in claim_rows:
        # A programme claim belongs to the institution that owns the programme, not to whichever
        # institution happens to share the row's numeric id. Matching on ``entity_id`` alone made
        # 123 claims appear spread over 23 institutions (three of which did not exist) instead of
        # the true nine, so a reviewer opening "Glasgow: 3 pending" found nothing there.
        owner_id = owners.get((row.entity_type, int(row.entity_id or 0)))
        if owner_id is None:
            # A country or provider figure belongs to no institution. It is counted here so that
            # it is neither hidden nor attributed to an arbitrary university.
            unattributed += 1
            continue
        bucket = decided if (row.status or "").upper() == "VERIFIED" else pending
        bucket[owner_id] = bucket.get(owner_id, 0) + 1

    out = []
    for uni in universities[:limit]:
        captured = [url for url, snap in snapshots.items()
                    if snap.entity_id == uni.id and snap.entity_type == "university"]
        categories = sorted({c for c in (classify(url) for url in captured) if c})
        out.append({
            "university_id": uni.id, "university": uni.name, "slug": uni.slug,
            "official_start": official_start(uni),
            "captured_sources": len(captured), "categories_with_evidence": categories,
            "checks": {url: (checks[url].state if url in checks else "UNCHECKED")
                       for url in captured},
            "claims_pending": pending.get(uni.id, 0),
            "claims_verified": decided.get(uni.id, 0),
            "missing_categories": [c for c in PAGE_CATEGORIES if c not in categories],
            "bangladesh_eligibility": "UNKNOWN — requires an explicit institutional statement",
        })
    # Totals are stated over the rows actually returned, so a caller that adds up the page always
    # gets the number it was given. Truncation is made explicit instead of silently changing the
    # meaning of a total between a one-page call and a full one.
    return {"universities": out, "count": len(out),
            "institutions_total": len(universities),
            "truncated": len(out) < len(universities),
            "claims_pending_total": sum(r["claims_pending"] for r in out),
            "claims_verified_total": sum(r["claims_verified"] for r in out),
            # Register-wide, not page-wide: a claim belonging to no institution has no row to
            # appear in, so counting it per page would make it vanish. Never hidden.
            "claims_unattributed": unattributed,
            "categories": list(PAGE_CATEGORIES), "never_auto": list(NEVER_AUTO)}


def _entity_owners(db: Session) -> Dict[Tuple[str, int], int]:
    """Which institution a claim belongs to, resolved through the entity's own relationships."""
    owners: Dict[Tuple[str, int], int] = {
        ("university", uid): uid for (uid,) in db.execute(select(University.id)).all()
    }
    for pid, uid in db.execute(select(Program.id, Program.university_id)).all():
        owners[("program", pid)] = uid
    for rid, uid in db.execute(
            select(ProgramRequirement.id, Program.university_id)
            .join(Program, ProgramRequirement.program_id == Program.id)).all():
        owners[("program_requirement", rid)] = uid
    return owners
