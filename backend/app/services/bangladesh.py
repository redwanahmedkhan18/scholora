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
             verified: bool, unresolved_conflict: bool = False,
             evidence_status: Optional[str] = None) -> Dict[str, Any]:
    state = evidence_status or ("VERIFIED" if verified else "UNKNOWN")
    return {
        "status": status,
        "label": LABELS[status],
        "verified": verified and state == "VERIFIED",
        #: VERIFIED | OUTDATED | NEEDS_REVIEW | CONFLICTING | UNKNOWN - what the read-time policy
        #: says about the claim behind this statement, so a caller can say *why* it is unusable.
        "evidence_status": state,
        #: True when the register holds an *unresolved* CONFLICTING row for this field on the same
        #: entity. A verified claim beside a disputed one is not a settled answer (Campaign 76):
        #: the engine must not treat the survivor of an unresolved disagreement as the record.
        "unresolved_conflict": unresolved_conflict,
        "scope": scope,
        "source_url": row.source_url if row else None,
        "source_type": row.source_type if row else None,
        "verified_at": row.verified_at.isoformat() if row and row.verified_at else None,
        "verified_by": row.verified_by if row else None,
        "evidence": (row.field_value if row else None),
    }


def _has_conflict(db: Session, entity_type: str, entity_id: Optional[int]) -> bool:
    if entity_id is None:
        return False
    row = (db.query(DataVerification.id)
           .filter(DataVerification.entity_type == entity_type,
                   DataVerification.entity_id == entity_id,
                   DataVerification.field_name == FIELD,
                   DataVerification.status == "CONFLICTING")
           .first())
    return row is not None


def _verified_rows(db: Session, entity_type: str, entity_id: int) -> List[DataVerification]:
    return (db.query(DataVerification)
            .filter(DataVerification.entity_type == entity_type,
                    DataVerification.entity_id == entity_id,
                    DataVerification.field_name == FIELD,
                    DataVerification.status == "VERIFIED")
            .order_by(DataVerification.verified_at.desc())
            .all())


def _claim_evidence_status(row: DataVerification) -> str:
    """Whether this claim may be presented today (Campaign 76).

    ``status == 'VERIFIED'`` says a reviewer approved the value once. It does not say the approval
    is still inside the review window: a claim verified 400 days ago is ``OUTDATED`` and must not
    support a current answer. The read-time policy is the one place that decides, so it is asked
    here rather than the column being trusted.
    """
    from app.core import verification_policy as policy

    record = {
        "confidence": (row.status or ""),
        "verified_at": row.verified_at,
        "verified_by": row.verified_by,
        "source_url": row.source_url,
        "source_type": row.source_type,
        "review_due_at": row.review_due_at,
        # Campaign 77: the approval is bound to the reviewed passage; a changed page must be re-read.
        "reviewed_evidence_hash": getattr(row, "reviewed_evidence_hash", None),
        "evidence_text_hash": getattr(row, "evidence_text_hash", None),
    }
    decision = policy.evaluate(record)
    if decision.usable:
        return "VERIFIED"
    if decision.reason in (policy.REASON_STALE, policy.REASON_REVIEW_OVERDUE):
        return "OUTDATED"
    if decision.reason == policy.REASON_CONFLICTING:
        return "CONFLICTING"
    return "NEEDS_REVIEW"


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
    if program_id is not None and _program_belongs_to(db, program_id, university_id):
        conflict = _has_conflict(db, "program", program_id) or _has_conflict(
            db, "university", university_id)
        row = _best(db, "program", program_id)
        if row is not None:
            state = _claim_evidence_status(row)
            return _payload(row, (row.field_value or "").strip().upper(),
                            scope="program", verified=(state == "VERIFIED"),
                            unresolved_conflict=conflict, evidence_status=state)
    else:
        conflict = _has_conflict(db, "university", university_id)
    row = _best(db, "university", university_id)
    if row is not None:
        state = _claim_evidence_status(row)
        return _payload(row, (row.field_value or "").strip().upper(),
                        scope="university", verified=(state == "VERIFIED"),
                        unresolved_conflict=conflict, evidence_status=state)
    return _payload(None, BANGLADESH_ELIGIBILITY_NOT_VERIFIED, scope="university",
                    verified=False, unresolved_conflict=conflict,
                    evidence_status=("UNKNOWN" if conflict is False else "CONFLICTING"))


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
        state = _claim_evidence_status(row)
        overrides.append({**_payload(row, value, scope="program",
                                     verified=(state == "VERIFIED"), evidence_status=state),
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
