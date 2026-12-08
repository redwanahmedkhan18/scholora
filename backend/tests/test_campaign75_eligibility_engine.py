"""Campaign 75 — the eligibility decision itself (tests 1-12 of the campaign brief).

The property every test here protects is the same one: a requirement being known does not make an
applicant's eligibility known. So each test fixes one *dimension* of the decision in place - a
satisfied requirement, a missing fact, an absent equivalency, a disputed source - and asserts both
the verdict and the reason it produced it.
"""
from __future__ import annotations

import json

import pytest
from app.core.database import SessionLocal
from app.services import eligibility_assessment as engine

from c75_helpers import (
    APPLICANT_BANGLADESH,
    APPLICANT_UK_TRAINED,
    CORE_REQUIREMENT,
    claim,
    cleanup,
    condition,
    make_program,
    make_requirement,
    make_university,
)


@pytest.fixture()
def db():
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()


@pytest.fixture()
def programme(db):
    """A university and a master's programme with a verified core requirement."""
    uni = make_university(db)
    program = make_program(db, uni)
    req = make_requirement(db, program, **CORE_REQUIREMENT)
    db.commit()
    db.refresh(program)
    try:
        yield uni, program, req
    finally:
        db.rollback()
        cleanup(db, program, uni)


def _dim(result, key):
    return next(d for d in result["dimensions"] if d["key"] == key)


def test_1_every_verified_mandatory_requirement_satisfied_is_eligible(db, programme):
    _uni, program, _req = programme
    result = engine.assess(db, program, dict(APPLICANT_UK_TRAINED))
    assert result["verdict"] == engine.ELIGIBLE, result["dimensions"]
    assert _dim(result, "grading_comparability")["outcome"] == engine.OUTCOME_SATISFIED
    assert _dim(result, "english_language")["outcome"] == engine.OUTCOME_SATISFIED
    # Even here the wording refuses to promise admission: the institution decides.
    text = engine.explain_for_student(result, "the programme")
    assert "requirement" in text
    assert "you are eligible" not in text.casefold()


def test_2_a_conclusively_failed_verified_requirement_is_not_eligible(db, programme):
    _uni, program, _req = programme
    applicant = dict(APPLICANT_UK_TRAINED, ielts_overall=5.5, ielts_lowest_band=5.0)
    result = engine.assess(db, program, applicant)
    assert result["verdict"] == engine.NOT_ELIGIBLE
    english = _dim(result, "english_language")
    assert english["outcome"] == engine.OUTCOME_NOT_SATISFIED
    assert "5.5" in json.dumps(english["notes"])


def test_3_missing_applicant_information_is_insufficient_information(db, programme):
    _uni, program, _req = programme
    applicant = {k: v for k, v in APPLICANT_UK_TRAINED.items() if k != "cgpa"}
    result = engine.assess(db, program, applicant)
    assert result["verdict"] == engine.INSUFFICIENT_INFORMATION
    grading = _dim(result, "grading_comparability")
    assert grading["outcome"] == engine.OUTCOME_INSUFFICIENT
    assert grading["missing_information"], "the gap must be named, not merely counted"
    assert any("CGPA" in item["ask"] for item in result["missing_information"])


def test_4_bangladesh_equivalency_not_verified_is_unknown(db, programme):
    _uni, program, _req = programme
    result = engine.assess(db, program, dict(APPLICANT_BANGLADESH))
    equivalency = _dim(result, "academic_equivalency")
    assert equivalency["outcome"] == engine.OUTCOME_UNKNOWN
    assert equivalency["evidence_status"] in (engine.EVIDENCE_NOT_FOUND, engine.EVIDENCE_NEEDS_REVIEW)
    assert result["verdict"] == engine.UNKNOWN


