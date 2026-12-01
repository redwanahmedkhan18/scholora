"""Campaign 27 — Ask Scholara, asked the ten questions a Bangladeshi applicant actually asks.

Each test is a question, a fixture state, and an assertion about *what the answer may contain*. The
rule under test is the same in every case: an answer may only use evidence that belongs to the
institution, the programme and the level the student asked about, and when that evidence does not
exist the answer must abstain instead of borrowing someone else's.

Fixture names are deliberately synthetic (`Ask Scope University`, `Ask Other University`) so a passing
test can never be mistaken for a verified statement about a real institution.
"""
from __future__ import annotations

from datetime import datetime

import pytest
from app.core.database import SessionLocal
from app.models.crm import AdmissionConstraint, DataVerification
from app.models.education import Country, Program, Scholarship, University
from app.services import assistant_engine, review

T = "TIER_1_OFFICIAL_UNIVERSITY"
REVIEWER = "ask-fixture@example.test"
BASE = "https://ask-scope.example.edu"
OTHER = "https://ask-other.example.edu"


@pytest.fixture()
def db():
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()


def _university(db, *, slug, name, website, city="Test City"):
    country = db.query(Country).filter(Country.iso2 == "US").first()
    if country is None:
        pytest.skip("US is not seeded in this database")
    row = University(country_id=country.id, name=name, slug=slug, city=city,
                     campus=f"{city} campus", website=website, source_url=f"{website}/",
                     source_type=T, confidence="NEEDS_REVIEW", is_published=True, faqs=[],
                     partner_status="PROSPECT", is_featured=False, priority=0, noindex=False,
                     overview=f"{name} is a fixture.")
    db.add(row)
    db.flush()
    return row


def _claim(db, uni, field, value, *, status="NEEDS_REVIEW", url=None):
    row = DataVerification(entity_type="university", entity_id=uni.id, field_name=field,
                           field_value=value, source_url=url or f"{BASE}/{field}",
                           source_type=T, retrieved_at=datetime(2026, 12, 1), status=status)
    db.add(row)
    db.flush()
    return row


def _approve(db, claim):
    review.resolve_field(db, claim, status="VERIFIED", actor_email=REVIEWER, note="read it")
    db.commit()


def _programme(db, uni, *, slug, name, level="MASTER", tuition=None, currency="USD",
               language="English"):
    row = Program(university_id=uni.id, name=name, slug=slug, degree_level=level,
                  discipline="Computer Science", currency=currency, tuition_annual=tuition,
                  language=language, duration_months=12, is_published=True)
    db.add(row)
    db.flush()
    return row


def _verified_institution(db, *, slug="ask-scope-university", name="Ask Scope University",
                          website=BASE, levels=("general", "undergraduate", "graduate", "doctoral")):
    uni = _university(db, slug=slug, name=name, website=website)
    for field, value in (("official_name", name), ("website", website)):
        _approve(db, _claim(db, uni, field, value))
    field_for = {"general": "admissions_page", "undergraduate": "admissions_page_undergraduate",
                 "graduate": "admissions_page_graduate", "doctoral": "admissions_page_doctoral"}
    urls = {"general": f"{website}/apply", "undergraduate": f"{website}/ug/apply",
            "graduate": f"{website}/masters/apply", "doctoral": f"{website}/phd/apply"}
    for level in levels:
        _approve(db, _claim(db, uni, field_for[level], urls[level]))
    return uni


def _cleanup(db, *unis):
    for uni in unis:
        db.query(Scholarship).filter(Scholarship.university_id == uni.id).delete()
        db.query(AdmissionConstraint).filter(AdmissionConstraint.entity_id == uni.id).delete()
        db.query(DataVerification).filter(DataVerification.entity_id == uni.id).delete()
        for programme in db.query(Program).filter(Program.university_id == uni.id).all():
            db.query(DataVerification).filter(DataVerification.entity_type == "program",
                                              DataVerification.entity_id == programme.id).delete()
            db.delete(programme)
        db.delete(uni)
    db.commit()


def _ask(db, question):
    return assistant_engine.ask(db, question)


