"""Campaign 75 — the evidence lifecycle (tests 13-20 of the campaign brief).

An eligibility verdict is only as trustworthy as the evidence it stands on *today*. These tests
drive each lifecycle event a claim can go through - dispute, withdrawal, ageing out, conflict,
correction, re-verification - and assert that a stored verdict stops being presented as current.
"""
from __future__ import annotations

import json

import pytest
from app.core.database import SessionLocal
from app.services import eligibility_assessment as engine
from app.services import review

from c75_helpers import (
    APPLICANT_UK_TRAINED,
    CORE_REQUIREMENT,
    REVIEWER,
    approve,
    claim,
    cleanup,
    make_program,
    make_requirement,
    make_university,
    utc,
)


@pytest.fixture()
def db():
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()


@pytest.fixture()
def verified_claim(db):
    """A university + programme whose IELTS requirement is approved *through the real workflow*."""
    uni = make_university(db)
    program = make_program(db, uni)
    req = make_requirement(db, program, verified=True, **CORE_REQUIREMENT)
    row = claim(db, req, "ielts_overall", 6.5, excerpt="IELTS 6.5 overall is required")
    db.commit()
    approve(db, row)
    db.refresh(program)
    try:
        yield uni, program, req, row
    finally:
        db.rollback()
        cleanup(db, program, uni)


def _english(result):
    return next(d for d in result["dimensions"] if d["key"] == "english_language")


def test_13_a_disputed_claim_cannot_support_a_decision(db, verified_claim):
    _uni, program, _req, row = verified_claim
    assert _english(engine.assess(db, program, dict(APPLICANT_UK_TRAINED)))["outcome"] in (
        engine.OUTCOME_SATISFIED, engine.OUTCOME_UNKNOWN)
    review.resolve_field(db, row, status="CONFLICTING", actor_email=REVIEWER,
                         note="two official pages disagree about the band")
    db.commit()
    result = engine.assess(db, program, dict(APPLICANT_UK_TRAINED))
    assert _english(result)["evidence_status"] == engine.EVIDENCE_CONFLICTING
    assert result["verdict"] == engine.CONFLICTING_EVIDENCE


def test_14_withdrawn_evidence_invalidates_a_stored_result(db, verified_claim):
    _uni, program, _req, row = verified_claim
    before = engine.assess(db, program, dict(APPLICANT_UK_TRAINED))
    assert before["verdict"] == engine.ELIGIBLE, before["dimensions"]

    review.withdraw_field(db, row, actor_email=REVIEWER, note="page removed by the university")
    db.commit()

    after = engine.assess(db, program, dict(APPLICANT_UK_TRAINED))
    assert after["evidence_fingerprint"] != before["evidence_fingerprint"], \
        "the fingerprint must change when the evidence behind it is withdrawn"
    assert after["verdict"] == engine.UNKNOWN
    assert _english(after)["evidence_status"] != engine.EVIDENCE_VERIFIED


def test_15_outdated_evidence_cannot_silently_support_a_current_result(db):
    uni = make_university(db, slug="c75-stale-university")
    program = make_program(db, uni, slug="c75-stale-program")
    req = make_requirement(db, program, verified=False, **CORE_REQUIREMENT)
    row = claim(db, req, "ielts_overall", 6.5)
    db.commit()
    # Approve, then age the approval past the policy window instead of pretending it is current.
    approve(db, row)
    row.verified_at = utc(-400)
    db.commit()
    try:
        result = engine.assess(db, program, dict(APPLICANT_UK_TRAINED))
        assert _english(result)["evidence_status"] == engine.EVIDENCE_OUTDATED
        assert result["verdict"] != engine.ELIGIBLE
    finally:
        db.rollback()
        cleanup(db, program, uni)


def test_16_a_new_conflict_withdraws_a_previous_eligible_result(db, verified_claim):
    _uni, program, req, _row = verified_claim
    assert engine.assess(db, program, dict(APPLICANT_UK_TRAINED))["verdict"] == engine.ELIGIBLE
    claim(db, req, "ielts_overall", 7.0, status="CONFLICTING")
    db.commit()
    assert engine.assess(db, program, dict(APPLICANT_UK_TRAINED))["verdict"] != engine.ELIGIBLE


def test_17_provenance_without_semantic_support_cannot_approve_a_value(db):
    """C71-4: a good URL is not evidence that the page states *this* value."""
    uni = make_university(db, slug="c75-c71-4-university")
    program = make_program(db, uni, slug="c75-c71-4-program")
    req = make_requirement(db, program, verified=False, **CORE_REQUIREMENT)
    # The reviewer approved a page that states 7.0; the catalogue column says 6.5.
    row = claim(db, req, "ielts_overall", 7.0, excerpt="IELTS 7.0 overall")
    db.commit()
    approve(db, row)
    try:
        result = engine.assess(db, program, dict(APPLICANT_UK_TRAINED))
        english = _english(result)
        assert english["evidence_status"] == engine.EVIDENCE_NOT_COMPARABLE
        assert english["outcome"] == engine.OUTCOME_UNKNOWN
        assert any("does not state the value" in note for note in english["notes"])
    finally:
        db.rollback()
        cleanup(db, program, uni)


def test_18_correcting_a_requirement_invalidates_a_dependent_assessment(db, verified_claim):
    _uni, program, req, _row = verified_claim
    before = engine.assess(db, program, dict(APPLICANT_UK_TRAINED))
    req.min_cgpa = 3.6                     # the institution corrected its published minimum
    db.commit()
    after = engine.assess(db, program, dict(APPLICANT_UK_TRAINED))
    assert after["evidence_fingerprint"] != before["evidence_fingerprint"]
    assert after["verdict"] == engine.NOT_ELIGIBLE
    assert after["requirement_snapshot"]["min_cgpa"] == 3.6


def test_19_reverification_requires_an_authorised_named_reviewer(db, verified_claim):
    _uni, _program, _req, row = verified_claim
    with pytest.raises(review.ReviewError):
        review.resolve_field(db, row, status="VERIFIED", actor_email="", note="anonymous")
    with pytest.raises(review.ReviewError):
        review.resolve_field(db, row, status="CONFLICTING", actor_email=REVIEWER, note="")
    db.rollback()


def test_20_an_assessment_is_reproducible_from_its_evidence_and_evaluator_version(db, verified_claim):
    _uni, program, _req, _row = verified_claim
    applicant = dict(APPLICANT_UK_TRAINED)
    first = engine.assess(db, program, applicant)
    second = engine.assess(db, program, dict(applicant))
    assert first["evidence_fingerprint"] == second["evidence_fingerprint"]
    assert first["verdict"] == second["verdict"]
    assert first["evaluator_version"] == engine.EVALUATOR_VERSION
    assert first["policy_version"]
    # The payload carries everything the decision used, so it can be re-run later.
    assert first["requirement_snapshot"]["min_cgpa"] == 3.0
    assert first["applicant_snapshot"] == applicant
    # A different evaluator version is a different decision provenance, by construction.
    payload = json.dumps(first, sort_keys=True, default=str)
    assert engine.EVALUATOR_VERSION in payload
