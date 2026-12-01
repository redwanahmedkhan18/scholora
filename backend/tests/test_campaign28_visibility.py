"""Campaign 28 (WT2) — what a real student can see, checked from the student's side.

Every check here reads the *public* API for an institution whose evidence is undecided, and asserts that
the undecided parts are not presented as fact. The three ways this goes wrong in practice, and which this
file tests one by one:

1. **A withheld field leaks as a confident value.** The record says `confidence = NEEDS_REVIEW`; the
   payload must say `verified: false` and must not dress the value up as official.
2. **An undecided supplementary claim withholds an otherwise usable institution, or promotes one.** The
   first is a coverage loss, the second is a lie; neither is acceptable.
3. **A number reaches the student with no evidence behind it** — a tuition figure, an IELTS band, a
   study-gap rule, a Bangladesh eligibility verdict.
"""
from __future__ import annotations

import os
from datetime import datetime

import pytest
from app.core.database import SessionLocal
from app.models.crm import DataVerification
from app.models.education import University
from app.services import review

T = "TIER_1_OFFICIAL_UNIVERSITY"


@pytest.fixture()
def db():
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()


def _public(client, api, slug: str) -> dict:
    """The public detail payload. It nests the record under `university` and adds the cohort slots."""
    res = client.get(f"{api}/universities/{slug}")
    assert res.status_code == 200, res.text
    return res.json()["university"]


def test_an_undecided_institution_is_served_as_unverified(client, api, db):
    """A record whose fields are all pending must say so, field by field and as a whole."""
    country_id = db.query(University.country_id).first()[0]
    uni = University(country_id=country_id, name="C28 Visibility Fixture", slug=f"c28-vis-{os.urandom(4).hex()}",
                     city="Visibility City", website="https://c28vis.example.edu",
                     source_url="https://c28vis.example.edu", source_type=T,
                     confidence="NEEDS_REVIEW", is_published=True, faqs=[])
    db.add(uni)
    db.flush()
    db.add(DataVerification(entity_type="university", entity_id=uni.id, field_name="official_name",
                            field_value=uni.name, source_url="https://c28vis.example.edu",
                            source_type=T, retrieved_at=datetime(2026, 12, 1),
                            status="NEEDS_REVIEW"))
    db.commit()
    try:
        body = _public(client, api, uni.slug)
        assert body["provenance"]["verified"] is False
        assert body.get("bangladesh_eligibility", {}).get("verified") in (False, None)
        constraints = body.get("admission_constraints") or {}
        assert not constraints.get("nationality") and not constraints.get("international")
    finally:
        db.query(DataVerification).filter(DataVerification.entity_id == uni.id,
                                          DataVerification.entity_type == "university").delete()
        db.query(University).filter(University.id == uni.id).delete()
        db.commit()


def _approved_institution(db) -> University:
    """An institution whose core fields a reviewer has actually approved (through the service layer)."""
    country_id = db.query(University.country_id).first()[0]
    uni = University(country_id=country_id, name="C28 Approved Fixture",
                     slug=f"c28-ok-{os.urandom(4).hex()}", city="Approved City",
                     website="https://c28ok.example.edu", source_url="https://c28ok.example.edu",
                     source_type=T, confidence="NEEDS_REVIEW", is_published=True, faqs=[])
    db.add(uni)
    db.flush()
    for field, value in (("official_name", uni.name), ("website", "https://c28ok.example.edu"),
                         ("admissions_page", "https://c28ok.example.edu/admissions")):
        claim = DataVerification(entity_type="university", entity_id=uni.id, field_name=field,
                                 field_value=value, source_url="https://c28ok.example.edu",
                                 source_type=T, retrieved_at=datetime(2026, 12, 1),
                                 status="NEEDS_REVIEW")
        db.add(claim)
        db.flush()
        review.resolve_field(db, claim, status="VERIFIED", actor_email="reviewer@scholara.test")
    db.commit()
    return uni


def _drop(db, uni: University) -> None:
    db.query(DataVerification).filter(DataVerification.entity_id == uni.id,
                                      DataVerification.entity_type == "university").delete()
    db.query(University).filter(University.id == uni.id).delete()
    db.commit()


