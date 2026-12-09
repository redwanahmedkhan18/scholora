"""Campaign 77 — admissions availability is its own dimension, with its own evidence.

The failure these tests exist to prevent is the one Campaign 76 uncovered: Coventry University's
Bangladesh page says "Recruitment is currently paused", and before this campaign the vocabulary had
no way to hold that sentence. The two wrong answers were to call the route CLOSED (it is not a
deadline) or to let a paused route surface as an eligibility failure (it says nothing about anybody's
qualifications).

Everything here drives the real service against real rows: a `DataVerification` claim approved
through `services.review`, or a reviewer-approved `AdmissionCycle`.
"""
from __future__ import annotations

from datetime import date, timedelta

import pytest
from app.models.crm import DataVerification
from app.models.cycle import CYCLE_PAUSED, AdmissionCycle, SourceSnapshot
from app.services import availability as A
from app.services import cycle_review

from c75_helpers import approve, cleanup, make_university, utc

BASE = "https://c77-availability.example.edu"
REVIEWER = "c77-reviewer@example.test"


def _claim(db, university, *, excerpt: str, scope: str | None = "Bangladesh",
           field: str = "bangladesh_admissions_status", value: str | None = None,
           status: str = "NEEDS_REVIEW") -> DataVerification:
    row = DataVerification(entity_type="university", entity_id=university.id, field_name=field,
                           field_value=value or excerpt, source_url=f"{BASE}/international",
                           source_type="TIER_1_OFFICIAL_UNIVERSITY", retrieved_at=utc(-1),
                           status=status, evidence_excerpt=excerpt, evidence_scope=scope,
                           evidence_location="Entry requirements > Bangladesh",
                           evidence_text_hash="c77fixturetext")
    db.add(row)
    db.flush()
    return row


@pytest.fixture()
def uni(db):
    """One throwaway institution per test, with its cycles removed afterwards.

    The cycles matter: SQLite reuses a deleted row's primary key, so a leftover ``AdmissionCycle``
    from a previous test would be read as *this* test's institution and every later assertion would
    silently be about the wrong fixture.
    """
    row = make_university(db, slug="c77-availability-university", name="C77 Availability University")
    db.commit()
    yield row
    db.query(AdmissionCycle).filter(AdmissionCycle.entity_id == row.id,
                                    AdmissionCycle.entity_type == "university").delete(
        synchronize_session=False)
    db.query(SourceSnapshot).filter(SourceSnapshot.source_url.like(f"{BASE}/%")).delete(
        synchronize_session=False)
    db.commit()
    cleanup(db, university=row)


# ------------------------------------------------------------------ statement reading
@pytest.mark.parametrize("sentence,expected", [
    ("Recruitment is currently paused.", A.STATE_PAUSED),
    ("We have temporarily suspended applications for this intake.", A.STATE_PAUSED),
    ("Admissions are on hold until further notice.", A.STATE_PAUSED),
    ("Applications are now open for September 2027.", A.STATE_OPEN),
    ("Applications closed on 30 June.", A.STATE_CLOSED),
    ("We are no longer accepting applications for this route.", A.STATE_CLOSED),
    ("The next intake has not yet been announced.", A.STATE_NOT_YET_ANNOUNCED),
    ("Our campus is in the city centre.", None),
])
def test_a_statement_is_read_as_a_state_only_when_it_states_one(sentence, expected):
    assert A.classify_statement(sentence) == expected


def test_a_pause_outranks_a_closing_date_in_the_same_sentence():
    """A paused route that also mentions dates is still paused; the narrower reading under-reports."""
    text = "Recruitment is currently paused. Applications for September closed on 30 June."
    assert A.classify_statement(text) == A.STATE_PAUSED


# ------------------------------------------------------------------ evidence gating
def test_no_evidence_means_unknown_and_never_closed(db, uni):
    reading = A.availability(db, university_id=uni.id, applicant_country_iso2="BD")
    assert reading["state"] == A.STATE_UNKNOWN
    assert reading["reason"] == A.REASON_NO_EVIDENCE
    assert reading["state"] != A.STATE_CLOSED


def test_a_captured_but_unreviewed_pause_is_not_presented(db, uni):
    _claim(db, uni, excerpt="Recruitment is currently paused.")
    db.commit()
    reading = A.availability(db, university_id=uni.id, applicant_country_iso2="BD")
    assert reading["state"] == A.STATE_UNKNOWN
    assert reading["reason"] == A.REASON_UNREVIEWED
    assert reading["withheld"][0]["evidence_excerpt"] == "Recruitment is currently paused."


def test_a_reviewed_bangladesh_scope_pause_applies_to_a_bangladeshi_applicant(db, uni):
    row = _claim(db, uni, excerpt="Recruitment is currently paused.")
    db.commit()
    approve(db, row)
    reading = A.availability(db, university_id=uni.id, applicant_country_iso2="BD")
    assert reading["state"] == A.STATE_PAUSED
    assert reading["scope"]["evidence_scope"] == "Bangladesh"
    assert reading["is_academic_verdict"] is False


def test_a_bangladesh_scope_pause_is_not_generalised_to_every_applicant(db, uni):
    row = _claim(db, uni, excerpt="Recruitment is currently paused.")
    db.commit()
    approve(db, row)
    reading = A.availability(db, university_id=uni.id, applicant_country_iso2="NG")
    assert reading["state"] == A.STATE_UNKNOWN, "a Nigeria question must not inherit Bangladesh's pause"
    assert reading["scoped_states"][0]["scope"] == "Bangladesh"
    assert "only" in A.answer_text(uni.name, reading).lower()


