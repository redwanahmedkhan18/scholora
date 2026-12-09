"""Fixtures for the Campaign 75 eligibility suites.

Every row created here is a clearly-marked test artefact (``c75-`` slugs, an ``example.edu`` source)
and every row is removed again, so the suites see the same catalogue before and after. Claims are
approved through the real reviewer workflow wherever a test is about approval, because the point of
these suites is the boundary between "recorded" and "verified".
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional

from app.models.crm import AdmissionConstraint, DataVerification
from app.models.education import Country, Program, ProgramRequirement, University
from app.services import review
from sqlalchemy import select

T = "TIER_1_OFFICIAL_UNIVERSITY"
BASE = "https://c75-eligibility.example.edu"
REVIEWER = "c75-reviewer@example.test"


def utc(days: float = 0) -> datetime:
    return datetime.now(timezone.utc) + timedelta(days=days)


def make_university(db, *, slug: str = "c75-university", name: str = "C75 Eligibility University",
                    iso2: str = "US") -> University:
    country = db.execute(select(Country).where(Country.iso2 == iso2)).scalars().first()
    assert country is not None, f"the seeded catalogue must contain {iso2}"
    row = University(country_id=country.id, name=name, slug=slug, city="Test City",
                     campus="Test Campus", website=BASE, source_url=f"{BASE}/",
                     source_type=T, confidence="VERIFIED", is_published=True, faqs=[],
                     partner_status="PROSPECT", is_featured=False, priority=0, noindex=False,
                     overview="Campaign 75 eligibility fixture.", verified_at=utc(-1),
                     review_due_at=utc(90), verified_by=REVIEWER)
    db.add(row)
    db.flush()
    return row


def make_program(db, university: University, *, slug: str = "c75-program",
                 name: str = "MSc Eligibility Studies", degree_level: str = "MASTER") -> Program:
    row = Program(university_id=university.id, name=name, slug=slug, degree_level=degree_level,
                  discipline="Eligibility Studies", duration_months=24, is_published=True,
                  overview="Campaign 75 fixtures only.", currency="USD", tuition_annual=20000,
                  confidence="VERIFIED", source_url=f"{BASE}/programmes/{slug}", source_type=T,
                  verified_at=utc(-1), review_due_at=utc(90), verified_by=REVIEWER,
                  retrieved_at=utc(-2))
    db.add(row)
    db.flush()
    return row


def make_requirement(db, program: Program, *, verified: bool = True, **values: Any
                     ) -> ProgramRequirement:
    """One requirement row. ``verified=False`` records the values with no approval at all."""
    row = ProgramRequirement(program_id=program.id, **values)
    if verified:
        row.confidence = "VERIFIED"
        row.source_url = f"{BASE}/entry-requirements"
        row.source_type = T
        row.retrieved_at = utc(-2)
        row.verified_at = utc(-1)
        row.review_due_at = utc(90)
        row.verified_by = REVIEWER
    else:
        row.confidence = "NEEDS_REVIEW"
        row.source_url = f"{BASE}/entry-requirements"
        row.source_type = T
        row.retrieved_at = utc(-2)
    db.add(row)
    db.flush()
    return row


def claim(db, requirement: ProgramRequirement, field_name: str, value: Any, *,
          status: str = "NEEDS_REVIEW", source_url: Optional[str] = None,
          excerpt: Optional[str] = None) -> DataVerification:
    row = DataVerification(entity_type="program_requirement", entity_id=requirement.id,
                           field_name=field_name, field_value=str(value),
                           source_url=source_url or f"{BASE}/{field_name}",
                           source_type=T, retrieved_at=utc(-2), status=status,
                           evidence_excerpt=excerpt)
    db.add(row)
    db.flush()
    return row


def approve(db, row: DataVerification) -> DataVerification:
    review.resolve_field(db, row, status="VERIFIED", actor_email=REVIEWER, note="checked in c75")
    db.commit()
    db.refresh(row)
    return row


def condition(db, university: University, *, kind: str = "STUDY_GAP_MAX_YEARS",
              value_int: Optional[int] = 2, official_label: str = "a maximum of two years",
              level: Optional[str] = "graduate", nationality: str = "BD", verified: bool = True
              ) -> AdmissionConstraint:
    claim_row = DataVerification(entity_type="university", entity_id=university.id,
                                 field_name="admission_constraints",
                                 field_value=official_label, source_url=f"{BASE}/conditions",
                                 source_type=T, retrieved_at=utc(-2))
    db.add(claim_row)
    db.flush()
    row = AdmissionConstraint(verification_id=claim_row.id, entity_type="university",
                              entity_id=university.id, nationality_iso2=nationality,
                              constraint_kind=kind, admissions_level=level, value_int=value_int,
                              official_label=official_label, source_url=f"{BASE}/conditions",
                              source_type=T, retrieved_at=utc(-2),
                              evidence_excerpt=official_label)
    db.add(row)
    db.flush()
    if verified:
        approve(db, claim_row)
    db.commit()
    return row


def cleanup(db, program: Optional[Program] = None, university: Optional[University] = None
            ) -> None:
    """Remove every fixture row, children first. Tolerates partial creation after a failure."""
    from app.models.eligibility import EligibilityAssessment, EligibilityAssessmentItem

    ids = [row.id for row in db.execute(
        select(EligibilityAssessment).where(
            EligibilityAssessment.program_id == (program.id if program else -1))).scalars()] \
        if program is not None else []
    if university is not None:
        extra = [row.id for row in db.execute(
            select(EligibilityAssessment).where(
                EligibilityAssessment.university_id == university.id)).scalars()]
        ids = sorted(set(ids) | set(extra))
    if ids:
        db.query(EligibilityAssessmentItem).filter(
            EligibilityAssessmentItem.assessment_id.in_(ids)).delete(synchronize_session=False)
        db.query(EligibilityAssessment).filter(
            EligibilityAssessment.id.in_(ids)).update(
                {"superseded_by_id": None}, synchronize_session=False)
        db.query(EligibilityAssessment).filter(
            EligibilityAssessment.id.in_(ids)).delete(synchronize_session=False)
    if program is not None:
        req_ids = [r.id for r in db.execute(
            select(ProgramRequirement).where(ProgramRequirement.program_id == program.id)).scalars()]
        if req_ids:
            db.query(DataVerification).filter(
                DataVerification.entity_type == "program_requirement",
                DataVerification.entity_id.in_(req_ids)).delete(synchronize_session=False)
        # The requirement row itself goes with the programme's cascade, so deleting it separately
        # here left the mapper expecting to delete a row that was already gone.
        db.delete(program)
        db.commit()
    if university is not None:
        claim_ids = [r.verification_id for r in db.execute(
            select(AdmissionConstraint).where(AdmissionConstraint.entity_id == university.id)
        ).scalars() if r.verification_id]
        db.query(AdmissionConstraint).filter(
            AdmissionConstraint.entity_id == university.id,
            AdmissionConstraint.entity_type == "university").delete(synchronize_session=False)
        db.query(DataVerification).filter(
            DataVerification.entity_type == "university",
            DataVerification.entity_id == university.id).delete(synchronize_session=False)
        if claim_ids:
            db.query(DataVerification).filter(
                DataVerification.id.in_(claim_ids)).delete(synchronize_session=False)
        db.delete(university)
        db.commit()


APPLICANT_UK_TRAINED: Dict[str, Any] = {
    "highest_qualification": "Bachelor",
    "major": "Computer Science",
    "awarding_country": "United Kingdom",
    "nationality": "Bangladesh",
    "cgpa": 3.4,
    "cgpa_scale": 4.0,
    "ielts_overall": 7.0,
    "ielts_lowest_band": 6.5,
    "work_experience_years": 2,
    "study_gap_years": 0,
}

APPLICANT_BANGLADESH: Dict[str, Any] = {
    "highest_qualification": "Bachelor",
    "major": "Computer Science",
    "awarding_country": "Bangladesh",
    "nationality": "Bangladesh",
    "qualification_duration_years": 4,
    "cgpa": 3.4,
    "cgpa_scale": 4.0,
    "ielts_overall": 7.0,
    "ielts_lowest_band": 6.5,
    "study_gap_years": 1,
}

CORE_REQUIREMENT: Dict[str, Any] = {
    "min_qualification": "Bachelor",
    "min_cgpa": 3.0,
    "cgpa_scale": 4.0,
    "ielts_overall": 6.5,
    "ielts_band_min": 6.0,
}
