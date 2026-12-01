"""Nationality-scoped admission constraints: the facts that are neither a page nor a verdict.

Campaign 25B found a rule that the four outcome values of `bangladesh_eligibility` cannot express:
Debrecen states that a Bangladeshi applicant's study gap may be at most two years for
foundation/undergraduate entry, four for graduate entry and six for medical programmes. Recording it
as `VERIFIED_BANGLADESH_ELIGIBLE` would tell a seven-year-gap applicant they are eligible; recording
it as `BANGLADESH_ELIGIBILITY_NOT_VERIFIED` would tell them nothing about a rule that is published
verbatim. The vocabulary was not wrong; it was being asked a question it does not answer.

So the rule is stored structurally and read strictly:

* **The claim decides visibility.** A constraint appears to a student only when the `DataVerification`
  row it points at is `VERIFIED`. A constraint whose claim is missing, pending, conflicting or
  withdrawn is invisible - not silently applied, not shown as a hint.
* **The scope is never widened.** A row recorded with `nationality_iso2 = 'BD'` is used for a
  Bangladeshi question and nothing else; a row with `NULL` is an international rule and is *labelled*
  as one, never as a Bangladesh-specific finding.
* **Absence is an answer.** No row means "the institution has not published such a rule in our
  records", which is what the student is told - never "no restriction".
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from sqlalchemy.orm import Session

from app.models.crm import CONSTRAINT_KINDS, AdmissionConstraint, DataVerification

FIELD = "admission_constraints"

#: Kinds a reader can render with a number. Kept beside the model's vocabulary so a new kind cannot
#: be added to one and forgotten in the other.
NUMERIC_KINDS = frozenset({"STUDY_GAP_MAX_YEARS", "MINIMUM_GRADE"})

LABELS = {
    "STUDY_GAP_MAX_YEARS": "maximum study gap",
    "FOUNDATION_REQUIRED": "foundation or pathway programme",
    "DEGREE_RECOGNITION_REQUIRED": "degree recognition or equivalency",
    "SUBJECT_REQUIREMENT": "required subjects",
    "MINIMUM_GRADE": "minimum grade",
}


def _verified(db: Session, university_id: int) -> List[tuple[AdmissionConstraint, DataVerification]]:
    rows = (db.query(AdmissionConstraint)
            .filter(AdmissionConstraint.entity_type == "university",
                    AdmissionConstraint.entity_id == university_id)
            .order_by(AdmissionConstraint.id.asc()).all())
    if not rows:
        return []
    ids = [row.verification_id for row in rows if row.verification_id]
    claims = {}
    if ids:
        claims = {claim.id: claim for claim in db.query(DataVerification)
                  .filter(DataVerification.id.in_(ids)).all()}
    out = []
    for row in rows:
        claim = claims.get(row.verification_id) if row.verification_id else None
        if claim is None or (claim.status or "").upper() != "VERIFIED":
            continue
        out.append((row, claim))
    return out


def _payload(row: AdmissionConstraint, claim: DataVerification) -> Dict[str, Any]:
    scope = "nationality" if row.nationality_iso2 else "international"
    return {
        "kind": row.constraint_kind,
        "label": LABELS.get(row.constraint_kind, row.constraint_kind),
        "scope": scope,
        "nationality_iso2": (row.nationality_iso2 or "").upper() or None,
        "admissions_level": row.admissions_level,
        "value_int": row.value_int,
        "value_text": row.value_text,
        "official_label": row.official_label,
        "verified": True,
        "source_url": row.source_url or claim.source_url,
        "source_type": row.source_type or claim.source_type,
        "verified_at": claim.verified_at.isoformat() if claim.verified_at else None,
        "verified_by": claim.verified_by,
        "evidence": row.evidence_excerpt or claim.field_value,
        "claim_id": claim.id,
    }


def for_university(db: Session, university_id: int, *,
                   nationality_iso2: Optional[str] = None) -> Dict[str, Any]:
    """The verified constraints for one institution, split by whether they name this nationality.

    ``nationality`` holds the rules the institution states *for this nationality*; ``international``
    holds the general ones, kept apart on purpose: a general rule is evidence about international
    applicants, not a Bangladeshi-specific finding.
    """
    wanted = (nationality_iso2 or "").upper() or None
    national, international = [], []
    for row, claim in _verified(db, university_id):
        if row.constraint_kind not in CONSTRAINT_KINDS:
            continue
        payload = _payload(row, claim)
        if row.nationality_iso2 and wanted and (row.nationality_iso2 or "").upper() == wanted:
            national.append(payload)
        elif not row.nationality_iso2:
            international.append(payload)
        # A constraint naming a different nationality is neither: it is not evidence about this one,
        # and it is not an international rule either.
    return {
        "status": "VERIFIED" if (national or international) else "NONE_RECORDED",
        "nationality": national,
        "international": international,
        "note": ("Only an approved claim is shown. No row means the institution has not published "
                 "such a rule in our records - it does not mean there is no rule."),
    }


def summary_for_students(db: Session, university_id: int) -> Dict[str, Any]:
    """What a Bangladeshi applicant is shown, in words that cannot overstate the record."""
    payload = for_university(db, university_id, nationality_iso2="BD")
    lines: List[str] = []
    for item in payload["nationality"]:
        if item["kind"] == "STUDY_GAP_MAX_YEARS" and item["value_int"] is not None:
            level = f" ({item['admissions_level']})" if item["admissions_level"] else ""
            lines.append(f"maximum study gap of {item['value_int']} year(s){level}, stated for "
                         f"Bangladeshi applicants")
        elif item["kind"] == "FOUNDATION_REQUIRED":
            lines.append("a foundation or pathway programme is stated as required")
        else:
            lines.append(f"{item['label']}: {item['official_label']}")
    return {**payload, "lines": lines,
            "answerable": bool(lines),
            "question": "Is there a Bangladesh-specific admission restriction?"}


__all__ = ["FIELD", "NUMERIC_KINDS", "LABELS", "for_university", "summary_for_students"]
