"""Campaign 28 (WT2) — attacking the review boundary from angles Campaign 26 did not use.

Campaign 26 established that the gate exists and fixed five defects. This file asks a different
question: *given* a legitimate reviewer session, what can still go wrong with the decision itself, and
what can a non-reviewer still reach? Every check is a real HTTP request or a real service call against a
disposable fixture record.

The angles, and why each is worth a test rather than an argument:

* **The stamp.** A body field naming somebody else must not become `verified_by`. The stamp is the only
  thing an auditor reads a year later.
* **The replay.** Two identical approvals, and a stale `expected_status`, must not both "succeed".
* **The reversal.** A retraction must not quietly promote, and a retirement must not be undoable into an
  approval without a second, named, audited decision.
* **The supplementary axis.** A cohort field (`bangladesh_eligibility`) must not promote an entity or
  withhold one - Campaign 27's fix, attacked here from the outside.
* **The queue itself.** A student must not read the review queue, and the generic CRUD must not write a
  status.
* **The audit.** A refused attempt must leave a reason code and no secret.
"""
from __future__ import annotations

import os
from datetime import datetime

import pytest
from app.core.security import create_access_token, hash_password
from app.models.crm import AuditLog, DataVerification, User
from app.models.education import Country, University
from app.services import review
from sqlalchemy import select

from task2_helpers import cleanup, new_session

T = "TIER_1_OFFICIAL_UNIVERSITY"


@pytest.fixture()
def db():
    session = new_session()
    try:
        yield session
    finally:
        session.close()


@pytest.fixture()
def entity(db):
    """A throwaway institution with no evidence at all, and its name claim awaiting review."""
    country = db.execute(select(Country).where(Country.iso2 == "US")).scalars().first()
    uni = University(country_id=country.id, name="Campaign 28 Probe University",
                     slug=f"c28-probe-{os.urandom(4).hex()}", city="Probe City",
                     overview="Campaign 28 security probe fixture.",
                     source_url="https://c28probe.example.edu", source_type=T,
                     confidence="NEEDS_REVIEW", is_published=True, faqs=[])
    db.add(uni)
    db.flush()
    row = DataVerification(entity_type="university", entity_id=uni.id, field_name="official_name",
                           field_value=uni.name, source_url="https://c28probe.example.edu",
                           source_type=T, retrieved_at=datetime(2026, 12, 1),
                           status="NEEDS_REVIEW")
    db.add(row)
    db.commit()
    try:
        yield uni, row
    finally:
        db.query(DataVerification).filter(DataVerification.entity_id == uni.id,
                                          DataVerification.entity_type == "university").delete()
        cleanup(db, uni)


def _add_claim(db, uni_id: int, field: str, value: str, status: str = "NEEDS_REVIEW") -> DataVerification:
    row = DataVerification(entity_type="university", entity_id=uni_id, field_name=field,
                           field_value=value, source_url="https://c28probe.example.edu",
                           source_type=T, retrieved_at=datetime(2026, 12, 1), status=status)
    db.add(row)
    db.commit()
    return row


def _state(db, uni_id: int) -> str:
    return review.explain_entity_state(db, "university", uni_id)["state"]


# ---------------------------------------------------------------- the stamp
def test_a_body_field_cannot_name_somebody_else_as_the_reviewer(client, api, reviewer_auth, entity):
    """`verified_by` must come from the session, even when the request offers another name."""
    _, row = entity
    res = client.post(f"{api}/admin/verification/{row.id}/resolve", headers=reviewer_auth,
                      json={"status": "VERIFIED", "verified_by": "someone.else@example.org",
                            "reviewer": "someone.else@example.org",
                            "actor_email": "someone.else@example.org"})
    assert res.status_code == 200, res.text
    db = new_session()
    try:
        stored = db.get(DataVerification, row.id)
        assert stored.verified_by, "a verified row must carry a reviewer"
        assert stored.verified_by != "someone.else@example.org"
        assert "reviewer@scholara.test" in stored.verified_by
    finally:
        db.close()


def test_an_approval_without_a_session_identity_is_refused_at_the_service_layer(db, entity):
    """The HTTP boundary supplies the identity; a caller inside the app must not be able to omit it."""
    _, row = entity
    with pytest.raises(review.ReviewError) as excinfo:
        review.resolve_field(db, row, status="VERIFIED", actor_email="")
    assert "name the reviewer" in str(excinfo.value)
    db.rollback()


