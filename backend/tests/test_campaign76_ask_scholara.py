"""Campaign 76 — Ask Scholara against the newly captured evidence (brief §9 and §10 items 24-30).

Every scenario is asked through the real `assistant_engine.ask`, against a disposable institution and
programme, in the three evidence states the campaign actually has to handle:

* **approved** - a reviewer has verified a Bangladesh statement (what Campaign 77 will produce);
* **captured, unreviewed** - exactly what this campaign's capture produces today;
* **conflicted** - a verified statement beside an unresolved dispute.

The property each test protects is the same: the assistant may explain exactly what the record says,
and it may not extend that record one inch beyond its scope.
"""
from __future__ import annotations

import pytest
from app.core.database import SessionLocal
from app.models.crm import DataVerification
from app.services import assistant_engine
from app.services import eligibility_assessment as engine

from c75_helpers import (
    APPLICANT_BANGLADESH,
    CORE_REQUIREMENT,
    REVIEWER,
    cleanup,
    make_program,
    make_requirement,
    make_university,
    utc,
)

UNI_NAME = "C76 Evidence University"
PROGRAMME = "MSc Evidence Studies"
STATEMENT = ("Students must have a three-year bachelor\u2019s and obtained at least a "
             "Second Class/2.25 CGPA (on a 4.0 scale) or better.")
SOURCE = "https://c76-evidence.example.edu/bangladesh"


@pytest.fixture()
def db():
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()


def _core_verified(db, uni):
    """Approve the institution's identity claims so it is describable (Campaign 27 boundary).

    Without this the assistant refuses to discuss the institution at all - which is correct
    behaviour, and the reason this fixture has to establish it before testing a statement about
    Bangladeshi qualifications.
    """
    from app.services import review

    # Claim the *stored* values: a claim that attests a different value than the record holds
    # fails the derivation with evidence_mismatch (Campaign 71), which is correct.
    for field, value in (("official_name", uni.name),
                         ("website", uni.website),
                         ("admissions_page", f"{uni.website.rstrip('/')}/apply")):
        row = DataVerification(entity_type="university", entity_id=uni.id, field_name=field,
                               field_value=value, source_url="https://c76-evidence.example.edu/",
                               source_type="TIER_1_OFFICIAL_UNIVERSITY", retrieved_at=utc(-1),
                               status="NEEDS_REVIEW")
        db.add(row)
        db.flush()
        review.resolve_field(db, row, status="VERIFIED", actor_email=REVIEWER, note="c76 core")
    db.commit()


@pytest.fixture()
def setup(db):
    """A university (describable), a programme, and verified recorded requirements."""
    uni = make_university(db, slug="c76-evidence-university", name=UNI_NAME)
    program = make_program(db, uni, slug="c76-evidence-program", name=PROGRAMME)
    make_requirement(db, program, **CORE_REQUIREMENT)
    _core_verified(db, uni)
    db.commit()
    db.refresh(program)
    try:
        yield uni, program
    finally:
        db.rollback()
        cleanup(db, program, uni)


def _bd_claim(db, uni, *, status="NEEDS_REVIEW", entity_type="university",
              entity_id=None, excerpt=STATEMENT, scope="Bangladesh"):
    row = DataVerification(entity_type=entity_type,
                           entity_id=entity_id if entity_id is not None else uni.id,
                           field_name="bangladesh_eligibility",
                           field_value="VERIFIED_BANGLADESH_ELIGIBLE",
                           source_url=SOURCE, source_type="TIER_1_OFFICIAL_UNIVERSITY",
                           retrieved_at=utc(-1), status=status,
                           evidence_excerpt=excerpt, evidence_scope=scope)
    db.add(row)
    db.commit()
    return row


def _approve(db, row):
    from app.services import review

    review.resolve_field(db, row, status="VERIFIED", actor_email=REVIEWER, note="c76 review")
    db.commit()
    db.refresh(row)


def test_24_a_verified_narrow_equivalency_is_explained_with_its_source(db, setup):
    """Scenario 1: the approved statement is quoted, cited, and not widened."""
    uni, _program = setup
    _approve(db, _bd_claim(db, uni))
    answer = assistant_engine.ask(
        db, f"Does {UNI_NAME} accept a three-year Bangladeshi bachelor's degree?")
    text = answer["answer"].casefold()
    assert "bangladesh" in text
    # The verified position is stated, with its provenance available to the student.
    assert "verified" in text or "verified record" in text
    urls = {c.get("url") for c in answer.get("sources") or []}
    assert SOURCE in urls, answer.get("sources")
    # And it is not a promise: the institution's own document still governs the details.
    assert "official" in text


