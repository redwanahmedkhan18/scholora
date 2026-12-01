"""Bangladesh-specific eligibility: the one place those claims are read (Campaign 24).

Scholara's differentiator is not "international admissions are open" — it is knowing whether a
Bangladeshi HSC/SSC holder, or a Bangladeshi bachelor's graduate, is explicitly addressed by the
institution's own published rules. That is a narrower and much harder claim than
"international students may apply", and the two must never be blended.

Design rules:

* **Only an explicit official statement counts.** A general international-admissions page is not
  evidence about Bangladesh; the claim has to be recorded with its own source.
* **Only a VERIFIED claim is shown to a student.** An `UNVERIFIED` or conflicting claim is an
  internal finding, not guidance.
* **Four outcomes, no inference.** `VERIFIED_BANGLADESH_ELIGIBLE`,
  `INTERNATIONAL_ADMISSIONS_OPEN_BANGLADESH_UNCONFIRMED`, `BANGLADESH_ELIGIBILITY_NOT_VERIFIED`,
  `BANGLADESH_QUALIFICATION_RESTRICTED`. The last is only ever used when an official source
  restricts a Bangladeshi qualification; it is never derived.
* **Programme beats institution.** A programme that states its own requirement overrides the
  institution-wide statement, because programmes routinely differ.
* **No statement is a valid answer.** Default is `BANGLADESH_ELIGIBILITY_NOT_VERIFIED`, which the
  assistant says out loud instead of guessing.
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from sqlalchemy.orm import Session

from app.models.crm import DataVerification

FIELD = "bangladesh_eligibility"

VERIFIED_BANGLADESH_ELIGIBLE = "VERIFIED_BANGLADESH_ELIGIBLE"
INTERNATIONAL_ADMISSIONS_OPEN_BANGLADESH_UNCONFIRMED = "INTERNATIONAL_ADMISSIONS_OPEN_BANGLADESH_UNCONFIRMED"
BANGLADESH_ELIGIBILITY_NOT_VERIFIED = "BANGLADESH_ELIGIBILITY_NOT_VERIFIED"
BANGLADESH_QUALIFICATION_RESTRICTED = "BANGLADESH_QUALIFICATION_RESTRICTED"

STATUSES = (
    VERIFIED_BANGLADESH_ELIGIBLE,
    INTERNATIONAL_ADMISSIONS_OPEN_BANGLADESH_UNCONFIRMED,
    BANGLADESH_ELIGIBILITY_NOT_VERIFIED,
    BANGLADESH_QUALIFICATION_RESTRICTED,
)

#: Ordered by how much they say. Used only for display precedence inside one entity.
_SEVERITY = {
    VERIFIED_BANGLADESH_ELIGIBLE: 0,
    BANGLADESH_QUALIFICATION_RESTRICTED: 1,
    INTERNATIONAL_ADMISSIONS_OPEN_BANGLADESH_UNCONFIRMED: 2,
    BANGLADESH_ELIGIBILITY_NOT_VERIFIED: 3,
}

LABELS = {
    VERIFIED_BANGLADESH_ELIGIBLE: "Bangladesh qualifications accepted (verified)",
    INTERNATIONAL_ADMISSIONS_OPEN_BANGLADESH_UNCONFIRMED:
        "International admissions open — Bangladesh-specific eligibility not confirmed",
    BANGLADESH_ELIGIBILITY_NOT_VERIFIED: "Bangladesh eligibility not verified",
    BANGLADESH_QUALIFICATION_RESTRICTED: "Bangladeshi qualification restricted (official statement)",
}


def _payload(row: Optional[DataVerification], status: str, *, scope: str,
             verified: bool) -> Dict[str, Any]:
    return {
        "status": status,
        "label": LABELS[status],
        "verified": verified,
        "scope": scope,
        "source_url": row.source_url if row else None,
        "source_type": row.source_type if row else None,
        "verified_at": row.verified_at.isoformat() if row and row.verified_at else None,
        "verified_by": row.verified_by if row else None,
        "evidence": (row.field_value if row else None),
    }


def _verified_rows(db: Session, entity_type: str, entity_id: int) -> List[DataVerification]:
    return (db.query(DataVerification)
            .filter(DataVerification.entity_type == entity_type,
                    DataVerification.entity_id == entity_id,
                    DataVerification.field_name == FIELD,
                    DataVerification.status == "VERIFIED")
            .order_by(DataVerification.verified_at.desc())
            .all())


def _best(db: Session, entity_type: str, entity_id: int) -> Optional[DataVerification]:
    """The most specific recognised VERIFIED claim for one entity, or None.

    A stored value outside the four outcomes is a data error: it is not shown, and it does not
    shadow a valid claim on the same entity.
    """
    valid = [row for row in _verified_rows(db, entity_type, entity_id)
             if (row.field_value or "").strip().upper() in STATUSES]
    if not valid:
        return None
    return min(valid, key=lambda r: _SEVERITY[(r.field_value or "").strip().upper()])


def eligibility(db: Session, *, university_id: int,
                program_id: Optional[int] = None) -> Dict[str, Any]:
    """Bangladesh-specific eligibility for an institution, or for one programme at it.

    A programme-level statement wins; otherwise the institution's statement applies; otherwise the
    answer is that nothing is verified. A programme claim is only used when it belongs to this
    institution, so a stray row cannot answer for the wrong university.
    """
    if program_id is not None:
        row = _best(db, "program", program_id)
        if row is not None:
            if _program_belongs_to(db, program_id, university_id):
                return _payload(row, (row.field_value or "").strip().upper(),
                                scope="program", verified=True)
    row = _best(db, "university", university_id)
    if row is not None:
        return _payload(row, (row.field_value or "").strip().upper(),
                        scope="university", verified=True)
    return _payload(None, BANGLADESH_ELIGIBILITY_NOT_VERIFIED, scope="university", verified=False)


def _program_belongs_to(db: Session, program_id: int, university_id: int) -> bool:
    from app.models.education import Program

    programme = db.get(Program, program_id)
    return bool(programme and programme.university_id == university_id)


def summary(db: Session, *, university_id: int) -> Dict[str, Any]:
    """Institution-level state plus any programme-level exceptions, for an API payload.

    Programme exceptions are listed separately because "the institution accepts HSC but this
    programme does not" is exactly the distinction a Bangladeshi applicant needs, and flattening it
    into one institution-wide answer would destroy it.
    """
    base = eligibility(db, university_id=university_id)
    overrides: List[Dict[str, Any]] = []
    rows = (db.query(DataVerification)
            .filter(DataVerification.entity_type == "program",
                    DataVerification.field_name == FIELD,
                    DataVerification.status == "VERIFIED")
            .all())
    for row in rows:
        value = (row.field_value or "").strip().upper()
        if value not in STATUSES:
            continue
        from app.models.education import Program

        programme = db.get(Program, row.entity_id)
        if programme is None or programme.university_id != university_id:
            continue
        overrides.append({**_payload(row, value, scope="program", verified=True),
                          "programme": {"id": programme.id, "name": programme.name,
                                        "slug": programme.slug}})
    overrides.sort(key=lambda item: item["programme"]["name"])
    return {**base, "programme_overrides": overrides}


def question_is_bangladesh(question: str) -> bool:
    low = (question or "").lower()
    return any(token in low for token in (
        "bangladesh", "bangladeshi", "hsc", "ssc", "dhaka board", "national university bangladesh",
    ))


def answer_text(question: str, institution_name: str, state: Dict[str, Any],
                programme_name: Optional[str] = None) -> str:
    """Student-facing wording for one recorded state. Never states more than the status does."""
    where = f"{institution_name}" if not programme_name else f"{programme_name} at {institution_name}"
    status = state["status"]
    if status == VERIFIED_BANGLADESH_ELIGIBLE and state["verified"]:
        return (f"For {where}, our verified record states that Bangladeshi qualifications are "
                f"accepted for entry. The exact grade conversion and subject requirements are "
                f"in the official statement linked below; confirm them there before applying.")
    if status == BANGLADESH_QUALIFICATION_RESTRICTED and state["verified"]:
        return (f"For {where}, our verified record states a restriction that affects Bangladeshi "
                f"qualifications. Read the official statement before applying — I won't paraphrase "
                f"a restriction into a general rule.")
    if status == INTERNATIONAL_ADMISSIONS_OPEN_BANGLADESH_UNCONFIRMED and state["verified"]:
        return (f"For {where}, our verified record says international admissions are open, but it "
                f"does not confirm Bangladesh-specific eligibility. I can't turn 'international "
                f"applicants may apply' into a Bangladesh-specific answer.")
    return (f"I have no verified Bangladesh-specific eligibility statement for {where}. Our record "
            f"does not confirm how HSC, SSC, diploma or a Bangladeshi bachelor's degree is treated "
            f"there, so I won't infer it from the general international admissions page. A counselor "
            f"can check the official page with you.")


__all__ = [
    "FIELD", "STATUSES", "LABELS", "VERIFIED_BANGLADESH_ELIGIBLE",
    "INTERNATIONAL_ADMISSIONS_OPEN_BANGLADESH_UNCONFIRMED",
    "BANGLADESH_ELIGIBILITY_NOT_VERIFIED", "BANGLADESH_QUALIFICATION_RESTRICTED",
    "eligibility", "summary", "question_is_bangladesh", "answer_text",
]
