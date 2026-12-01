"""Campaign 30 (WT2) — adversarial checks on the reviewer readiness/enrichment work.

Challenges the new surface independently: the readiness report must not be reachable by a non-reviewer,
must not leak a secret, and must not itself be a decision route; the queue must survive a malformed
conflict note; and reviewer provisioning must exist only in the CLI, never over HTTP.
"""
from __future__ import annotations

import os
from datetime import datetime

import pytest
from app.core.security import hash_password
from app.models.crm import DataVerification, User
from app.models.education import Country, University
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
def probe(db):
    country = db.execute(select(Country).where(Country.iso2 == "US")).scalars().first()
    uni = University(country_id=country.id, name="Campaign 30 Audit University",
                     slug=f"c30-audit-{os.urandom(3).hex()}", city="Probe City",
                     overview="Campaign 30 audit fixture.", source_url="https://c30audit.example.edu",
                     source_type=T, confidence="NEEDS_REVIEW", is_published=True, faqs=[])
    db.add(uni)
    db.flush()
    row = DataVerification(entity_type="university", entity_id=uni.id,
                           field_name="official_name", field_value=uni.name,
                           source_url="https://c30audit.example.edu", source_type=T,
                           retrieved_at=datetime(2026, 12, 1), status="NEEDS_REVIEW",
                           conflict_with="plain text conflict note, not JSON")
    db.add(row)
    db.commit()
    try:
        yield uni, row
    finally:
        db.query(DataVerification).filter(DataVerification.entity_id == uni.id,
                                          DataVerification.entity_type == "university").delete()
        cleanup(db, uni)


# ---------------------------------------------------------------- access control
def test_readiness_is_not_reachable_anonymously(client, api):
    assert client.get(f"{api}/admin/verification/readiness").status_code == 401


def test_readiness_is_not_reachable_by_a_student(client, api, student_token):
    res = client.get(f"{api}/admin/verification/readiness",
                     headers={"Authorization": f"Bearer {student_token}"})
    assert res.status_code in (401, 403), res.text


def test_the_queue_is_not_reachable_by_a_student(client, api, student_token):
    res = client.get(f"{api}/admin/verification/queue",
                     headers={"Authorization": f"Bearer {student_token}"})
    assert res.status_code in (401, 403), res.text


# ---------------------------------------------------------------- no secret, no decision
def test_readiness_and_queue_never_return_a_secret(client, api, reviewer_auth):
    body = client.get(f"{api}/admin/verification/readiness", headers=reviewer_auth).json()
    for forbidden in ("password", "password_hash", "mfa_secret", "mfa_recovery_codes",
                      "totp", "secret"):
        assert forbidden not in body, (forbidden, body)
    queue = client.get(f"{api}/admin/verification/queue", headers=reviewer_auth)
    assert queue.status_code == 200
    text = queue.text.lower()
    for forbidden in ("password_hash", "mfa_secret", "recovery_code", "otpauth"):
        assert forbidden not in text, forbidden


def test_readiness_is_a_read_not_a_decision_route(client, api, reviewer_auth):
    """It is a GET-only readiness report; it cannot be used to approve anything."""
    res = client.post(f"{api}/admin/verification/readiness", headers=reviewer_auth, json={})
    assert res.status_code in (404, 405), res.text


# ---------------------------------------------------------------- malformed conflict survives
def test_queue_survives_a_plain_text_conflict_note(client, api, reviewer_auth, probe):
    _, row = probe
    res = client.get(f"{api}/admin/verification/queue", headers=reviewer_auth)
    assert res.status_code == 200, res.text
    item = next(i for i in res.json()["items"] if i["id"] == row.id)
    assert item["conflict_with"] == {"note": "plain text conflict note, not JSON"}


# ---------------------------------------------------------------- provisioning is CLI-only
def test_there_is_no_http_route_to_create_a_reviewer(client, api, reviewer_auth):
    for path in ("/admin/create-reviewer", "/admin/users/create-reviewer", "/admin/reviewers"):
        res = client.post(f"{api}{path}", headers=reviewer_auth,
                          json={"email": "x@example.org", "role": "DATA_MANAGER"})
        assert res.status_code in (404, 405), (path, res.status_code)


def test_a_new_reviewer_has_no_factor_and_therefore_cannot_decide(client, api, db):
    """The CLI creates the account but leaves MFA unenrolled, so the gate still refuses decisions."""
    user = User(email=f"c30-audit-nomfa-{os.urandom(3).hex()}@example.test", full_name="Audit NoMFA",
                password_hash=hash_password("Audit-Unique-Passphrase-31!"),
                role="DATA_MANAGER", is_active=True)
    db.add(user)
    db.commit()
    try:
        from app.core.security import create_access_token
        token = create_access_token(str(user.id), user.role)
        body = client.get(f"{api}/admin/verification/readiness",
                          headers={"Authorization": f"Bearer {token}"}).json()
        assert body["can_decide"] is False
        assert body["reason"] == "mfa_not_enrolled"
        assert body["mfa_enrolled"] is False
    finally:
        db.delete(user)
        db.commit()


def test_a_non_enrolled_reviewer_is_routed_to_enrolment_not_the_queue(client, api, db):
    """The real login path for a fresh DATA_MANAGER: enrolment-scoped token only, no queue access.

    This keeps the readiness story honest: an account with no factor cannot even load the queue, so
    the block is explained at sign-in (``mfa_enrolment_required``), not hidden.
    """
    email = f"c30-login-nomfa-{os.urandom(3).hex()}@example.test"
    password = "Login-Path-Unique-Passphrase-44!"
    user = User(email=email, full_name="Login NoMFA",
                password_hash=hash_password(password), role="DATA_MANAGER", is_active=True)
    db.add(user)
    db.commit()
    try:
        res = client.post(f"{api}/admin/auth/login", json={"email": email, "password": password})
        assert res.status_code == 200, res.text
        body = res.json()
        assert body.get("mfa_enrolment_required") is True
        token = body.get("token") or body.get("access_token")
        assert token
        queue = client.get(f"{api}/admin/verification/queue",
                           headers={"Authorization": f"Bearer {token}"})
        assert queue.status_code in (401, 403), queue.text
    finally:
        from app.models.crm import AuditLog
        db.rollback()
        db.query(AuditLog).filter(AuditLog.actor_email == email).delete()
        db.query(User).filter(User.email == email).delete()
        db.commit()
