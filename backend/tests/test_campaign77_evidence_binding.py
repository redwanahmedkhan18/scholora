"""Campaign 77 — an approval is bound to the sentence a reviewer actually read.

Campaign 76 could capture a passage, but the approval it produced had no memory of *which* passage.
A reviewer read one paragraph, recorded VERIFIED, and from then on any capture of the same page —
including one whose wording had changed enough to mean something else — inherited that approval and
was presented to students with a named reviewer's stamp on prose they never saw.

``reviewed_evidence_hash`` closes that: at approval time the reviewer's decision is bound to the
``evidence_text_hash`` in force, and ``verification_policy`` refuses to present the value as current
once the claim's own capture records different wording. The tests here pin the whole chain:

    the binding is written on approval and cleared on any non-verified decision
    a changed passage fails the policy with PASSAGE_CHANGED (not STALE, not NOT_VERIFIED)
    re-approving the new wording restores it
    a claim with no captured passage is never blocked by a binding it could not have
"""
from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone

import pytest
from app.core import verification_policy as policy
from app.models.crm import DataVerification
from app.models.education import Country, University
from sqlalchemy import select

T = "TIER_1_OFFICIAL_UNIVERSITY"
NOW = datetime(2026, 12, 8, 9, 0, 0, tzinfo=timezone.utc)


def _utc(days: float = 0) -> datetime:
    return datetime.now(timezone.utc) + timedelta(days=days)


def _fixture_claim(db, *, text_hash: str | None = "hash-v1",
                   supported: bool = True) -> tuple[University, DataVerification]:
    """A live claim with an official source, a review date in the future and a captured passage."""
    country = db.execute(select(Country).where(Country.iso2 == "US")).scalars().first()
    assert country is not None, "the seeded catalogue must contain the United States"
    uni = University(country_id=country.id, name="Campaign 77 Binding University",
                     slug=f"c77-bind-{os.urandom(4).hex()}", city="Probe City",
                     overview="Campaign 77 binding fixture.", source_url="https://c77.example.edu",
                     source_type=T, confidence="NEEDS_REVIEW", is_published=True, faqs=[])
    db.add(uni)
    db.flush()
    claim = DataVerification(
        entity_type="university", entity_id=uni.id, field_name="official_name",
        field_value="Campaign 77 Binding University", source_url="https://c77.example.edu/admissions",
        source_type=T, retrieved_at=_utc(-1), status="NEEDS_REVIEW",
        evidence_excerpt="Applications are open for the September 2027 intake.",
        evidence_text_hash=text_hash,
        evidence_location="Admissions > Undergraduate",
    )
    db.add(claim)
    db.commit()
    return uni, claim


@pytest.fixture()
def db():
    from tests.task2_helpers import new_session

    session = new_session()
    try:
        yield session
    finally:
        session.close()


def _as_record(claim: DataVerification) -> dict:
    """The shape the policy reads: the row's own attributes, which include the two hashes."""
    return {
        "confidence": claim.status,
        "verified_at": claim.verified_at,
        "verified_by": claim.verified_by,
        "source_url": claim.source_url,
        "source_type": claim.source_type,
        "review_due_at": claim.review_due_at,
        "reviewed_evidence_hash": claim.reviewed_evidence_hash,
        "evidence_text_hash": claim.evidence_text_hash,
    }


# ------------------------------------------------------------------- core binding
def test_a_changed_passage_invalidates_the_approval():
    """The exact scenario the column exists for: same page, different words, nobody re-read it."""
    decision = policy.evaluate({
        "confidence": "VERIFIED", "verified_at": _utc(-1), "review_due_at": _utc(30),
        "source_url": "https://c77.example.edu/admissions", "source_type": T,
        "reviewed_evidence_hash": "hash-v1", "evidence_text_hash": "hash-v2",
    }, now=NOW)
    assert decision.usable is False
    assert decision.reason == policy.REASON_PASSAGE_CHANGED