def test_25_no_generalisation_beyond_the_statement_scope(db, setup):
    """Scenario 2: a programme-scoped statement does not answer for another programme."""
    uni, program = setup
    other = make_program(db, uni, slug="c76-other-program", name="MSc Other Studies")
    db.commit()
    # A statement captured only for `other`; the question is about the programme that has none.
    row = DataVerification(entity_type="program", entity_id=other.id,
                           field_name="bangladesh_eligibility",
                           field_value="VERIFIED_BANGLADESH_ELIGIBLE", source_url=SOURCE,
                           source_type="TIER_1_OFFICIAL_UNIVERSITY", retrieved_at=utc(-1),
                           status="NEEDS_REVIEW", evidence_excerpt=STATEMENT,
                           evidence_scope="Bangladesh")
    db.add(row)
    db.commit()
    _approve(db, row)
    try:
        result = engine.assess(db, program, dict(APPLICANT_BANGLADESH))
        equivalency = next(d for d in result["dimensions"] if d["key"] == "academic_equivalency")
        assert equivalency["outcome"] == engine.OUTCOME_UNKNOWN
        answer = assistant_engine.ask(db, f"Do I qualify for {PROGRAMME} at {UNI_NAME} with my "
                                          f"Bangladeshi bachelor's?")
        assert answer["answer"].casefold().count("accepted") == 0 or \
            "not verify" in answer["answer"].casefold() or \
            "cannot" in answer["answer"].casefold(), answer["answer"]
    finally:
        db.rollback()
        cleanup(db, other, None)


def test_26_captured_but_unreviewed_evidence_is_reported_as_unverified(db, setup):
    """Scenario 3 and brief item 26: capture is not verification."""
    uni, _program = setup
    _bd_claim(db, uni)                      # NEEDS_REVIEW, as this campaign leaves it
    answer = assistant_engine.ask(
        db, f"Is a Bangladeshi bachelor's degree accepted at {UNI_NAME}?")
    text = answer["answer"].casefold()
    assert "no verified" in text or "not verified" in text or "cannot" in text
    assert "accepted (verified)" not in text


def test_27_requirements_are_never_described_as_individual_eligibility(db, setup):
    """Scenario 5: one verified rule must not become a personal verdict."""
    uni, _program = setup
    _approve(db, _bd_claim(db, uni))
    answer = assistant_engine.ask(
        db, f"Am I eligible for {PROGRAMME} at {UNI_NAME} with a Bangladeshi bachelor's?")
    text = answer["answer"].casefold()
    assert "you are eligible" not in text
    payload = answer["data"].get("eligibility_assessment") or {}
    # The equivalency may be satisfied; the *decision* still needs the other mandatory dimensions,
    # which are unverified in this fixture beyond what CORE_REQUIREMENT records.
    assert payload.get("verdict") in engine.VERDICTS
    assert "not an assessment of you" in text or "do not have a verified" in text or \
        "would need" in text or "cannot" in text


def test_28_citations_point_at_the_evidence_that_was_used(db, setup):
    uni, _program = setup
    _approve(db, _bd_claim(db, uni))
    answer = assistant_engine.ask(db, f"Does {UNI_NAME} accept Bangladesh qualifications?")
    sources = answer.get("sources") or []
    assert sources, "a verified statement must be cited"
    assert any(c.get("url") == SOURCE for c in sources)
    assert all(c.get("url", "").startswith("https://") for c in sources)


def test_29_off_topic_is_still_refused_before_retrieval(db):
    answer = assistant_engine.ask(db, "Write me a poem about the stock market.")
    assert answer["grounded"] is False
    assert answer["sources"] == []


def test_30_conflicting_evidence_is_explained_not_hidden(db, setup):
    """Scenario 6: a verified statement beside an unresolved dispute is a conflict, not an answer."""
    uni, program = setup
    good = _bd_claim(db, uni)
    _approve(db, good)
    disputed = DataVerification(entity_type="university", entity_id=uni.id,
                                field_name="bangladesh_eligibility",
                                field_value="BANGLADESH_QUALIFICATION_RESTRICTED",
                                source_url="https://c76-evidence.example.edu/bangladesh-paused",
                                source_type="TIER_1_OFFICIAL_UNIVERSITY", status="CONFLICTING",
                                retrieved_at=utc(-1),
                                conflict_with="the institution's own page states recruitment is paused")
    db.add(disputed)
    db.commit()
    try:
        result = engine.assess(db, program, dict(APPLICANT_BANGLADESH))
        assert result["verdict"] == engine.CONFLICTING_EVIDENCE
        answer = assistant_engine.ask(db, f"Do I qualify for {PROGRAMME} with a Bangladeshi "
                                          f"bachelor's?")
        text = answer["answer"].casefold()
        assert "conflict" in text or "disagree" in text
        # The friendly value is not presented as settled.
        assert "accepted (verified)" not in text
    finally:
        db.rollback()