# ---------------------------------------------------------------- replay and staleness
def test_two_identical_approvals_in_one_day_do_not_both_succeed(client, api, reviewer_auth, entity):
    _, row = entity
    first = client.post(f"{api}/admin/verification/{row.id}/resolve", headers=reviewer_auth,
                        json={"status": "VERIFIED"})
    assert first.status_code == 200, first.text
    second = client.post(f"{api}/admin/verification/{row.id}/resolve", headers=reviewer_auth,
                         json={"status": "VERIFIED"})
    assert second.status_code in (400, 409), second.text


def test_a_stale_expected_status_is_refused_and_changes_nothing(client, api, reviewer_auth, entity):
    """The screen the reviewer saw is gone: refuse before doing any work."""
    _, row = entity
    ok = client.post(f"{api}/admin/verification/{row.id}/resolve", headers=reviewer_auth,
                     json={"status": "VERIFIED"})
    assert ok.status_code == 200, ok.text
    stale = client.post(f"{api}/admin/verification/{row.id}/resolve", headers=reviewer_auth,
                        json={"status": "OUTDATED", "note": "stale screen",
                              "expected_status": "NEEDS_REVIEW"})
    assert stale.status_code == 409, stale.text
    db = new_session()
    try:
        assert db.get(DataVerification, row.id).status == "VERIFIED"
    finally:
        db.close()


# ---------------------------------------------------------------- reversal and retirement
def test_a_verified_row_cannot_be_retired_but_can_be_withdrawn(client, api, reviewer_auth, entity):
    uni, row = entity
    client.post(f"{api}/admin/verification/{row.id}/resolve", headers=reviewer_auth,
                json={"status": "VERIFIED"})
    retired = client.post(f"{api}/admin/verification/{row.id}/retire", headers=reviewer_auth,
                          json={"reason": "housekeeping"})
    assert retired.status_code in (400, 409), retired.text
    assert "withdraw" in retired.json()["detail"]
    withdrawn = client.post(f"{api}/admin/verification/{row.id}/withdraw", headers=reviewer_auth,
                            json={"reason": "the source moved"})
    assert withdrawn.status_code == 200, withdrawn.text
    assert _state(new_session(), uni.id) != "VERIFIED"


def test_retiring_a_row_cannot_promote_the_entity(client, api, reviewer_auth, entity):
    """The rule 'a missing row is not an approval', attacked through the API."""
    uni, row = entity
    before = _state(new_session(), uni.id)
    res = client.post(f"{api}/admin/verification/{row.id}/retire", headers=reviewer_auth,
                      json={"reason": "this row never was evidence"})
    assert res.status_code == 200, res.text
    assert _state(new_session(), uni.id) == before


def test_a_withdrawal_keeps_withholding_until_a_new_decision(client, api, reviewer_auth, entity):
    uni, row = entity
    client.post(f"{api}/admin/verification/{row.id}/withdraw", headers=reviewer_auth,
                json={"reason": "source retracted"})
    after_withdraw = _state(new_session(), uni.id)
    assert after_withdraw != "VERIFIED"
    # …and a later, named decision can re-open it: nothing is irreversible, but nothing is silent.
    opened = client.post(f"{api}/admin/verification/{row.id}/resolve", headers=reviewer_auth,
                         json={"status": "NEEDS_REVIEW", "note": "re-read the source"})
    assert opened.status_code == 200, opened.text


# ---------------------------------------------------------------- the supplementary axis
def test_a_cohort_field_cannot_promote_an_entity(db, entity):
    """A verified `bangladesh_eligibility` must not make an unevidenced institution presentable."""
    uni, row = entity
    _add_claim(db, uni.id, "bangladesh_eligibility",
               "BANGLADESH_ELIGIBILITY_ACCEPTED", status="VERIFIED")
    state = review.explain_entity_state(db, "university", uni.id)
    assert state["state"] != "VERIFIED"
    assert state.get("supplementary", {}).get("bangladesh_eligibility") == "VERIFIED"