def test_5_conflicting_official_sources_block_any_verdict(db, programme):
    _uni, program, req = programme
    claim(db, req, "ielts_overall", 6.5, status="VERIFIED")
    claim(db, req, "ielts_overall", 7.0, status="CONFLICTING")
    db.commit()
    result = engine.assess(db, program, dict(APPLICANT_UK_TRAINED))
    assert result["verdict"] == engine.CONFLICTING_EVIDENCE
    assert any(d["outcome"] == engine.OUTCOME_CONFLICTING for d in result["dimensions"])
    # The conflict is named, so a reviewer knows what to resolve.
    assert any("conflict" in note.casefold()
               for dim in result["dimensions"] for note in dim["notes"])


def test_6_ielts_satisfied_but_equivalency_unknown_is_still_unknown(db, programme):
    _uni, program, _req = programme
    result = engine.assess(db, program, dict(APPLICANT_BANGLADESH))
    assert _dim(result, "english_language")["outcome"] == engine.OUTCOME_SATISFIED
    assert result["verdict"] == engine.UNKNOWN, "a satisfied IELTS must never complete the decision"
    assert "cannot be determined" in result["explanation"].casefold()
    assert "academic equivalency" in result["explanation"].casefold()


def test_7_general_international_requirement_cannot_substitute_for_bangladesh_evidence(db, programme):
    """A verified *international* rule is not a Bangladesh-specific statement."""
    uni, program, req = programme
    from app.models.crm import DataVerification

    db.add(DataVerification(entity_type="university", entity_id=uni.id,
                            field_name="international_admissions", field_value="open",
                            source_url="https://c75-eligibility.example.edu/international",
                            source_type="TIER_1_OFFICIAL_UNIVERSITY",
                            status="VERIFIED", verified_at=None))
    db.commit()
    result = engine.assess(db, program, dict(APPLICANT_BANGLADESH))
    equivalency = _dim(result, "academic_equivalency")
    assert equivalency["evidence_status"] != engine.EVIDENCE_VERIFIED
    assert equivalency["outcome"] == engine.OUTCOME_UNKNOWN
    assert result["verdict"] == engine.UNKNOWN


def test_8_three_and_four_year_bachelors_are_not_treated_as_equivalent(db, programme):
    """The engine never converts duration into an equivalency - both are simply unknown."""
    _uni, program, _req = programme
    three = dict(APPLICANT_BANGLADESH, qualification_duration_years=3)
    four = dict(APPLICANT_BANGLADESH, qualification_duration_years=4)
    r3, r4 = engine.assess(db, program, three), engine.assess(db, program, four)
    assert r3["verdict"] == r4["verdict"] == engine.UNKNOWN
    assert r3["verdict"] != engine.ELIGIBLE and r4["verdict"] != engine.ELIGIBLE
    for result in (r3, r4):
        equivalency = _dim(result, "academic_equivalency")
        assert equivalency["outcome"] == engine.OUTCOME_UNKNOWN
        assert "duration" not in json.dumps(equivalency["requirement"]).casefold(), \
            "duration must not be turned into an equivalency claim"
    # The applicant's own statement is preserved for reproducibility, not credited as evidence.
    assert r3["applicant_snapshot"]["qualification_duration_years"] == 3
    assert r4["applicant_snapshot"]["qualification_duration_years"] == 4


def test_9_cgpa_is_never_converted_between_scales(db, programme):
    _uni, program, _req = programme
    applicant = dict(APPLICANT_UK_TRAINED, cgpa=3.6, cgpa_scale=5.0)
    result = engine.assess(db, program, applicant)
    grading = _dim(result, "grading_comparability")
    assert grading["evidence_status"] == engine.EVIDENCE_NOT_COMPARABLE
    assert grading["applicant_status"] == engine.NOT_COMPARABLE
    assert result["verdict"] == engine.UNKNOWN
    blob = json.dumps(result)
    assert "2.88" not in blob and "0.72" not in blob, "no invented conversion may appear"


def test_10_programme_prerequisites_are_evaluated_as_their_own_dimension(db, programme):
    _uni, program, req = programme
    req.prerequisites = ["Calculus"]
    db.commit()
    without = engine.assess(db, program, dict(APPLICANT_UK_TRAINED))
    subject = _dim(without, "subject_background")
    assert subject["mandatory"] is True
    assert subject["outcome"] == engine.OUTCOME_INSUFFICIENT
    assert without["verdict"] == engine.INSUFFICIENT_INFORMATION

    with_it = engine.assess(db, program,
                            dict(APPLICANT_UK_TRAINED, completed_subjects=["Calculus I"]))
    assert _dim(with_it, "subject_background")["outcome"] == engine.OUTCOME_SATISFIED
    assert with_it["verdict"] == engine.ELIGIBLE


