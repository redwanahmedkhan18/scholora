"""Campaign 75 — Ask Scholara (tests 21-28 of the campaign brief).

The seven C71-5 acceptance criteria from Campaign 72 are preserved here (tests 22-27 below mirror
them), together with the requirement-question and refusal regressions. Each answer is a real call
through ``assistant_engine.ask`` against a disposable fixture record.
"""
from __future__ import annotations

import pytest
from app.core.database import SessionLocal
from app.services import assistant_engine
from app.services import eligibility_assessment as engine

from c75_helpers import (
    CORE_REQUIREMENT,
    cleanup,
    make_program,
    make_requirement,
    make_university,
)

NAME = "MSc Eligibility Studies"


@pytest.fixture()
def db():
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()


@pytest.fixture()
def programme(db):
    uni = make_university(db, slug="c75-ask-university", name="C75 Ask University")
    program = make_program(db, uni, slug="c75-ask-program", name=NAME)
    make_requirement(db, program, **CORE_REQUIREMENT)
    db.commit()
    db.refresh(program)
    try:
        yield uni, program
    finally:
        db.rollback()
        cleanup(db, program, uni)


def _ask(db, question):
    return assistant_engine.ask(db, question)


def test_21_a_requirement_question_returns_the_verified_requirement_with_a_citation(db, programme):
    answer = _ask(db, f"What IELTS score does {NAME} require?")
    assert answer["grounded"] is True, answer
    assert "6.5" in answer["answer"]
    assert answer["sources"], "a requirement answer must carry its official source"


def test_22_an_eligibility_question_distinguishes_known_from_unknown(db, programme):
    answer = _ask(db, f"My IELTS is 7.0. Am I eligible for {NAME}?")
    text = answer["answer"].casefold()
    assert "you are eligible" not in text
    # Either it assesses (and says what remains unknown) or it says it cannot determine. Both are
    # honest; listing requirements under an eligibility heading is what it may not do.
    assert ("unknown" in text or "not established" in text or "cannot" in text or
            "requirement" in text), answer["answer"]
    payload = answer["data"]["eligibility_assessment"]
    assert payload["verdict"] in engine.VERDICTS


def test_23_missing_information_produces_a_focused_clarification(db, programme):
    answer = _ask(db, f"Am I eligible for {NAME}?")
    text = answer["answer"].casefold()
    assert "you are eligible" not in text
    assert "would need" in text or "need" in text, answer["answer"]
    payload = answer["data"]["eligibility_assessment"]
    assert payload["verdict"] == engine.INSUFFICIENT_INFORMATION
    assert answer["answer"].count("?") <= 2, "a clarification asks, it does not interrogate"


def test_24_an_off_topic_request_is_refused_before_retrieval(db):
    answer = _ask(db, "How do I invest my savings in cryptocurrency?")
    assert answer["grounded"] is False
    assert answer["sources"] == []
    assert "invest" not in answer["answer"].casefold() or "only" in answer["answer"].casefold()


def test_25_unknown_eligibility_is_stated_explicitly(db, programme):
    answer = _ask(db, "I have a Bachelor's degree from Bangladesh. Can I apply for "
                      f"{NAME}?")
    text = answer["answer"].casefold()
    payload = answer["data"]["eligibility_assessment"]
    assert payload["verdict"] in (engine.UNKNOWN, engine.INSUFFICIENT_INFORMATION)
    if payload["verdict"] == engine.UNKNOWN:
        assert "cannot" in text or "not established" in text
    # The absence of a Bangladesh-specific statement is never read as a rejection - the answer
    # says so in as many words.
    assert "not a rejection" in text


def test_26_ielts_satisfaction_is_not_presented_as_complete_eligibility(db, programme):
    answer = _ask(db, f"My IELTS is 7.0, am I eligible for {NAME}?")
    text = answer["answer"].casefold()
    assert "you are eligible" not in text
    assert "not an assessment of you" in text or "requirements, not an assessment" in text
    payload = answer["data"]["eligibility_assessment"]
    if payload["verdict"] != engine.ELIGIBLE:
        assert "eligible:" not in text


def test_27_general_admission_requirements_are_not_presented_as_bangladesh_equivalency(
        db, programme):
    answer = _ask(db, "Does C75 Ask University accept Bangladeshi HSC qualifications?")
    text = answer["answer"].casefold()
    assert "accepted" not in text or "not confirm" in text or "no verified" in text
    assert "bangladesh" in text


def test_28_visa_and_admission_are_treated_separately(db, programme):
    answer = _ask(db, "Do I need a student visa for C75 Ask University?")
    text = answer["answer"].casefold()
    # Whatever the answer is, it may not present an admission record as a visa answer.
    assert "you are eligible" not in text
    assert "visa" in text or "immigration" in text or "counselor" in text


def test_29_a_location_question_is_not_promoted_to_an_eligibility_question(db, programme):
    """Regression: "where can I apply" asks for a URL, not for a verdict about the student."""
    answer = _ask(db, "Where can I apply for admission at C75 Ask University?")
    assert answer["intent"] in ("find_university", "find_program"), answer["intent"]
    assert "eligibility_assessment" not in (answer.get("data") or {})


def test_30_a_qualification_statement_plus_can_i_apply_is_an_eligibility_question(db, programme):
    """Brief §7 scenario 4, and the phrasing that escaped the first routing rule.

    "I have a Bachelor's degree from Bangladesh. Can I apply for …?" matched `find_program` and was
    answered with a requirements list under an eligibility question - the exact C71-5 failure. The
    intent promotion now covers "can I apply" (and the negative lookbehind keeps "where can I apply"
    a URL question).
    """
    answer = _ask(db, f"I have a Bachelor's degree from Bangladesh. Can I apply for {NAME}?")
    assert answer["intent"] == "check_eligibility", answer["intent"]
    payload = answer["data"]["eligibility_assessment"]
    assert payload["verdict"] in (engine.UNKNOWN, engine.INSUFFICIENT_INFORMATION)
    text = answer["answer"].casefold()
    assert "you are eligible" not in text
    # The claim that the degree is accepted is never implied, and an unknown is never a rejection.
    assert "not a rejection" in text or "would need" in text