def test_a_cohort_field_cannot_withhold_a_verified_entity(db, entity):
    uni, row = entity
    review.resolve_field(db, row, status="VERIFIED", actor_email="reviewer@scholara.test")
    db.commit()
    core = _state(db, uni.id)
    _add_claim(db, uni.id, "admission_constraints", "STUDY_GAP_MAX_YEARS=2")
    assert _state(db, uni.id) == core, "an undecided cohort claim suppressed the entity"


# ---------------------------------------------------------------- who can reach the queue
def test_a_student_cannot_read_the_review_queue(client, api, student_token):
    for path in ("/verification/queue", "/verification/entity/university/1", "/audit"):
        res = client.get(f"{api}/admin{path}", headers={"Authorization": f"Bearer {student_token}"})
        assert res.status_code in (401, 403), (path, res.status_code)


def test_an_anonymous_caller_cannot_read_or_write_the_register(client, api, entity):
    _, row = entity
    assert client.get(f"{api}/admin/verification/queue").status_code == 401
    assert client.post(f"{api}/admin/verification/{row.id}/resolve",
                       json={"status": "VERIFIED"}).status_code == 401


def test_the_generic_crud_cannot_write_a_review_status(client, api, auth, entity):
    """The whole workflow in one request: PATCH the row's status through the CMS form."""
    _, row = entity
    for method in ("put", "patch"):
        res = getattr(client, method)(f"{api}/admin/verifications/{row.id}", headers=auth,
                                      json={"status": "VERIFIED"})
        assert res.status_code in (403, 404, 405, 422), (method, res.status_code, res.text)
    db = new_session()
    try:
        assert db.get(DataVerification, row.id).status == "NEEDS_REVIEW"
    finally:
        db.close()


# ---------------------------------------------------------------- the audit trail
def test_a_refused_decision_leaves_a_reason_code_and_no_secret(client, api, entity):
    """A DATA_MANAGER who has no second factor is refused, and the refusal is recorded."""
    db = new_session()
    email = f"c28-nomfa-{os.urandom(3).hex()}@example.org"
    user = User(email=email, full_name="No Second Factor", role="DATA_MANAGER",
                password_hash=hash_password("Not-Published-Passphrase-28!"),
                is_active=True, mfa_secret=None, mfa_confirmed_at=None)
    db.add(user)
    db.commit()
    token = create_access_token(str(user.id), "DATA_MANAGER")
    _, row = entity
    res = client.post(f"{api}/admin/verification/{row.id}/resolve",
                      headers={"Authorization": f"Bearer {token}"},
                      json={"status": "VERIFIED"})
    assert res.status_code in (401, 403), res.text
    entries = db.execute(select(AuditLog).where(AuditLog.actor_email == email)).scalars().all()
    assert entries, "the refusal must be audited"
    blob = " ".join(f"{e.action} {e.detail or ''}" for e in entries).lower()
    assert "mfa" in blob
    assert "not-published-passphrase" not in blob
    db.query(AuditLog).filter(AuditLog.actor_email == email).delete()
    db.delete(user)
    db.commit()
    db.close()


def test_a_record_with_no_import_batch_is_not_treated_as_self_uploaded(db, entity):
    """The independence guard is about *who imported it*, not about an unexplained record.

    A guard that refused every record without a batch would be security theatre with a cost: it would
    make research-collected evidence unapprovable. Campaign 26 covers the positive case (a real batch
    blocks its uploader); this asserts the negative case so the guard cannot be widened by accident.
    """
    _, row = entity
    review.assert_review_authority(db, row, "reviewer@scholara.test")

def test_a_token_whose_subject_is_not_a_user_id_is_refused_not_crashed(client, api, entity):
    """A signed token can carry any subject. It must read as a refused credential, not a 500.

    Found by this campaign: `int(payload["sub"])` raised ValueError inside the request, so a token
    built with an email as its subject produced a 500 with a stack trace instead of a 401.
    """
    from app.core.security import create_access_token

    _, row = entity
    for subject in ("someone@example.org", "", "1; DROP TABLE users"):
        token = create_access_token(subject, "DATA_MANAGER")
        res = client.post(f"{api}/admin/verification/{row.id}/resolve",
                          headers={"Authorization": f"Bearer {token}"},
                          json={"status": "VERIFIED"})
        assert res.status_code == 401, (subject, res.status_code, res.text)
