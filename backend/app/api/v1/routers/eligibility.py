"""Eligibility assessment API (Campaign 75).

Three things a student can do here, and nothing else:

* read the *requirements* recorded for a programme, with the evidence state of each;
* ask for an assessment against their own information;
* read back an assessment they own, including what is missing and which official page to read.

What this router deliberately cannot do: approve a claim, edit a requirement, create evidence, or
read another student's assessment. An applicant's answers are stored as answers; they never become a
verification record, and no route here writes to ``data_verifications``.

Access model: a bearer session (the account that created the assessment) or the opaque
``public_token`` that belongs to it - the same pattern the student portal already uses. A token is
never enumerable (it is ``secrets.token_urlsafe``), and a refusal is a 404 rather than a 403 so the
existence of somebody else's row is not disclosed.
"""
from __future__ import annotations

import secrets
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Query, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app.api import serializers as S
from app.core import deps
from app.core.database import get_db
from app.models.crm import StudentProfile, User
from app.models.education import Program
from app.models.eligibility import EligibilityAssessment, EligibilityAssessmentItem, item_rows
from app.services import eligibility_assessment as engine

router = APIRouter(tags=["eligibility"])

#: The applicant facts an assessment may use. Deliberately a closed set with ``extra="forbid"``:
#: an unexpected field is a caller bug, and silently ignoring it would let a student believe an
#: answer was taken into account when it was not. Nothing here is a sensitive identifier - no
#: passport number, no national ID, no financial account.
class ApplicantIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    full_name: Optional[str] = None
    nationality: Optional[str] = None
    highest_qualification: Optional[str] = None
    major: Optional[str] = None
    institution: Optional[str] = None
    awarding_country: Optional[str] = None
    qualification_duration_years: Optional[float] = None
    graduation_year: Optional[int] = None
    cgpa: Optional[float] = None
    cgpa_scale: Optional[float] = None
    completed_subjects: List[str] = Field(default_factory=list)
    english_test: Optional[str] = None
    ielts_overall: Optional[float] = None
    ielts_lowest_band: Optional[float] = None
    toefl_ibt: Optional[float] = None
    pte_academic: Optional[float] = None
    duolingo: Optional[float] = None
    moi_available: bool = False
    work_experience_years: Optional[float] = None
    study_gap_years: Optional[float] = None
    research_experience: Optional[str] = None
    research_interests: List[str] = Field(default_factory=list)
    target_degree_level: Optional[str] = None


class AssessmentIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    program_id: Optional[int] = None
    program_slug: Optional[str] = None
    applicant: ApplicantIn
    #: The student portal handle. Required when there is no bearer session, so an assessment is
    #: always attributable to a profile or an account.
    profile_token: Optional[str] = None


# ------------------------------------------------------------------ auth helpers
def optional_user(authorization: Optional[str] = Header(None),
                  db: Session = Depends(get_db)) -> Optional[User]:
    """A session if one was supplied; 401 if one was supplied and is not a session."""
    if not authorization:
        return None
    user, payload = deps._authenticate(authorization, db)
    if payload.get("scope") in deps.NON_SESSION_SCOPES:
        raise HTTPException(status.HTTP_403_FORBIDDEN,
                            "Complete multi-factor authentication before using this account.")
    return user


def _profile(db: Session, token: Optional[str]) -> Optional[StudentProfile]:
    if not token:
        return None
    return db.execute(
        select(StudentProfile).where(StudentProfile.public_token == token)).scalars().first()


def _load_program(db: Session, program_id: Optional[int], slug: Optional[str]) -> Program:
    stmt = (select(Program)
            .options(selectinload(Program.requirement), selectinload(Program.university))
            .where(Program.is_published.is_(True)))
    row = None
    if program_id:
        row = db.execute(stmt.where(Program.id == program_id)).scalars().first()
    elif slug:
        row = db.execute(stmt.where(Program.slug == slug)).scalars().first()
    else:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "program_id or program_slug is required")
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Program not found")
    return row


