"""Campaign 27 — the four facts that were being answered by one field.

A student's question has four parts, and before this campaign the register-derived state treated them
as one:

1. *does this institution exist and can we describe it?* — core fields;
2. *where does one apply, at which level?* — admissions page fields;
3. *is a Bangladeshi applicant eligible?* — `bangladesh_eligibility`;
4. *what conditions does the institution publish for that applicant?* — `admission_constraints`.

A row answering (3) that nobody had decided withheld the answer to (1) and (2) for thirteen Japanese
institutions: the student could not be told where to apply because we had not verified something about
a cohort. These tests fix the boundary in place, in both directions - a supplementary row must not
withhold, and it must never certify anything either.
"""
from __future__ import annotations

import importlib.util
from datetime import datetime
from pathlib import Path

import pytest
from app.core import verification_policy as policy
from app.core.database import SessionLocal
from app.models.crm import AdmissionConstraint, DataVerification
from app.models.education import Country, University
from app.services import admissions, assistant_engine, bangladesh, constraints, review
from sqlalchemy import select

T = "TIER_1_OFFICIAL_UNIVERSITY"
REVIEWER = "fixture-reviewer@example.test"
BASE = "https://eligibility-separation.example.edu"


@pytest.fixture()
def db():
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()


def _university(db, *, slug="eligibility-separation-university", name="Eligibility Separation Univ"):
    country = db.execute(select(Country).where(Country.iso2 == "JP")).scalars().first()
    if country is None:
        pytest.skip("Japan is not seeded in this database")
    row = University(country_id=country.id, name=name, slug=slug, city="Test City",
                     campus="Test Campus", website=BASE, source_url=f"{BASE}/",
                     source_type=T, confidence="NEEDS_REVIEW", is_published=True, faqs=[],
                     partner_status="PROSPECT", is_featured=False, priority=0, noindex=False,
                     overview="Campaign 27 separation fixture.")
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
    review.resolve_field(db, claim, status="VERIFIED", actor_email=REVIEWER, note="checked")
    db.commit()


def _cleanup(db, uni):
    db.query(AdmissionConstraint).filter(AdmissionConstraint.entity_type == "university",
                                         AdmissionConstraint.entity_id == uni.id).delete()
    db.query(DataVerification).filter(DataVerification.entity_id == uni.id).delete()
    db.delete(uni)
    db.commit()


def _core_verified(db, uni):
    for field, value in (("official_name", uni.name), ("website", BASE),
                         ("admissions_page", f"{BASE}/apply")):
        _approve(db, _claim(db, uni, field, value))


# ------------------------------------------------------------------ the separation itself
def test_an_undecided_eligibility_row_does_not_withhold_the_institution(db):
    uni = _university(db)
    try:
        _core_verified(db, uni)
        _claim(db, uni, "bangladesh_eligibility", "BANGLADESH_ELIGIBILITY_NOT_VERIFIED")
        db.commit()
        derivation = review.explain_entity_state(db, "university", uni.id)
        assert derivation["state"] == "VERIFIED", derivation
        assert derivation["supplementary"] == {"bangladesh_eligibility": "NEEDS_REVIEW"}
        # The institution is described; the eligibility is *not* asserted.
        assert uni.id not in policy.verified_field_values(db, "bangladesh_eligibility")
        state = bangladesh.eligibility(db, university_id=uni.id)
        assert state["status"] == bangladesh.BANGLADESH_ELIGIBILITY_NOT_VERIFIED
        assert state["verified"] is False
    finally:
        _cleanup(db, uni)


def test_a_supplementary_row_can_never_promote_an_institution(db):
    """The other direction: a row about a cohort must not stand in for the institution's identity."""
    uni = _university(db, slug="supplementary-only-university", name="Supplementary Only University")
    try:
        _claim(db, uni, "bangladesh_eligibility", "VERIFIED_BANGLADESH_ELIGIBLE")
        db.commit()
        derivation = review.explain_entity_state(db, "university", uni.id)
        assert derivation["state"] == "NEEDS_REVIEW"
        assert derivation["reason"] == "no_register", derivation
    finally:
        _cleanup(db, uni)


def test_a_verified_eligibility_claim_is_still_the_only_thing_shown(db):
    uni = _university(db, slug="eligible-university", name="Eligible University")
    try:
        _core_verified(db, uni)
        claim = _claim(db, uni, "bangladesh_eligibility", "VERIFIED_BANGLADESH_ELIGIBLE")
        db.commit()
        assert bangladesh.eligibility(db, university_id=uni.id)["verified"] is False
        _approve(db, claim)
        state = bangladesh.eligibility(db, university_id=uni.id)
        assert state["verified"] is True
        assert state["status"] == "VERIFIED_BANGLADESH_ELIGIBLE"
        assert state["source_url"]
    finally:
        _cleanup(db, uni)


def test_the_assistant_still_abstains_on_eligibility_without_a_verified_claim(db):
    uni = _university(db, slug="abstain-eligibility-university",
                      name="Abstain Eligibility University")
    try:
        _core_verified(db, uni)
        _claim(db, uni, "bangladesh_eligibility", "BANGLADESH_ELIGIBILITY_NOT_VERIFIED")
        db.commit()
        answer = assistant_engine.ask(
            db, "Is a Bangladeshi HSC applicant eligible at Abstain Eligibility University?")
        assert answer["grounded"] is False, answer
        assert answer["sources"] == []
        assert "Bangladesh" in answer["answer"]
        assert BASE not in answer["answer"], "no unverified URL may be used as evidence"
    finally:
        _cleanup(db, uni)


