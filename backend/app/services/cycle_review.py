"""Review of admissions-cycle candidates (Campaign 23).

The monitor discovers; a person approves. This module is the only place a cycle row moves from
``CANDIDATE`` to ``VERIFIED``, and it records who did it and why.

Rules, in the same spirit as ``services.review``:

* **A machine finding is never guidance.** Only ``META_VERIFIED`` rows reach the API, the assistant
  or the index.
* **Corrections are recorded, not hidden.** When a reviewer fixes a label, the corrected official
  wording is stored as the row's label and the machine's reading stays visible in ``change_kind``
  and the audit log.
* **History is never destroyed.** Rejecting a candidate keeps the row (status REJECTED); marking a
  guide historical or superseded keeps the cycle and points at the newer one.
* **An approved row is not silently rewritten.** A later monitoring pass that sees a changed page
  creates a new candidate row; it does not edit an approved one.
"""
from __future__ import annotations

from datetime import date, datetime, timezone
from typing import Any, Dict, Optional

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.models.crm import DataVerification
from app.models.cycle import (
    CYCLE_HISTORICAL,
    CYCLE_PAUSED,
    META_CANDIDATE,
    META_REJECTED,
    META_VERIFIED,
    AdmissionCycle,
    SourceSnapshot,
)
from app.services import cycles as cycles_mod


class CycleReviewError(ValueError):
    """A review decision that cannot be recorded as asked."""

    def __init__(self, message: str, code: int = 400) -> None:
        super().__init__(message)
        self.code = code


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def queue(db: Session, *, status: str = META_CANDIDATE, limit: int = 100) -> Dict[str, Any]:
    """Cycle rows awaiting (or holding) a decision, newest first, with their context."""
    rows = (db.query(AdmissionCycle)
            .filter(AdmissionCycle.status == status.upper())
            .order_by(AdmissionCycle.id.desc())
            .limit(limit)
            .all())
    counts: Dict[str, int] = {}
    for value, total in (db.query(AdmissionCycle.status, func.count())
                         .group_by(AdmissionCycle.status).all()):
        counts[str(value)] = int(total)
    return {"counts": counts, "total": sum(counts.values()),
            "items": [_item(db, row) for row in rows]}


def institution(db: Session, university_id: int) -> Dict[str, Any]:
    """Every cycle row (candidate and verified) for one institution, grouped by level."""
    rows = (db.query(AdmissionCycle)
            .filter(AdmissionCycle.entity_type == "university",
                    AdmissionCycle.entity_id == university_id)
            .order_by(AdmissionCycle.id.desc())
            .all())
    return {"entity_id": university_id,
            "items": [_item(db, row) for row in rows],
            "pending": sum(1 for row in rows if row.status == META_CANDIDATE)}


def _item(db: Session, row: AdmissionCycle) -> Dict[str, Any]:
    claim = db.get(DataVerification, row.verification_id) if row.verification_id else None
    superseded_by = db.get(AdmissionCycle, row.superseded_by_id) if row.superseded_by_id else None
    return {
        "id": row.id,
        "institution_id": row.entity_id,
        "field_name": row.field_name,
        "admissions_level": _level(row.field_name),
        "source_url": row.source_url,
        "source_title": claim.field_name if claim else None,
        "claim_status": claim.status if claim else None,
        "claim_verified_at": claim.verified_at.isoformat() if claim and claim.verified_at else None,
        "official_label": row.official_label,
        "normalized": row.normalized,
        "cycle_format": row.cycle_format,
        "start_year": row.start_year,
        "end_year": row.end_year,
        "intake": row.intake,
        "round": row.round_label,
        "lifecycle": row.lifecycle,
        "application_opens": row.application_opens.isoformat() if row.application_opens else None,
        "application_closes": row.application_closes.isoformat() if row.application_closes else None,
        "published_on": row.published_on.isoformat() if row.published_on else None,
        "evidence_excerpt": row.evidence_excerpt,
        "retrieved_at": row.retrieved_at.isoformat() if row.retrieved_at else None,
        "status": row.status,
        "change_kind": row.change_kind,
        "superseded_by": {"id": superseded_by.id, "label": superseded_by.official_label}
        if superseded_by else None,
        "reviewed_by": row.reviewed_by,
        "reviewed_at": row.reviewed_at.isoformat() if row.reviewed_at else None,
        "review_note": row.review_note,
    }


def _level(field_name: str) -> str:
    return {
        "admissions_page": "general",
        "admissions_page_undergraduate": "undergraduate",
        "admissions_page_graduate": "graduate",
        "admissions_page_doctoral": "doctoral",
    }.get(field_name, field_name)


