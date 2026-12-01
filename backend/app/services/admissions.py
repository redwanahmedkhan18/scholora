"""Verified admissions pages by degree level, with their admissions cycles (Campaign 20 / 23).

The catalogue stores each verified admissions page as a ``data_verifications`` row whose
``field_name`` names the scope it was verified for. This module is the single reader of that
convention, so the API, the assistant and the admin surfaces cannot disagree about what exists.

Design rules, each learned from an earlier campaign:

* **Only ``VERIFIED`` rows are returned.** A withdrawn or outdated claim is not a link, and an
  unverified one must never become authoritative student-facing navigation.
* **No substitution.** A general landing page is never returned *as* the undergraduate page: a
  student who is told "this is the undergraduate admissions page" must be reading the page that was
  verified for that level.
* **No invention.** A level with no verified row is simply absent from the result; the caller decides
  how to say so.
* **The general landing keeps its meaning.** ``University.international_website`` remains the general
  international admissions URL and is not repurposed per level.
* **A cycle is a property of the source, not of the university** (Campaign 23). One institution can
  hold a 2026-2027 undergraduate guide and a 2027 graduate guide at once; each claims link carries
  its own verified cycles, and its own history.
* **Lifecycle is derived at read time from stated dates.** A stored ``OPEN`` cannot go stale just
  because nobody re-ran a job, and a label with no dates stays ``UNDETERMINED``.
"""
from __future__ import annotations

from datetime import date
from typing import Any, Dict, List, Optional

from sqlalchemy.orm import Session

from app.models.crm import DataVerification
from app.models.cycle import (
    CYCLE_CLOSED,
    CYCLE_HISTORICAL,
    CYCLE_OPEN,
    CYCLE_UNDETERMINED,
    CYCLE_UPCOMING,
    META_VERIFIED,
    AdmissionCycle,
    SourceSnapshot,
)
from app.services import cycles as cycles_mod

GENERAL = "admissions_page"
UNDERGRADUATE = "admissions_page_undergraduate"
GRADUATE = "admissions_page_graduate"
#: Doctoral admissions are a distinct route at most institutions, and Campaign 27 requires them per
#: destination. Before this field existed, `graduate` covered master's *and* doctoral, so a doctoral
#: question could only be answered with a master's page (or not at all). It is a new *field name*,
#: not a new table: claims and cycles already key on `field_name`.
DOCTORAL = "admissions_page_doctoral"
GRADUATE_SCOPE = "admissions_scope_graduate"

FIELD_LEVELS = ((GENERAL, "general"), (UNDERGRADUATE, "undergraduate"), (GRADUATE, "graduate"),
                (DOCTORAL, "doctoral"))
LEVEL_ORDER = {"general": 0, "undergraduate": 1, "graduate": 2, "doctoral": 3}
LEVEL_LABELS = {
    "general": "General international admissions",
    "undergraduate": "Undergraduate admissions",
    "graduate": "Graduate admissions (master's)",
    "doctoral": "Doctoral admissions (PhD)",
}


def admissions_links(db: Session, university_id: int, *,
                     today: Optional[date] = None) -> List[Dict[str, Any]]:
    """Verified admissions pages for one institution, most general first.

    Each entry: ``{"level", "label", "url", "verified_at", "cycle", "cycles", ...}``. Only active
    VERIFIED claims appear. ``cycle`` is the newest verified cycle for that page; ``cycles`` is its
    verified history, newest first — an older guide is kept and labelled, never deleted.
    """
    rows = (db.query(DataVerification)
            .filter(DataVerification.entity_type == "university",
                    DataVerification.entity_id == university_id,
                    DataVerification.field_name.in_([f for f, _ in FIELD_LEVELS]),
                    DataVerification.status == "VERIFIED")
            .all())
    scope_values = {
        row.field_value for row in db.query(DataVerification)
        .filter(DataVerification.entity_type == "university",
                DataVerification.entity_id == university_id,
                DataVerification.field_name == GRADUATE_SCOPE,
                DataVerification.status == "VERIFIED")
        .all() if row.field_value
    }

    by_level: Dict[str, Dict[str, Any]] = {}
    for row in rows:
        level = dict(FIELD_LEVELS).get(row.field_name)
        url = row.field_value or row.source_url
        if not level or not url:
            continue
        # One entry per level: if two claims exist for a level the most recently verified wins,
        # rather than showing the student two competing "undergraduate admissions" links.
        current = by_level.get(level)
        if current is None or (row.verified_at and current["_at"] and row.verified_at > current["_at"]):
            by_level[level] = {
                "level": level, "label": LEVEL_LABELS[level], "url": url,
                "verified_at": row.verified_at.isoformat() if row.verified_at else None,
                "verification_status": row.status,
                "source_scope": _scope_for(level, scope_values),
                "cycle": None,
                "cycles": [],
                "needs_revalidation": _needs_revalidation(db, url),
                "_at": row.verified_at,
                "_id": row.id,
            }

    ordered = sorted(by_level.values(), key=lambda item: LEVEL_ORDER[item["level"]])
    for item in ordered:
        history = verified_cycles(db, item["_id"], today=today,
                                  claim_verified_at=item["verified_at"])
        item["cycles"] = history
        item["cycle"] = history[0] if history else None
        item.pop("_at", None)
        item.pop("_id", None)
    return ordered