# ------------------------------------------------------------------ 1 & 10: eligibility
def test_an_hsc_eligibility_question_abstains_without_a_verified_claim(db):
    uni = _verified_institution(db, slug="ask-scope-university", name="Ask Scope University")
    try:
        answer = _ask(db, "Is a Bangladeshi HSC applicant eligible at Ask Scope University?")
        assert answer["grounded"] is False, answer
        assert answer["sources"] == []
        assert "Bangladesh" in answer["answer"]
        assert BASE not in answer["answer"], "a general admissions page is not eligibility evidence"
    finally:
        _cleanup(db, uni)


def test_a_verified_eligibility_claim_answers_with_its_own_source(db):
    uni = _verified_institution(db, slug="ask-scope-university", name="Ask Scope University")
    try:
        claim = _claim(db, uni, "bangladesh_eligibility", "VERIFIED_BANGLADESH_ELIGIBLE")
        _approve(db, claim)
        answer = _ask(db, "Does Ask Scope University accept Bangladesh qualifications?")
        assert answer["grounded"] is True, answer
        assert "Bangladesh" in answer["answer"]
        sources = str(answer.get("sources"))
        assert BASE in sources
    finally:
        _cleanup(db, uni)


def test_a_general_international_page_is_never_promoted_to_an_eligibility_answer(db):
    uni = _verified_institution(db, slug="ask-scope-university", name="Ask Scope University")
    try:
        _approve(db, _claim(db, uni, "bangladesh_eligibility",
                            "INTERNATIONAL_ADMISSIONS_OPEN_BANGLADESH_UNCONFIRMED"))
        answer = _ask(db, "Is a Bangladeshi student eligible for admission at Ask Scope University?")
        # The claim itself says "international admissions open, Bangladesh not confirmed", so the
        # answer must repeat that limitation rather than turn it into an eligibility finding.
        assert "not confirm" in answer["answer"].lower() or "does not confirm" in \
            answer["answer"].lower(), answer["answer"]
    finally:
        _cleanup(db, uni)


# ------------------------------------------------------------------ 2 & 6: language / level
def test_an_english_requirement_question_does_not_borrow_another_level(db):
    uni = _verified_institution(db, slug="ask-scope-university", name="Ask Scope University")
    try:
        # An undergraduate-only IELTS figure.
        claim = _claim(db, uni, "ielts_overall", "6.0")
        _approve(db, claim)
        answer = _ask(db, "What IELTS score does Ask Scope University require for a master's "
                          "in Computer Science?")
        text = answer["answer"].lower()
        assert not ("6.0" in text and "master" in text and answer["grounded"]), (
            "an undergraduate figure must not answer a master's question")
    finally:
        _cleanup(db, uni)


def test_a_programme_without_a_verified_fee_abstains_on_tuition(db):
    uni = _verified_institution(db, slug="ask-scope-university", name="Ask Scope University")
    _programme(db, uni, slug="ask-msc-cs", name="MSc Computer Science", tuition=19500.0)
    try:
        answer = _ask(db, "What is the tuition for MSc Computer Science at Ask Scope University?")
        assert "19,500" not in answer["answer"] and "19500" not in answer["answer"], (
            "an unverified stored fee is not a verified answer")
    finally:
        _cleanup(db, uni)


def test_a_programme_with_a_verified_fee_answers_with_it(db):
    uni = _verified_institution(db, slug="ask-scope-university", name="Ask Scope University")
    programme = _programme(db, uni, slug="ask-msc-cs", name="MSc Computer Science", tuition=19500.0)
    try:
        claim = DataVerification(entity_type="program", entity_id=programme.id,
                                 field_name="tuition_annual", field_value="19500",
                                 source_url=f"{BASE}/masters/cs/fees", source_type=T,
                                 retrieved_at=datetime(2026, 12, 1), status="NEEDS_REVIEW")
        db.add(claim)
        db.flush()
        _approve(db, claim)
        answer = _ask(db, "What is the tuition for MSc Computer Science at Ask Scope University?")
        assert "19,500" in answer["answer"] or "19500" in answer["answer"], answer["answer"]
    finally:
        _cleanup(db, uni)