# ------------------------------------------------------------------ decisions
def approve(db: Session, cycle_id: int, *, actor_email: str, note: str = "",
            official_label: Optional[str] = None, normalized: Optional[str] = None,
            application_opens: Optional[date] = None, application_closes: Optional[date] = None,
            cycle_starts: Optional[date] = None, cycle_ends: Optional[date] = None,
            published_on: Optional[date] = None, historical: bool = False,
            paused: bool = False, expected_status: Optional[str] = None) -> Dict[str, Any]:
    """Approve one cycle, optionally correcting the reading. The approval is attributed."""
    row = _load(db, cycle_id)
    if expected_status and row.status != expected_status.upper():
        raise CycleReviewError(
            f"this cycle is now {row.status}, not {expected_status}; reload and decide again", 409)
    if row.status == META_VERIFIED:
        raise CycleReviewError("this cycle is already verified", 409)
    if not (actor_email or "").strip():
        # A review event without an identifiable reviewer is not an audit trail.
        raise CycleReviewError("a reviewer identity is required", 400)
    # Cycle metadata describes a *verified source*. Approving a cycle discovered on a page that no
    # one has verified would publish a year for an unverified document - a label becoming official
    # because it was extracted, which is exactly what the verification register exists to prevent.
    claim = db.get(DataVerification, row.verification_id) if row.verification_id else None
    if claim is None:
        raise CycleReviewError(
            "this candidate is not attached to an admissions source claim; verify the page first", 409)
    if claim.status != "VERIFIED":
        raise CycleReviewError(
            f"the source claim for this cycle is {claim.status}, not VERIFIED", 409)
    if claim.entity_type != row.entity_type or claim.entity_id != row.entity_id:
        raise CycleReviewError("this cycle is not attached to a source of this institution", 409)
    if claim.field_name != row.field_name:
        raise CycleReviewError("this cycle names a different admissions scope than its source", 409)

    if official_label:
        row.official_label = official_label.strip()[:160]
        reading = cycles_mod.normalize_label(row.official_label)
        row.normalized = normalized or reading["normalized"]
        row.cycle_format = reading["format"]
        row.start_year = reading["start_year"]
        row.end_year = reading["end_year"]
        row.intake = reading["intake"]
        row.round_label = reading["round_label"]
    elif normalized:
        row.normalized = normalized.strip()[:60]
    for field, value in (("application_opens", application_opens),
                         ("application_closes", application_closes),
                         ("cycle_starts", cycle_starts), ("cycle_ends", cycle_ends),
                         ("published_on", published_on)):
        if value is not None:
            setattr(row, field, value)

    if historical and paused:
        raise CycleReviewError("a cycle cannot be both historical and paused", 400)
    if paused:
        # The reviewer read the institution's own sentence. A pause is a statement, not a date
        # calculation, so it is never derived and never inferred by the monitor.
        row.lifecycle = CYCLE_PAUSED
    elif historical:
        row.lifecycle = CYCLE_HISTORICAL
    else:
        row.lifecycle = cycles_mod.lifecycle_from_dates(
            row.application_opens, row.application_closes, cycle_ends=row.cycle_ends)
    row.status = META_VERIFIED
    row.reviewed_by = actor_email[:160]
    row.reviewed_at = _now()
    row.review_note = (note or "")[:400] or None
    # The reviewer has just read the source and approved this metadata, so the "this page changed"
    # flag raised by an earlier fetch is answered. Without this it would stick forever and every
    # student would be told the page changed even after a person re-checked it.
    if row.source_url:
        (db.query(SourceSnapshot)
         .filter(SourceSnapshot.source_url == row.source_url)
         .update({"revalidation_requested_at": None, "changed": False},
                 synchronize_session=False))
    db.flush()
    return _item(db, row)


def reject(db: Session, cycle_id: int, *, actor_email: str, note: str = "") -> Dict[str, Any]:
    """Reject a candidate: the evidence does not support it. The row is kept as history."""
    row = _load(db, cycle_id)
    if row.status == META_VERIFIED:
        # A verified cycle is withdrawn by marking it historical or superseded, not by pretending
        # the source never said it.
        raise CycleReviewError("a verified cycle cannot be rejected; mark it historical instead", 409)
    row.status = META_REJECTED
    row.reviewed_by = (actor_email or "")[:160] or None
    row.reviewed_at = _now()
    row.review_note = (note or "")[:400] or None
    db.flush()
    return _item(db, row)


def mark_historical(db: Session, cycle_id: int, *, actor_email: str, note: str = "",
                    expected_status: Optional[str] = None) -> Dict[str, Any]:
    """Record that a verified guide describes a past cycle. Nothing is deleted."""
    row = _load(db, cycle_id)
    if expected_status and row.status != expected_status.upper():
        raise CycleReviewError(
            f"this cycle is now {row.status}, not {expected_status}; reload and decide again", 409)
    row.lifecycle = CYCLE_HISTORICAL
    row.reviewed_by = (actor_email or "")[:160] or None
    row.reviewed_at = _now()
    row.review_note = (note or "")[:400] or None
    db.flush()
    return _item(db, row)


def mark_superseded(db: Session, cycle_id: int, *, superseded_by_id: int, actor_email: str,
                    note: str = "") -> Dict[str, Any]:
    """Point an older guide at the newer verified one that replaced it."""
    row = _load(db, cycle_id)
    newer = _load(db, superseded_by_id)
    if newer.id == row.id:
        raise CycleReviewError("a cycle cannot supersede itself", 400)
    if newer.entity_id != row.entity_id:
        raise CycleReviewError("a cycle can only be superseded by one from the same institution", 400)
    if newer.status != META_VERIFIED:
        raise CycleReviewError("only a verified cycle can supersede another", 409)
    row.superseded_by_id = newer.id
    row.reviewed_by = (actor_email or "")[:160] or None
    row.reviewed_at = _now()
    row.review_note = (note or "")[:400] or None
    db.flush()
    return _item(db, row)


def request_reverification(db: Session, cycle_id: int, *, actor_email: str,
                           note: str = "") -> Dict[str, Any]:
    """Send an approved cycle back to the queue so a human checks it against the source again."""
    row = _load(db, cycle_id)
    row.status = META_CANDIDATE
    row.change_kind = "REVALIDATION"
    row.reviewed_by = (actor_email or "")[:160] or None
    row.reviewed_at = _now()
    row.review_note = (note or "")[:400] or None
    db.flush()
    return _item(db, row)


def _load(db: Session, cycle_id: int) -> AdmissionCycle:
    row = db.get(AdmissionCycle, cycle_id)
    if row is None:
        raise CycleReviewError("cycle not found", 404)
    return row
