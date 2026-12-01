"""Campaign 29 — decision integrity, session expiry and account-security boundaries.

Campaign 28 attacked the decision behind the gate. Campaign 29 asks the remaining questions a real
review session raises: an expired session, a decision that must not cross institutions, a correction that
must keep the original approval in the audit trail, and a reviewer who must not be able to create accounts
or strip another account's second factor.

Every test runs against the disposable test database and fixture accounts; none touches a real reviewer.
"""
from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import jwt
import pytest
from app.core.config import settings
from app.core.reviewer import PUBLISHED_CREDENTIAL, refusal_reason
from app.core.security import hash_password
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


def _make_institution(db, tag: str):
    country = db.execute(select(Country).where(Country.iso2 == "US")).scalars().first()
    uni = University(country_id=country.id, name=f"Campaign 29 Probe {tag}",
                     slug=f"c29-probe-{tag}-{os.urandom(3).hex()}", city="Probe City",
                     overview="Campaign 29 integrity probe.", source_url="https://c29probe.example.edu",
                     source_type=T, confidence="NEEDS_REVIEW", is_published=True, faqs=[])
    db.add(uni)
    db.flush()
    row = DataVerification(entity_type="university", entity_id=uni.id, field_name="official_name",
                           field_value=uni.name, source_url="https://c29probe.example.edu",
                           source_type=T, retrieved_at=datetime(2026, 12, 1), status="NEEDS_REVIEW")
    db.add(row)
    db.commit()
    return uni, row


@pytest.fixture()
def two_entities(db):
    a = _make_institution(db, "a")
    b = _make_institution(db, "b")
    try:
        yield a, b
    finally:
        for uni, _ in (a, b):
            db.query(DataVerification).filter(DataVerification.entity_id == uni.id,
                                              DataVerification.entity_type == "university").delete()
            cleanup(db, uni)


def test_an_expired_session_token_cannot_decide(client, api, two_entities):
    """An expired JWT is a refused credential, not a valid reviewer."""
    uni, row = two_entities[0]
    expired = jwt.encode(
        {"sub": "1", "role": "DATA_MANAGER",
         "exp": datetime.now(timezone.utc) - timedelta(minutes=5),
         "iat": datetime.now(timezone.utc) - timedelta(minutes=10)},
        settings.secret_key, algorithm=settings.algorithm)
    res = client.post(f"{api}/admin/verification/{row.id}/resolve",
                      headers={"Authorization": f"Bearer {expired}"},
                      json={"status": "VERIFIED"})
    assert res.status_code == 401, res.text
    db = new_session()
    try:
        assert db.get(DataVerification, row.id).status == "NEEDS_REVIEW"
    finally:
        db.close()


def test_a_decision_on_one_institution_cannot_change_another(client, api, reviewer_auth, two_entities):
    """Approving A's claim must leave B's claim and state untouched (no cross-institution write)."""
    uni_a, row_a = two_entities[0]
    uni_b, row_b = two_entities[1]
    res = client.post(f"{api}/admin/verification/{row_a.id}/resolve", headers=reviewer_auth,
                      json={"status": "VERIFIED"})
    assert res.status_code == 200, res.text
    db = new_session()
    try:
        assert db.get(DataVerification, row_a.id).status == "VERIFIED"
        assert db.get(DataVerification, row_b.id).status == "NEEDS_REVIEW"
        assert review.explain_entity_state(db, "university", uni_b.id)["state"] != "VERIFIED"
    finally:
        db.close()


def test_a_non_approval_without_a_reason_is_refused(client, api, reviewer_auth, two_entities):
    """A send-back with no reason is refused: the next reader must know why."""
    _, row = two_entities[0]
    res = client.post(f"{api}/admin/verification/{row.id}/resolve", headers=reviewer_auth,
                      json={"status": "NEEDS_REVIEW"})
    assert res.status_code == 400, res.text
    db = new_session()
    try:
        assert db.get(DataVerification, row.id).status == "NEEDS_REVIEW"
    finally:
        db.close()


def test_correcting_an_approved_claim_keeps_the_original_approval_in_the_audit(client, api,
                                                                              reviewer_auth, two_entities):
    """Withdrawing an approved claim appends a second event; the approval is never erased."""
    _, row = two_entities[0]
    ok = client.post(f"{api}/admin/verification/{row.id}/resolve", headers=reviewer_auth,
                     json={"status": "VERIFIED"})
    assert ok.status_code == 200, ok.text
    wd = client.post(f"{api}/admin/verification/{row.id}/withdraw", headers=reviewer_auth,
                     json={"reason": "re-read the page and it no longer supports the claim"})
    assert wd.status_code == 200, wd.text
    db = new_session()
    try:
        assert db.get(DataVerification, row.id).status == "WITHDRAWN"
        actions = [a.action for a in db.query(AuditLog)
                   .filter(AuditLog.entity_id == row.entity_id,
                           AuditLog.entity_type == "university").all()]
        assert "RESOLVE_VERIFICATION" in actions, actions
        assert "WITHDRAW_VERIFICATION" in actions, actions
    finally:
        db.close()


def test_the_audit_log_cannot_be_edited_through_the_generic_crud(client, api, auth, db):
    """Audit rows are immutable records; the generic CRUD must refuse to change or delete one."""
    entry = db.query(AuditLog).first()
    assert entry is not None
    put = client.put(f"{api}/admin/audit-logs/{entry.id}", headers=auth,
                     json={"action": "TAMPERED"})
    assert put.status_code in (403, 405), put.text
    delete = client.delete(f"{api}/admin/audit-logs/{entry.id}", headers=auth)
    assert delete.status_code in (403, 405), delete.text
    db2 = new_session()
    try:
        assert db2.get(AuditLog, entry.id).action == entry.action
    finally:
        db2.close()


def test_a_reviewer_cannot_create_an_account_with_a_role(client, api, reviewer_auth):
    """Creating an account that grants a role is an administrator action."""
    res = client.post(f"{api}/admin/users", headers=reviewer_auth,
                      json={"email": f"escalate-{os.urandom(3).hex()}@example.org",
                            "full_name": "Escalate", "role": "ADMIN"})
    assert res.status_code in (400, 403, 405, 422), res.text
    db = new_session()
    try:
        assert db.execute(select(User).where(User.email.like("escalate-%"))).scalars().first() is None
    finally:
        db.close()


def test_a_reviewer_cannot_reset_another_accounts_mfa(client, api, reviewer_auth, db):
    """Stripping the second factor off another account is an ADMIN action with the actor's own code."""
    target = db.execute(select(User).where(User.email == "senior@scholara.com.bd")).scalars().first()
    assert target is not None
    res = client.post(f"{api}/admin/auth/mfa/reset", headers=reviewer_auth,
                      json={"user_id": target.id, "code": "000000"})
    assert res.status_code == 403, res.text


def test_a_published_credential_with_role_and_mfa_is_still_refused():
    """Role and MFA are not enough if the password is public."""
    fake = SimpleNamespace(id=999001, role="DATA_MANAGER", is_active=True,
                           mfa_confirmed_at=datetime(2026, 12, 1),
                           password_hash=hash_password("Data@12345"))
    assert refusal_reason(fake) == PUBLISHED_CREDENTIAL


def test_a_properly_provisioned_account_is_accepted():
    """The positive control: role + enrolled MFA + unpublished password passes the gate."""
    fake = SimpleNamespace(id=999002, role="DATA_MANAGER", is_active=True,
                           mfa_confirmed_at=datetime(2026, 12, 1),
                           password_hash=hash_password("Not-A-Published-Passphrase-9!"))
    assert refusal_reason(fake) is None