def test_an_unchanged_passage_still_passes():
    decision = policy.evaluate({
        "confidence": "VERIFIED", "verified_at": _utc(-1), "review_due_at": _utc(30),
        "source_url": "https://c77.example.edu/admissions", "source_type": T,
        "reviewed_evidence_hash": "hash-v1", "evidence_text_hash": "hash-v1",
    }, now=NOW)
    assert decision.usable is True, decision.reason


def test_a_claim_with_no_captured_passage_is_not_blocked_by_a_binding_it_could_not_have():
    """NULL reviewed hash (pre-Campaign-77 approval) must not equal "any wording will do" *and* must
    not refuse a value that carries no fingerprint to compare against."""
    decision = policy.evaluate({
        "confidence": "VERIFIED", "verified_at": _utc(-1), "review_due_at": _utc(30),
        "source_url": "https://c77.example.edu/admissions", "source_type": T,
        "reviewed_evidence_hash": None, "evidence_text_hash": "hash-v2",
    }, now=NOW)
    assert decision.usable is True, decision.reason


def test_the_reason_is_distinguishable_from_staleness():
    """A reviewer must be told the page changed, not merely that something aged out."""
    assert policy.REASON_PASSAGE_CHANGED != policy.REASON_STALE
    assert "PASSAGE_CHANGED" in policy.REASON_NOTES
    assert policy.REASON_NOTES[policy.REASON_PASSAGE_CHANGED]


# --------------------------------------------------- the binding is written/cleared
def test_approval_records_the_hash_and_a_later_rejection_clears_it(db):
    from app.services import review

    _uni, claim = _fixture_claim(db, text_hash="hash-v1")

    review.resolve_field(db, claim, status="VERIFIED", actor_email="owner@scholara.com.bd",
                         note="read the sentence, it supports the claim")
    db.refresh(claim)
    assert claim.status == "VERIFIED"
    assert claim.reviewed_evidence_hash == "hash-v1", (
        "approval must bind to the passage that was reviewed")

    review.resolve_field(db, claim, status="CONFLICTING", actor_email="owner@scholara.com.bd",
                         note="the wording no longer supports this")
    db.refresh(claim)
    assert claim.reviewed_evidence_hash is None, (
        "a non-verified decision must not leave the old binding behind")
    assert claim.verified_at is None


def test_a_changed_passage_then_blocks_availability_until_reapproved(db):
    """The end-to-end consequence: a verified availability claim whose page wording changed is not
    presented, and re-approving the new wording restores it."""
    from app.services import availability, review

    uni, claim = _fixture_claim(db, text_hash="hash-v1")
    claim.field_name = "admissions_availability"
    claim.evidence_scope = "Global"
    db.commit()

    review.resolve_field(db, claim, status="VERIFIED", actor_email="owner@scholara.com.bd",
                         note="the page says applications are open")
    db.refresh(claim)
    reading = availability.availability(db, university_id=uni.id, applicant_country_iso2="BD")
    assert reading["state"] == availability.STATE_OPEN, reading

    # The page is re-captured with different words; the approval did not move with it.
    claim.evidence_text_hash = "hash-v2"
    claim.evidence_excerpt = "Applications are now closed for the September 2027 intake."
    db.commit()
    blocked = availability.availability(db, university_id=uni.id, applicant_country_iso2="BD")
    assert blocked["state"] == availability.STATE_UNKNOWN, blocked
    assert blocked["reason"] == availability.REASON_PASSAGE_CHANGED, blocked

    # Re-reading the new wording restores a (different) verified state, bound to the new hash. A
    # reviewer first records that the old approval no longer stands (which clears its stamp), then
    # approves the wording they now see.
    review.resolve_field(db, claim, status="NEEDS_REVIEW", actor_email="owner@scholara.com.bd",
                         note="the passage changed; re-reading before deciding")
    review.resolve_field(db, claim, status="VERIFIED", actor_email="owner@scholara.com.bd",
                         note="read the new sentence: applications are closed")
    db.refresh(claim)
    assert claim.reviewed_evidence_hash == "hash-v2"
    refreshed = availability.availability(db, university_id=uni.id, applicant_country_iso2="BD")
    assert refreshed["state"] == availability.STATE_CLOSED, refreshed