# ------------------------------------------------------------------ 3 & 9: conditions
def test_a_study_gap_question_answers_only_from_a_verified_condition(db):
    uni = _verified_institution(db, slug="ask-scope-university", name="Ask Scope University")
    try:
        claim = _claim(db, uni, "admission_constraints", "maximum study gap: two years")
        db.add(AdmissionConstraint(
            verification_id=claim.id, entity_type="university", entity_id=uni.id,
            nationality_iso2="BD", constraint_kind="STUDY_GAP_MAX_YEARS",
            admissions_level="undergraduate", value_int=2,
            official_label="Foundation and undergraduate programs: max. 2 years",
            evidence_excerpt="for citizens of Bangladesh ... max. 2 years",
            source_url=f"{BASE}/conditions", source_type=T,
            retrieved_at=datetime(2026, 12, 1)))
        db.commit()
        pending = _ask(db, "Does Ask Scope University accept applicants with a study gap?")
        assert "2 year" not in pending["answer"].lower(), (
            "an unapproved condition is not a published rule")

        _approve(db, claim)
        answered = _ask(db, "Does Ask Scope University accept applicants with a study gap?")
        assert "2 year" in answered["answer"].lower(), answered["answer"]
    finally:
        _cleanup(db, uni)


# ------------------------------------------------------------------ 4 & 5: money and dates
def test_a_scholarship_question_does_not_invent_coverage(db):
    uni = _verified_institution(db, slug="ask-scope-university", name="Ask Scope University")
    try:
        db.add(Scholarship(country_id=uni.country_id, university_id=uni.id,
                           name="Ask Scope Merit Award", slug="ask-scope-merit-award",
                           amount_type="FIXED", amount_value=5000.0, currency="USD",
                           covers_tuition=True, covers_living=False,
                           eligibility_summary="A partial tuition award.",
                           source_url=f"{BASE}/awards", source_type=T,
                           confidence="NEEDS_REVIEW", is_published=True))
        db.commit()
        answer = _ask(db, "Does the Ask Scope Merit Award cover living expenses?")
        assert "living" not in answer["answer"].lower() or "not" in answer["answer"].lower(), (
            answer["answer"])
    finally:
        _cleanup(db, uni)


def test_a_deadline_question_abstains_without_an_approved_cycle(db):
    uni = _verified_institution(db, slug="ask-scope-university", name="Ask Scope University")
    try:
        answer = _ask(db, "What is the next application deadline at Ask Scope University?")
        assert answer["grounded"] is False, answer
        assert answer["sources"] == []
    finally:
        _cleanup(db, uni)


# ------------------------------------------------------------------ 7 & 8: isolation
def test_a_doctoral_question_uses_the_doctoral_page_not_the_master_s(db):
    uni = _verified_institution(db, slug="ask-scope-university", name="Ask Scope University")
    try:
        answer = _ask(db, "What are the doctoral admission requirements at Ask Scope University?")
        text = answer["answer"]
        assert f"{BASE}/phd/apply" in text, text
        # The card may list other levels as links; what must never happen is a master's *claim* being
        # presented as the doctoral answer, so the doctoral page is the one carrying the entry point.
        assert text.index(f"{BASE}/phd/apply") < text.index("Details not shown")
    finally:
        _cleanup(db, uni)


def test_one_institution_never_answers_for_another(db):
    approved = _verified_institution(db, slug="ask-scope-university", name="Ask Scope University")
    pending = _university(db, slug="ask-other-university", name="Ask Other University",
                          website=OTHER)
    _claim(db, pending, "official_name", "Ask Other University")
    db.commit()
    try:
        answer = _ask(db, "What are the admission requirements at Ask Other University?")
        assert answer["grounded"] is False, answer
        assert answer["sources"] == []
        assert BASE not in answer["answer"], "the verified neighbour's URL leaked"
        assert "Ask Other University" in answer["answer"]
    finally:
        _cleanup(db, approved, pending)