def test_11_visa_eligibility_is_not_part_of_the_admission_decision(db, programme):
    """Admission eligibility says nothing about a visa, so the engine has no visa dimension."""
    _uni, program, _req = programme
    result = engine.assess(db, program, dict(APPLICANT_UK_TRAINED))
    blob = json.dumps(result).casefold()
    assert "visa" not in blob, "a visa rule may never be inferred from an admission rule"
    assert result["verdict"] == engine.ELIGIBLE
    # And the same question asked of the assistant is refused as off-topic-for-eligibility rather
    # than answered from the admission record (see test_campaign75_ask_scholara test 28).


def test_12_conditional_eligibility_requires_an_explicit_published_condition(db, programme):
    uni, program, _req = programme
    condition(db, uni, kind="FOUNDATION_REQUIRED", value_int=None, level="graduate",
              official_label="a foundation programme is required for applicants from Bangladesh")
    result = engine.assess(db, program, dict(APPLICANT_UK_TRAINED))
    conditional = [d for d in result["dimensions"] if d["outcome"] == engine.OUTCOME_CONDITIONAL]
    assert conditional, result["dimensions"]
    assert result["verdict"] == engine.CONDITIONALLY_ELIGIBLE
    # Without the published condition the same applicant is simply eligible - the status is never
    # invented to avoid saying so.
    assert conditional[0]["requirement"]["value"]


def test_13_at4_a_personal_verdict_is_never_asserted_from_other_peoples_evidence(db, programme):
    """Campaign 75 preparation AT4, preserved in spirit.

    The preparation document required applicant-specific eligibility to be *always* UNKNOWN. This
    campaign's brief requires a deterministic verdict, so the rule is narrower but still absolute in
    the case that matters: when the only thing that is verified is the institution and its general
    requirement, an applicant is *not* declared eligible no matter how good their stated numbers look
    — because the qualification itself has not been established as accepted, and no other category's
    evidence may be borrowed to produce a personal verdict.
    """
    uni, program, _req = programme
    from app.services import bangladesh

    from c75_helpers import claim as _claim

    row = _claim(db, program.requirement, "bangladesh_eligibility", "VERIFIED_BANGLADESH_ELIGIBLE")
    db.add(row)
    db.commit()

    # Strong numbers, unknown equivalency: a Bangladeshi bachelor's at 3.4/4.0 with IELTS 7.0 meets
    # every recorded minimum we hold, and the verdict is still UNKNOWN because the qualification
    # itself has not been established as accepted.
    result = engine.assess(db, program, dict(APPLICANT_BANGLADESH))
    assert result["verdict"] == engine.UNKNOWN, result["dimensions"]
    assert _dim(result, "english_language")["outcome"] == engine.OUTCOME_SATISFIED
    assert _dim(result, "grading_comparability")["outcome"] == engine.OUTCOME_SATISFIED

    # The preparation document's own example — HSC at a master's programme — is a *conclusive* level
    # failure, so it is NOT_ELIGIBLE. Precedence: a failed verified rule outranks an unknown one.
    hsc = {"highest_qualification": "HSC", "awarding_country": "Bangladesh",
           "nationality": "Bangladesh", "cgpa": 4.5, "cgpa_scale": 5.0}
    assert engine.assess(db, program, hsc)["verdict"] == engine.NOT_ELIGIBLE

    text = engine.explain_for_student(result, "the programme")
    assert "you are eligible" not in text.casefold()
    assert "you qualify" not in text.casefold()
    # The institution's own Bangladesh statement is still unverified at this point, and that is
    # exactly what keeps the personal verdict unknown.
    state = bangladesh.eligibility(db, university_id=uni.id, program_id=program.id)
    assert state["verified"] is False