def test_the_japan_importer_never_writes_an_unsourced_eligibility_row(db):
    """The root cause: an absence of knowledge was written as an official claim with no source."""
    spec = importlib.util.spec_from_file_location(
        "campaign16_japan_import",
        Path(__file__).resolve().parent.parent / "scripts" / "campaign16_japan_import.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    uni = _university(db, slug="importer-eligibility-university",
                      name="Importer Eligibility University")
    try:
        row = {"slug": uni.slug, "name": uni.name, "website": BASE, "campus": None,
               "institution_type": None, "source_url": BASE, "verified_fields": []}
        module._evidence(db, uni, row)
        db.commit()
        made = (db.query(DataVerification)
                .filter(DataVerification.entity_id == uni.id,
                        DataVerification.field_name == "bangladesh_eligibility").all())
        assert made == [], "no eligibility row is written when no source states one"

        row_open = dict(row, slug="ritsumeikan-university")
        module._evidence(db, uni, row_open)
        db.commit()
        made = (db.query(DataVerification)
                .filter(DataVerification.entity_id == uni.id,
                        DataVerification.field_name == "bangladesh_eligibility").all())
        assert len(made) == 1
        assert made[0].source_url, "a status row without a source is never written"
        assert made[0].status != "VERIFIED"
    finally:
        _cleanup(db, uni)


# ------------------------------------------------------------------ published conditions
def _constraint(db, uni, *, nationality="BD", years=2, claim=None):
    row = AdmissionConstraint(
        verification_id=claim.id if claim else None, entity_type="university", entity_id=uni.id,
        nationality_iso2=nationality, constraint_kind="STUDY_GAP_MAX_YEARS",
        admissions_level="undergraduate", value_int=years,
        official_label="a maximum of two years may elapse between studies",
        evidence_excerpt="applicants from Bangladesh must not have a study gap of more than two years",
        source_url=f"{BASE}/admissions/study-gap", source_type=T,
        retrieved_at=datetime(2026, 12, 1))
    db.add(row)
    db.flush()
    return row


def test_a_constraint_is_invisible_until_its_claim_is_approved(db):
    uni = _university(db, slug="constraint-university", name="Constraint University")
    try:
        _core_verified(db, uni)
        claim = _claim(db, uni, "admission_constraints", "maximum study gap: 2 years")
        _constraint(db, uni, claim=claim)
        db.commit()
        assert constraints.for_university(db, uni.id, nationality_iso2="BD")["status"] == \
            "NONE_RECORDED"
        assert constraints.summary_for_students(db, uni.id)["answerable"] is False

        _approve(db, claim)
        payload = constraints.for_university(db, uni.id, nationality_iso2="BD")
        assert payload["status"] == "VERIFIED"
        assert len(payload["nationality"]) == 1
        assert payload["nationality"][0]["value_int"] == 2
        assert payload["nationality"][0]["source_url"] == f"{BASE}/admissions/study-gap"
        # And the institution is still describable, independently of the constraint's decision.
        assert review.explain_entity_state(db, "university", uni.id)["state"] == "VERIFIED"
    finally:
        _cleanup(db, uni)


def test_a_constraint_for_another_nationality_is_not_a_bangladesh_answer(db):
    uni = _university(db, slug="other-nationality-university", name="Other Nationality University")
    try:
        _core_verified(db, uni)
        claim = _claim(db, uni, "admission_constraints", "study gap rule")
        _constraint(db, uni, nationality="IN", claim=claim)
        _approve(db, claim)
        payload = constraints.for_university(db, uni.id, nationality_iso2="BD")
        assert payload["nationality"] == []
        assert payload["international"] == []
        assert constraints.summary_for_students(db, uni.id)["answerable"] is False
    finally:
        _cleanup(db, uni)


def test_a_general_constraint_is_labelled_international_not_bangladeshi(db):
    uni = _university(db, slug="general-constraint-university",
                      name="General Constraint University")
    try:
        _core_verified(db, uni)
        claim = _claim(db, uni, "admission_constraints", "all international applicants")
        _constraint(db, uni, nationality=None, claim=claim)
        _approve(db, claim)
        payload = constraints.for_university(db, uni.id, nationality_iso2="BD")
        assert payload["nationality"] == []
        assert len(payload["international"]) == 1
        assert payload["international"][0]["scope"] == "international"
        assert constraints.summary_for_students(db, uni.id)["answerable"] is False
    finally:
        _cleanup(db, uni)


# ------------------------------------------------------------------ admissions levels
def test_doctoral_admissions_are_their_own_level(db):
    """Before Campaign 27, `graduate` covered master's and doctoral, so a PhD question had no page."""
    uni = _university(db, slug="doctoral-level-university", name="Doctoral Level University")
    try:
        _core_verified(db, uni)
        _approve(db, _claim(db, uni, "admissions_page_graduate", f"{BASE}/masters/apply"))
        _approve(db, _claim(db, uni, "admissions_page_doctoral", f"{BASE}/phd/apply"))
        links = admissions.admissions_links(db, uni.id)
        levels = {item["level"]: item["url"] for item in links}
        assert levels["graduate"] == f"{BASE}/masters/apply"
        assert levels["doctoral"] == f"{BASE}/phd/apply"
        assert "undergraduate" not in levels, "a level that was never claimed is simply absent"
        by_level = admissions.link_for_level(db, uni.id, "doctoral")
        assert by_level["url"] == f"{BASE}/phd/apply"
        assert admissions.link_for_level(db, uni.id, "undergraduate") is None
    finally:
        _cleanup(db, uni)


def test_the_cycle_vocabulary_knows_the_doctoral_level():
    from app.services import cycle_review

    assert cycle_review._level("admissions_page_doctoral") == "doctoral"
    assert cycle_review._level("admissions_page_graduate") == "graduate"