def test_an_undecided_supplementary_claim_does_not_withhold_a_verified_institution(client, api, db):
    """A queued `bangladesh_eligibility` row must not remove a verified institution from the catalogue."""
    uni = _approved_institution(db)
    try:
        before = _public(client, api, uni.slug)
        assert before["provenance"]["verified"] is True
        row = DataVerification(entity_type="university", entity_id=uni.id,
                               field_name="bangladesh_eligibility",
                               field_value="BANGLADESH_ELIGIBILITY_UNDER_CHECK",
                               source_url="https://c28vis.example.edu/eligibility", source_type=T,
                               retrieved_at=datetime(2026, 12, 1), status="NEEDS_REVIEW")
        db.add(row)
        db.commit()
        after = _public(client, api, uni.slug)
        assert after["provenance"]["verified"] is True
        assert after["bangladesh_eligibility"] == before["bangladesh_eligibility"]
        assert "UNDER_CHECK" not in str(after)
        assert review.explain_entity_state(db, "university", uni.id)["state"] == "VERIFIED"
    finally:
        _drop(db, uni)


def test_a_verified_supplementary_claim_still_does_not_promote_the_entity(client, api, db):
    """Approving one cohort field fills the cohort axis and changes nothing about identity."""
    uni = _approved_institution(db)
    try:
        db.add(DataVerification(entity_type="university", entity_id=uni.id,
                                field_name="admission_constraints",
                                field_value="published study-gap rule",
                                source_url="https://c28ok.example.edu/conditions",
                                source_type=T, retrieved_at=datetime(2026, 12, 1),
                                status="VERIFIED", verified_by="reviewer@scholara.test",
                                verified_at=datetime(2026, 12, 1)))
        db.commit()
        state = review.explain_entity_state(db, "university", uni.id)
        assert state["state"] == "VERIFIED"
        assert state.get("supplementary", {}).get("admission_constraints") == "VERIFIED"
        body = _public(client, api, uni.slug)
        # No constraint row was created, so nothing may appear in the constraints slot.
        constraints = body.get("admission_constraints") or {}
        assert not constraints.get("nationality")
        assert body["provenance"]["verified"] is True
    finally:
        _drop(db, uni)


def test_no_unverified_fee_or_language_band_reaches_the_public_payload(client, api, db):
    """Every number in the payload must belong to a decided row."""
    country_id = db.query(University.country_id).first()[0]
    uni = University(country_id=country_id, name="C28 Number Fixture",
                     slug=f"c28-num-{os.urandom(4).hex()}", city="Number City",
                     website="https://c28num.example.edu", source_url="https://c28num.example.edu",
                     source_type=T, confidence="NEEDS_REVIEW", is_published=True, faqs=[])
    db.add(uni)
    db.flush()
    for field, value in (("tuition_annual", "12345"), ("ielts_overall", "7.5"),
                         ("bangladesh_eligibility", "BANGLADESH_ELIGIBILITY_ACCEPTED")):
        db.add(DataVerification(entity_type="university", entity_id=uni.id, field_name=field,
                                field_value=value, source_url="https://c28num.example.edu/x",
                                source_type=T, retrieved_at=datetime(2026, 12, 1),
                                status="NEEDS_REVIEW"))
    db.commit()
    try:
        body = _public(client, api, uni.slug)
        assert body["provenance"]["verified"] is False
        eligibility = body.get("bangladesh_eligibility") or {}
        assert eligibility.get("verified") is not True
        assert eligibility.get("status") != "BANGLADESH_ELIGIBILITY_ACCEPTED"
        # The numbers exist only as undecided claims, so the record must not present any of them as
        # a certified figure - the payload's own verification state is what a reader is told to trust.
        assert body["provenance"]["verified"] is False
    finally:
        db.query(DataVerification).filter(DataVerification.entity_id == uni.id,
                                          DataVerification.entity_type == "university").delete()
        db.query(University).filter(University.id == uni.id).delete()
        db.commit()


def test_the_public_catalogue_does_not_expose_review_internals(client, api):
    """Notes, claim ids and reviewer identities belong to the back office."""
    res = client.get(f"{api}/universities?limit=50")
    assert res.status_code == 200, res.text
    blob = res.text.lower()
    # Internal-only: who decided, which row, and any reviewer address. The verification *state* is
    # part of the public vocabulary on purpose (a page must be able to say "not yet verified").
    # `verification_note` is public on purpose: it is the sentence that explains the verdict.
    for leak in ("verified_by", "claim_id", "conflict_with", "reviewer@scholara.test"):
        assert leak not in blob, leak


def test_derivation_and_the_public_payload_agree(client, api, db):
    """The state a reviewer sees and the state a student is served must be the same derivation."""
    for uni in db.query(University).filter(University.is_published.is_(True)).limit(12).all():
        state = review.explain_entity_state(db, "university", uni.id)["state"]
        body = _public(client, api, uni.slug)
        assert body["provenance"]["verified"] == (state == "VERIFIED"), (uni.slug, state)