def _owned(db: Session, assessment_id: int, user: Optional[User], token: Optional[str]
           ) -> EligibilityAssessment:
    """The assessment, if this caller owns it. Anything else is a 404."""
    row = db.execute(
        select(EligibilityAssessment)
        .options(selectinload(EligibilityAssessment.items))
        .where(EligibilityAssessment.id == assessment_id)).scalars().first()
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Assessment not found")
    if user is not None and row.user_id == user.id:
        return row
    if token and secrets.compare_digest(token, row.public_token):
        return row
    raise HTTPException(status.HTTP_404_NOT_FOUND, "Assessment not found")


def _current_assessment(db: Session, program: Program, applicant: Dict[str, Any]) -> Dict[str, Any]:
    return engine.assess(db, program, applicant)


def _stale(db: Session, row: EligibilityAssessment) -> Dict[str, Any]:
    """Is the stored verdict still supported by current evidence?

    Re-run from live evidence and compare fingerprints. A difference means something we based the
    decision on has changed - a requirement value, an approval, a withdrawal, a new conflict, the
    Bangladesh statement - and the stored verdict is *not* presented as current.
    """
    program = db.get(Program, row.program_id)
    if program is None:
        return {"stale": True, "reason": "the programme no longer exists"}
    fresh = engine.assess(db, program, row.applicant_snapshot or {})
    return {
        "stale": fresh["evidence_fingerprint"] != row.evidence_fingerprint,
        "stored_verdict": row.verdict,
        "current_verdict": fresh["verdict"],
        "current": fresh,
    }


def _payload(db: Session, row: EligibilityAssessment, *, include_current: bool = True
             ) -> Dict[str, Any]:
    program = db.get(Program, row.program_id)
    body: Dict[str, Any] = {
        "id": row.id,
        "token": row.public_token,
        "verdict": row.verdict,
        "verdict_label": engine.VERDICT_LABELS.get(row.verdict),
        "explanation": (row.result or {}).get("explanation"),
        "dimensions": (row.result or {}).get("dimensions") or [],
        "missing_information": row.missing_information or [],
        "conflicts": row.conflicts or [],
        "citations": (row.result or {}).get("citations") or [],
        "evaluator_version": row.evaluator_version,
        "policy_version": row.policy_version,
        "computed_at": row.computed_at.isoformat() if row.computed_at else None,
        "superseded": bool(row.is_superseded),
        "program": (S.program(program, full=True) if program is not None else
                    {"id": row.program_id, "name": None}),
    }
    if include_current:
        body.update(_stale(db, row))
    return body


def _persist(db: Session, program: Program, applicant: Dict[str, Any], result: Dict[str, Any], *,
             user_id: Optional[int], student_profile_id: Optional[int],
             supersedes: Optional[EligibilityAssessment] = None) -> EligibilityAssessment:
    row = EligibilityAssessment(
        public_token=secrets.token_urlsafe(24),
        user_id=user_id,
        student_profile_id=student_profile_id,
        program_id=program.id,
        university_id=program.university_id,
        verdict=result["verdict"],
        evidence_fingerprint=result["evidence_fingerprint"],
        evaluator_version=result["evaluator_version"],
        policy_version=result["policy_version"],
        computed_at=datetime.now(timezone.utc),
        result=result,
        applicant_snapshot=result["applicant_snapshot"],
        missing_information=result["missing_information"],
        conflicts=result["conflicts"],
    )
    db.add(row)
    db.flush()
    for values in item_rows(row, result["dimensions"]):
        db.add(EligibilityAssessmentItem(assessment_id=row.id, **values))
    if supersedes is not None:
        supersedes.is_superseded = True
        supersedes.superseded_by_id = row.id
    db.commit()
    db.refresh(row)
    return row