def link_for_level(db: Session, university_id: int, level: str) -> Optional[Dict[str, Any]]:
    """The verified page for exactly this level, or None. Never falls back to another level."""
    for item in admissions_links(db, university_id):
        if item["level"] == level:
            return item
    return None


def verified_cycles(db: Session, verification_id: int, *,
                    today: Optional[date] = None,
                    claim_verified_at: Optional[str] = None) -> List[Dict[str, Any]]:
    """Every approved cycle for one admissions claim, newest first.

    A candidate row is never included: a machine finding is not guidance. Undated rows sort last
    instead of being dropped — the source still says something, it just says it without a cycle.
    """
    rows = (db.query(AdmissionCycle)
            .filter(AdmissionCycle.verification_id == verification_id,
                    AdmissionCycle.status == META_VERIFIED)
            .all())
    superseded_ids = {row.superseded_by_id for row in rows if row.superseded_by_id}
    labels: Dict[int, str] = {}
    if superseded_ids:
        labels = {other.id: other.official_label for other in
                  db.query(AdmissionCycle).filter(AdmissionCycle.id.in_(superseded_ids)).all()}
    payload = [cycle_payload(row, today=today, claim_verified_at=claim_verified_at,
                             superseded_by=labels.get(row.superseded_by_id or -1))
               for row in rows]
    payload.sort(key=lambda c: (c["start_year"] or 0, c["end_year"] or 0), reverse=True)
    return payload


def cycle_payload(row: AdmissionCycle, *, today: Optional[date] = None,
                  claim_verified_at: Optional[str] = None,
                  superseded_by: Optional[str] = None) -> Dict[str, Any]:
    """One cycle as the API and the assistant see it, with its lifecycle derived now."""
    return {
        "label": row.official_label,
        "normalized": row.normalized,
        "format": row.cycle_format,
        "start_year": row.start_year,
        "end_year": row.end_year,
        "intake": row.intake,
        "round": row.round_label,
        "lifecycle": resolve_lifecycle(row, today=today),
        "application_opens": row.application_opens.isoformat() if row.application_opens else None,
        "application_closes": row.application_closes.isoformat() if row.application_closes else None,
        "published_on": row.published_on.isoformat() if row.published_on else None,
        # Two different facts: when the *source* was verified, and when this cycle's metadata was
        # approved. Merging them would let an old page look freshly reviewed (or the reverse).
        "last_verified_at": claim_verified_at,
        "reviewed_at": row.reviewed_at.isoformat() if row.reviewed_at else None,
        "source_url": row.source_url,
        "verification_status": row.status,
        #: The label of the approved cycle that replaced this one, when a reviewer said so.
        "superseded_by": superseded_by,
    }


def resolve_lifecycle(row: AdmissionCycle, *, today: Optional[date] = None) -> str:
    """Lifecycle from stated dates only; ``HISTORICAL`` once a reviewer has said so.

    Without application dates there is nothing to open or close, so the answer is UNDETERMINED even
    when the label names next year. A stored OPEN/CLOSED with no dates behind it is not trusted.
    """
    if (row.lifecycle or "").upper() == CYCLE_HISTORICAL:
        return CYCLE_HISTORICAL
    if row.application_opens or row.application_closes or row.cycle_ends:
        return cycles_mod.lifecycle_from_dates(
            row.application_opens, row.application_closes, today=today, cycle_ends=row.cycle_ends)
    return CYCLE_UNDETERMINED


def institution_cycles(db: Session, university_id: int, *,
                       today: Optional[date] = None) -> List[Dict[str, Any]]:
    """All verified cycles across an institution's admissions claims, newest first.

    Each entry adds the level and page URL of the source it belongs to, because a cycle without the
    page it describes cannot be cited or checked.
    """
    out: List[Dict[str, Any]] = []
    for link in admissions_links(db, university_id, today=today):
        for cycle in link["cycles"]:
            out.append({**cycle, "level": link["level"], "page_url": link["url"],
                        "verified_at": link["verified_at"],
                        "source_scope": link.get("source_scope")})
    out.sort(key=lambda c: (c["start_year"] or 0, c["end_year"] or 0), reverse=True)
    return out


def _scope_for(level: str, scope_values: set[str]) -> Optional[str]:
    if level == "graduate" and "SHARED_MASTERS_DOCTORAL" in scope_values:
        return "SHARED_MASTERS_DOCTORAL"
    return None


def _needs_revalidation(db: Session, url: str) -> bool:
    """Whether the official page changed *after* it was verified.

    This is a fact we observed, not a judgement about the claim: the claim stays VERIFIED and the
    student is told the page has since changed, so a changed deadline is never presented as fixed.
    """
    snapshot = (db.query(SourceSnapshot)
                .filter(SourceSnapshot.source_url == url,
                        SourceSnapshot.revalidation_requested_at.isnot(None))
                .first())
    return snapshot is not None


__all__ = [
    "GENERAL", "UNDERGRADUATE", "GRADUATE", "GRADUATE_SCOPE", "FIELD_LEVELS", "LEVEL_LABELS",
    "CYCLE_UPCOMING", "CYCLE_OPEN", "CYCLE_CLOSED", "CYCLE_HISTORICAL", "CYCLE_UNDETERMINED",
    "admissions_links", "link_for_level", "verified_cycles", "cycle_payload",
    "resolve_lifecycle", "institution_cycles",
]
