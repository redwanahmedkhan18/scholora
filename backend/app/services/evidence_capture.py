"""Attach the supporting sentence to a candidate claim, from a fresh guarded observation.

The preparation of Campaign 65/66 recorded *where* a claim came from — URL, HTTP status, content and
text fingerprints, retrieval time — and nothing about *what the page said*. A reviewer opening the
queue got navigation text. This module reads the page again through the same guarded fetcher, finds
the passage that states the claimed value, and writes it onto the claim.

Rules it keeps:

* **The original snapshot is never rewritten.** It is the capture of record. A new reading is
  recorded on the claim (``evidence_captured_at``, ``evidence_text_hash``), so a reviewer can see
  that the quotation comes from a later observation than the stored snapshot when the page changed.
* **Nothing is fabricated.** A value that is not on the page yields ``NOT_FOUND``; a value that
  appears only in navigation yields ``BOILERPLATE_ONLY``; an unreachable page yields
  ``FETCH_FAILED:<code>``. In every one of those cases ``evidence_excerpt`` stays NULL.
* **No decision is taken.** This writes evidence, never a status. ``status``, ``verified_at`` and
  ``verified_by`` are untouched, so nothing here can move a claim toward VERIFIED.
"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.crm import DataVerification
from app.models.cycle import SourceSnapshot
from app.services import evidence_excerpt as ex
from app.services import extraction

log = logging.getLogger(__name__)

FETCH_FAILED = "FETCH_FAILED"


@dataclass
class CaptureResult:
    claim_id: int
    entity_type: str
    entity_id: int
    field_name: str
    value: str
    source_url: Optional[str]
    status: str
    location: Optional[str] = None
    excerpt: Optional[str] = None
    text_hash: Optional[str] = None
    scope: Optional[str] = None
    captured_at: Optional[datetime] = None
    page_changed_since_snapshot: Optional[bool] = None
    candidates: int = 0
    detail: Optional[str] = None

    def as_dict(self) -> Dict[str, Any]:
        return {
            "claim_id": self.claim_id, "entity_type": self.entity_type,
            "entity_id": self.entity_id, "field_name": self.field_name, "value": self.value,
            "source_url": self.source_url, "status": self.status, "location": self.location,
            "excerpt": self.excerpt, "text_hash": self.text_hash, "scope": self.scope,
            "captured_at": self.captured_at.isoformat() if self.captured_at else None,
            "page_changed_since_snapshot": self.page_changed_since_snapshot,
            "candidates": self.candidates, "detail": self.detail,
        }


@dataclass
class CaptureReport:
    results: List[CaptureResult] = field(default_factory=list)
    pages_fetched: Dict[str, str] = field(default_factory=dict)
    persisted: bool = False

    def summary(self) -> Dict[str, Any]:
        counts: Dict[str, int] = {}
        for result in self.results:
            counts[result.status] = counts.get(result.status, 0) + 1
        return {
            "claims": len(self.results), "by_status": counts,
            "excerpts": sum(1 for r in self.results if r.excerpt),
            "pages": len(self.pages_fetched), "persisted": self.persisted,
        }


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def capture_claims(db: Session, claims: Iterable[DataVerification], *, persist: bool = False,
                   fetch_fn: Optional[Any] = None, now: Optional[datetime] = None,
                   pause: float = 0.0) -> CaptureReport:
    """Read each claim's source once and record the passage that states its value.

    ``persist=False`` is the default: it reads, extracts and reports without writing, which is what
    you want before showing a reviewer anything.
    """
    fetch_fn = fetch_fn or extraction.fetch_page
    stamp = now or _now()
    report = CaptureReport(persisted=persist)
    by_url: Dict[str, List[DataVerification]] = {}
    for claim in claims:
        if not claim.source_url:
            report.results.append(CaptureResult(
                claim_id=claim.id, entity_type=claim.entity_type, entity_id=claim.entity_id,
                field_name=claim.field_name, value=str(claim.field_value or ""),
                source_url=None, status="NO_SOURCE", detail="the claim cites no source"))
            continue
        by_url.setdefault(claim.source_url, []).append(claim)

    snapshots = {s.source_url: s for s in db.execute(select(SourceSnapshot)).scalars()}

    for url, url_claims in by_url.items():
        page = fetch_fn(url)
        state = str(getattr(page, "status", "") or "")
        report.pages_fetched[url] = state
        if pause:
            time.sleep(pause)

        if state != "OK":
            # A page we could not read gets no excerpt. The failure is recorded as itself.
            for claim in url_claims:
                result = CaptureResult(
                    claim_id=claim.id, entity_type=claim.entity_type, entity_id=claim.entity_id,
                    field_name=claim.field_name, value=str(claim.field_value or ""),
                    source_url=url, status=f"{FETCH_FAILED}:{state}", captured_at=stamp,
                    detail="the page could not be read; no excerpt was recorded")
                report.results.append(result)
                if persist:
                    _write(claim, result)
            continue

        html = str(getattr(page, "html", "") or "")
        snapshot = snapshots.get(url)
        for claim in url_claims:
            found = ex.extract_excerpt(html, str(claim.field_value or ""))
            changed = (True if snapshot and snapshot.text_hash and found.text_hash
                       and snapshot.text_hash != found.text_hash else
                       False if snapshot and snapshot.text_hash and found.text_hash else None)
            result = CaptureResult(
                claim_id=claim.id, entity_type=claim.entity_type, entity_id=claim.entity_id,
                field_name=claim.field_name, value=str(claim.field_value or ""), source_url=url,
                status=found.status, location=found.location, excerpt=found.excerpt,
                text_hash=found.text_hash, scope=found.scope, captured_at=stamp,
                page_changed_since_snapshot=changed, candidates=found.candidates,
                detail=found.detail)
            report.results.append(result)
            if persist:
                _write(claim, result)

    if persist:
        db.commit()
    return report


def _write(claim: DataVerification, result: CaptureResult) -> None:
    """Record the observation on the claim. Status and verification fields are never touched."""
    claim.evidence_excerpt = result.excerpt
    claim.evidence_location = result.location
    claim.evidence_status = result.status[:40]
    claim.evidence_text_hash = result.text_hash
    claim.evidence_scope = (result.scope or None)
    claim.evidence_captured_at = result.captured_at


def batch_claims(db: Session, *, degree_level: str = "BACHELOR",
                 institution_names: Optional[Iterable[str]] = None,
                 limit: Optional[int] = None) -> List[DataVerification]:
    """Candidate claims for one degree level, optionally limited to named institutions.

    Covers both shapes a requirement fact takes: the per-programme requirement row and the
    per-programme tuition row. Campaign 67's Bachelor batch was 14 facts — 12 requirement facts and
    2 tuition facts — so selecting only ``program_requirement`` would silently review 12 of 14.
    """
    from app.models.education import Program, ProgramRequirement, University

    degree = (degree_level or "").upper()
    wanted = {n.strip().lower() for n in institution_names} if institution_names else None

    def institution_of(claim: DataVerification) -> Optional[University]:
        if claim.entity_type == "program":
            program = db.get(Program, claim.entity_id)
        elif claim.entity_type == "program_requirement":
            requirement = db.get(ProgramRequirement, claim.entity_id)
            program = db.get(Program, requirement.program_id) if requirement else None
        else:
            program = None
        if program is None or (program.degree_level or "").upper() != degree:
            return None
        return db.get(University, program.university_id)

    out: List[DataVerification] = []
    rows = db.execute(select(DataVerification)
                      .where(DataVerification.entity_type.in_(("program", "program_requirement")))
                      .order_by(DataVerification.id)).scalars().all()
    for row in rows:
        if (row.status or "").upper() == "VERIFIED":
            continue
        university = institution_of(row)
        if university is None:
            continue
        if wanted is not None and university.name.strip().lower() not in wanted:
            continue
        out.append(row)
        if limit and len(out) >= limit:
            break
    return out