# ------------------------------------------------------------------ routes
@router.get("/eligibility/requirements/{program_slug}")
def requirements(program_slug: str, db: Session = Depends(get_db)):
    """The requirements we hold for a programme, each with its evidence state.

    Public on purpose: a student is entitled to know what the institution requires before sharing
    anything about themselves. No applicant data is involved and no verdict is produced.
    """
    program = _load_program(db, None, program_slug)
    probe = engine.assess(db, program, {})
    return {
        "program": S.program(program, full=True),
        "dimensions": [{k: v for k, v in dim.items() if k != "applicant_status"}
                       for dim in probe["dimensions"]],
        "evaluator_version": probe["evaluator_version"],
        "policy_version": probe["policy_version"],
        "note": ("These are the institution's recorded requirements and the state of the evidence "
                 "for each. They are not a decision about any applicant."),
    }


@router.post("/eligibility/assessments", status_code=status.HTTP_201_CREATED)
def create_assessment(body: AssessmentIn, db: Session = Depends(get_db),
                      user: Optional[User] = Depends(optional_user)):
    program = _load_program(db, body.program_id, body.program_slug)
    profile = _profile(db, body.profile_token)
    if user is None and profile is None:
        # An assessment is always attributable: unauthored results cannot be audited or withdrawn.
        raise HTTPException(status.HTTP_401_UNAUTHORIZED,
                            "Sign in, or supply the student profile token this assessment belongs to.")
    if body.profile_token and profile is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Profile not found")

    applicant = body.applicant.model_dump()
    result = _current_assessment(db, program, applicant)
    row = _persist(db, program, applicant, result,
                   user_id=(user.id if user else None),
                   student_profile_id=(profile.id if profile else None))
    return _payload(db, row)


@router.get("/eligibility/assessments")
def list_assessments(db: Session = Depends(get_db),
                     user: User = Depends(deps.current_user)):
    rows = db.execute(
        select(EligibilityAssessment)
        .where(EligibilityAssessment.user_id == user.id,
               EligibilityAssessment.is_superseded.is_(False))
        .order_by(EligibilityAssessment.id.desc()).limit(50)).scalars().all()
    return {"assessments": [{
        "id": row.id,
        "verdict": row.verdict,
        "program_id": row.program_id,
        "computed_at": row.computed_at.isoformat() if row.computed_at else None,
    } for row in rows]}


@router.get("/eligibility/assessments/{assessment_id}")
def get_assessment(assessment_id: int, token: Optional[str] = Query(None),
                   db: Session = Depends(get_db),
                   user: Optional[User] = Depends(optional_user)):
    row = _owned(db, assessment_id, user, token)
    return _payload(db, row)


@router.get("/eligibility/assessments/{assessment_id}/missing-information")
def missing_information(assessment_id: int, token: Optional[str] = Query(None),
                        db: Session = Depends(get_db),
                        user: Optional[User] = Depends(optional_user)):
    row = _owned(db, assessment_id, user, token)
    return {
        "id": row.id,
        "verdict": row.verdict,
        "missing_information": row.missing_information or [],
        # The next step is answered from the same record the verdict came from: it is never a new
        # request for personal data that no requirement needs.
        "next_step": ("Answering these is what makes the assessment possible; supplying anything "
                      "else does not change it."),
    }


@router.post("/eligibility/assessments/{assessment_id}/reassess",
             status_code=status.HTTP_201_CREATED)
def reassess(assessment_id: int, body: Optional[ApplicantIn] = None,
             db: Session = Depends(get_db), user: User = Depends(deps.current_user)):
    """Re-run the assessment against today's evidence, keeping the old row for the audit trail."""
    row = _owned(db, assessment_id, user, None)
    program = db.get(Program, row.program_id)
    if program is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Program not found")
    applicant = body.model_dump() if body is not None else dict(row.applicant_snapshot or {})
    result = _current_assessment(db, program, applicant)
    fresh = _persist(db, program, applicant, result, user_id=row.user_id,
                     student_profile_id=row.student_profile_id, supersedes=row)
    return _payload(db, fresh)


__all__ = ["router"]