def test_an_unscoped_statement_covers_all_applicants(db, uni):
    row = _claim(db, uni, excerpt="Applications are now open for September 2027.", scope=None)
    db.commit()
    approve(db, row)
    for iso2 in ("BD", "NG", None):
        assert A.availability(db, university_id=uni.id,
                              applicant_country_iso2=iso2)["state"] == A.STATE_OPEN


def test_an_out_of_date_approval_stops_holding(db, uni):
    row = _claim(db, uni, excerpt="Recruitment is currently paused.")
    db.commit()
    approve(db, row)
    row.verified_at = utc(-400)
    row.review_due_at = utc(-370)
    db.commit()
    reading = A.availability(db, university_id=uni.id, applicant_country_iso2="BD")
    assert reading["state"] == A.STATE_UNKNOWN
    assert reading["reason"] == A.REASON_OUTDATED


# ------------------------------------------------------------------ cycle-backed availability
def _cycle(db, university, *, label: str = "", **kwargs) -> AdmissionCycle:
    slug = label or f"admissions-{len(kwargs)}-{id(kwargs) % 9973}"
    snapshot = SourceSnapshot(source_url=f"{BASE}/{slug}", entity_type="university",
                              entity_id=None, first_seen_at=utc(-3), text_hash="c77cyclesnap")
    db.add(snapshot)
    db.flush()
    claim_row = DataVerification(entity_type="university", entity_id=university.id,
                                 field_name="admissions_page", field_value="2027-2028",
                                 source_url=f"{BASE}/{slug}",
                                 source_type="TIER_1_OFFICIAL_UNIVERSITY", retrieved_at=utc(-3))
    db.add(claim_row)
    db.flush()
    approve(db, claim_row)
    row = AdmissionCycle(verification_id=claim_row.id, entity_type="university",
                         entity_id=university.id, field_name="admissions_page",
                         official_label="2027-2028", status="CANDIDATE", **kwargs)
    db.add(row)
    db.flush()
    return row


def test_an_approved_cycle_with_open_dates_reports_open(db, uni):
    row = _cycle(db, uni, label="open-dates", application_opens=date.today() - timedelta(days=5),
                 application_closes=date.today() + timedelta(days=30))
    db.commit()
    cycle_review.approve(db, row.id, actor_email=REVIEWER, note="read the page")
    db.commit()
    assert A.availability(db, university_id=uni.id, applicant_country_iso2="BD")["state"] == A.STATE_OPEN


def test_an_expired_cycle_reports_closed_not_paused(db, uni):
    row = _cycle(db, uni, label="expired-dates", application_opens=date.today() - timedelta(days=60),
                 application_closes=date.today() - timedelta(days=5))
    db.commit()
    cycle_review.approve(db, row.id, actor_email=REVIEWER, note="read the page")
    db.commit()
    assert A.availability(db, university_id=uni.id, applicant_country_iso2="BD")["state"] == A.STATE_CLOSED


def test_a_reviewer_can_record_a_pause_and_a_machine_never_can(db, uni):
    """PAUSED is a statement a person read, not a date calculation."""
    row = _cycle(db, uni, label="pause-me")
    db.commit()
    with pytest.raises(cycle_review.CycleReviewError):
        cycle_review.approve(db, row.id, actor_email="", note="no reviewer")
    cycle_review.approve(db, row.id, actor_email=REVIEWER, note="Recruitment is currently paused.",
                         paused=True)
    db.commit()
    db.refresh(row)
    assert row.lifecycle == CYCLE_PAUSED
    assert A.availability(db, university_id=uni.id, applicant_country_iso2="BD")["state"] == A.STATE_PAUSED


def test_a_paused_cycle_outranks_an_open_one(db, uni):
    paused = _cycle(db, uni, label="paused-guide")
    db.commit()
    cycle_review.approve(db, paused.id, actor_email=REVIEWER, note="paused", paused=True)
    open_row = _cycle(db, uni, label="open-guide", application_opens=date.today() - timedelta(days=1),
                      application_closes=date.today() + timedelta(days=10))
    db.commit()
    cycle_review.approve(db, open_row.id, actor_email=REVIEWER, note="open elsewhere on the site")
    db.commit()
    assert A.availability(db, university_id=uni.id, applicant_country_iso2="BD")["state"] == A.STATE_PAUSED


def test_an_unapproved_cycle_is_ignored(db, uni):
    _cycle(db, uni, label="unapproved-guide", application_opens=date.today() - timedelta(days=1),
           application_closes=date.today() + timedelta(days=10))
    db.commit()
    assert A.availability(db, university_id=uni.id, applicant_country_iso2="BD")["state"] == A.STATE_UNKNOWN


# ------------------------------------------------------------------ wording
def test_the_answer_never_turns_a_pause_into_a_rejection(db, uni):
    row = _claim(db, uni, excerpt="Recruitment is currently paused.")
    db.commit()
    approve(db, row)
    reading = A.availability(db, university_id=uni.id, applicant_country_iso2="BD")
    text = A.answer_text(uni.name, reading).lower()
    assert "paused" in text
    assert "not eligible" not in text and "reject" not in text
    assert "qualifications" in text, "the answer must say a pause is not a judgement about the applicant"
