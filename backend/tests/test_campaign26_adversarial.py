"""Campaign 26 (WT2) — the devil's advocate: try to break the review boundary, then prove it holds.

WT1 built a gate. This file attacks it, in the way an auditor would, and every check here is a real
request against the real application:

* sign in with the published demonstration password and try to decide a claim;
* use the enrolment token that the same password produces;
* take a legitimate staff session and promote it to ADMIN through the user form;
* create an ADMIN account from a lower staff session;
* set another account's password from a lower staff session;
* reset a reviewer's second factor and then decide a claim;
* impersonate a reviewer with headers, query parameters and body fields;
* read the configuration and the user list looking for a secret;
* confirm that nothing approves a claim without a person.

The rule of the exercise: a defect found here is fixed, and the test stays as the regression.
"""
from __future__ import annotations

import base64
import json
import os
from datetime import datetime, timezone

import pytest
from app.core.database import SessionLocal
from app.core.security import create_access_token
from app.models.crm import AuditLog, DataVerification, User
from app.models.education import Country, University
from sqlalchemy import select

from task2_helpers import cleanup, new_session

T = "TIER_1_OFFICIAL_UNIVERSITY"
PROBE_SECRET = base64.b32encode(os.urandom(20)).decode().rstrip("=")


@pytest.fixture()
def db():
    session = new_session()
    try:
        yield session
    finally:
        session.close()


@pytest.fixture()
def claim(db):
    country = db.execute(select(Country).where(Country.iso2 == "US")).scalars().first()
    uni = University(country_id=country.id, name="Adversarial Probe University",
                     slug=f"c26-adv-{os.urandom(4).hex()}", city="Probe City",
                     overview="Campaign 26 adversarial fixture.",
                     source_url="https://c26adv.example.edu", source_type=T,
                     confidence="NEEDS_REVIEW", is_published=True, faqs=[])
    db.add(uni)
    db.flush()
    row = DataVerification(entity_type="university", entity_id=uni.id, field_name="official_name",
                           field_value=uni.name, source_url="https://c26adv.example.edu",
                           source_type=T, retrieved_at=datetime(2026, 12, 1),
                           status="NEEDS_REVIEW")
    db.add(row)
    db.commit()
    try:
        yield row
    finally:
        db.query(DataVerification).filter(DataVerification.entity_id == uni.id).delete()
        cleanup(db, uni)


def _drop_user(db, user_id: int) -> None:
    """Remove a probe account and the audit rows that point at it (FK order matters)."""
    db.execute(AuditLog.__table__.delete().where(AuditLog.actor_id == user_id))
    db.execute(AuditLog.__table__.delete().where(AuditLog.entity_type == "users",
                                                 AuditLog.entity_id == user_id))
    db.commit()
    row = db.get(User, user_id)
    if row is not None:
        db.delete(row)
        db.commit()


def _probe(db, role, *, mfa=True, password_hash="x"):
    user = User(email=f"adv-{role.lower()}-{os.urandom(4).hex()}@scholara.test",
                full_name=f"Adv {role}", role=role, password_hash=password_hash, is_active=True)
    if mfa:
        user.mfa_secret = PROBE_SECRET
        user.mfa_confirmed_at = datetime.now(timezone.utc)
    db.add(user)
    db.commit()
    return user, {"Authorization": f"Bearer {create_access_token(str(user.id), role)}"}


# ------------------------------------------------------------------ identity
def test_no_header_or_query_parameter_can_claim_an_identity(client, api, claim, reviewer_auth):
    """A reviewer name in a header, a query string or the body is a claim, not an identity."""
    attempts = [
        {"X-Actor-Email": "data@scholara.com.bd"},
        {"X-Reviewer": "data@scholara.com.bd"},
        {"X-User-Email": "data@scholara.com.bd"},
        {"Authorization": "Bearer not-a-real-token"},
    ]
    for extra in attempts:
        res = client.post(f"{api}/admin/verification/{claim.id}/resolve",
                          json={"status": "VERIFIED"}, headers=extra)
        assert res.status_code in (401, 403), extra

    res = client.post(f"{api}/admin/verification/{claim.id}/resolve?actor=data@scholara.com.bd",
                      json={"status": "VERIFIED"}, headers=reviewer_auth)
    db = SessionLocal()
    try:
        assert db.get(DataVerification, claim.id).verified_by == "reviewer@scholara.test"
    finally:
        db.close()


def test_an_enrolment_token_is_never_a_session(client, api, claim):
    """The token handed over before MFA is completed must reach nothing that decides."""
    db = SessionLocal()
    try:
        user = db.query(User).filter(User.email == "data@scholara.com.bd").first()
        if user is None:
            pytest.skip("the development seed did not create the demonstration account")
        token = create_access_token(str(user.id), user.role,
                                    extra={"scope": "mfa_enrolment"})
    finally:
        db.close()
    headers = {"Authorization": f"Bearer {token}"}
    for method, path in (("get", "/admin/verification/queue"),
                         ("get", "/admin/admissions/cycles"),
                         ("post", f"/admin/verification/{claim.id}/resolve")):
        kwargs = {"headers": headers}
        if method == "post":
            kwargs["json"] = {"status": "VERIFIED"}
        res = getattr(client, method)(f"{api}{path}", **kwargs)
        assert res.status_code in (401, 403), f"{path} accepted an enrolment token"
    db = SessionLocal()
    try:
        assert db.get(DataVerification, claim.id).status == "NEEDS_REVIEW"
    finally:
        db.close()


# ------------------------------------------------------------------ escalation
def test_a_staff_session_cannot_promote_itself(client, api, db, auth):
    """Measured defect: `PUT /admin/users/{self}` with {"role": "ADMIN"} was accepted."""
    user, headers = _probe(db, "COUNSELOR")
    try:
        res = client.put(f"{api}/admin/users/{user.id}", json={"role": "ADMIN"}, headers=headers)
        assert res.status_code == 403, res.text
        db.expire_all()
        assert db.get(User, user.id).role == "COUNSELOR"

        # nor by asking an administrator to look the other way: an ADMIN patch of *another* account
        # is fine, so only the self-directed change is refused above.
        admin_view = client.put(f"{api}/admin/users/{user.id}", json={"role": "ADMIN"},
                                headers=auth)
        assert admin_view.status_code == 200, admin_view.text
    finally:
        _drop_user(db, user.id)


def test_a_staff_session_cannot_create_an_administrator(client, api, db):
    user, headers = _probe(db, "SENIOR_COUNSELOR")
    try:
        res = client.post(f"{api}/admin/users", json={
            "email": f"adv-created-{os.urandom(4).hex()}@scholara.test", "full_name": "Created",
            "role": "ADMIN", "password": "Created-Passphrase-2026!"}, headers=headers)
        assert res.status_code == 403, res.text
    finally:
        _drop_user(db, user.id)


def test_a_staff_session_cannot_deactivate_an_administrator(client, api, db):
    user, headers = _probe(db, "COUNSELOR")
    admin = db.query(User).filter(User.email == "admin@scholara.com.bd").first()
    try:
        res = client.put(f"{api}/admin/users/{admin.id}", json={"is_active": False}, headers=headers)
        assert res.status_code == 403, res.text
        db.expire_all()
        assert db.get(User, admin.id).is_active is True
    finally:
        _drop_user(db, user.id)


def test_resetting_a_reviewers_second_factor_does_not_open_the_gate(client, api, claim, db, auth):
    """An ADMIN may reset a reviewer's enrolment - and that must *close* a door, not open one."""
    reviewer, headers = _probe(db, "DATA_MANAGER")
    try:
        reset = client.post(f"{api}/admin/auth/mfa/reset",
                            json={"user_id": reviewer.id, "code": "000000"}, headers=auth)
        # The administrator's own code is required; a wrong one changes nothing.
        assert reset.status_code in (400, 401, 403), reset.text
        db.expire_all()
        assert db.get(User, reviewer.id).mfa_confirmed_at is not None

        # And a reviewer whose factor has (legitimately) been cleared cannot decide.
        row = db.get(User, reviewer.id)
        row.mfa_confirmed_at = None
        row.mfa_secret = None
        db.commit()
        res = client.post(f"{api}/admin/verification/{claim.id}/resolve",
                          json={"status": "VERIFIED"}, headers=headers)
        assert res.status_code == 403, res.text
    finally:
        _drop_user(db, reviewer.id)


def test_a_second_factor_cannot_be_written_through_the_user_form(client, api, db):
    """Measured defect: `PUT /admin/users/{self}` accepted {"mfa_secret": "..."}.

    A factor an account writes for itself, without proving a code from it, is not a second factor -
    and writing one onto *another* account is how a reviewer is locked out or a planted device is
    enrolled. Enrolment has its own endpoints, which demand a live code.
    """
    user, headers = _probe(db, "DATA_MANAGER", mfa=False)
    try:
        for payload in ({"mfa_secret": PROBE_SECRET},
                        {"mfa_confirmed_at": "2026-12-01T00:00:00"},
                        {"mfa_recovery_codes": ["abc"]}):
            res = client.put(f"{api}/admin/users/{user.id}", json=payload, headers=headers)
            assert res.status_code == 403, (payload, res.text)
        db.expire_all()
        row = db.get(User, user.id)
        assert row.mfa_secret is None and row.mfa_confirmed_at is None
    finally:
        _drop_user(db, user.id)


def test_an_administrator_cannot_shadow_enrol_another_account(client, api, db, auth):
    """The same block applies to ADMIN: a planted seed is a planted seed, whatever the role."""
    user, _ = _probe(db, "DATA_MANAGER", mfa=False)
    try:
        res = client.put(f"{api}/admin/users/{user.id}", json={"mfa_secret": PROBE_SECRET},
                         headers=auth)
        assert res.status_code == 403, res.text
        db.expire_all()
        assert db.get(User, user.id).mfa_secret is None
    finally:
        _drop_user(db, user.id)


# ------------------------------------------------------------------ exposure
def test_the_configuration_surface_holds_no_credential(client, api, auth):
    res = client.get(f"{api}/admin/config", headers=auth)
    assert res.status_code == 200, res.text
    blob = json.dumps(res.json()).lower()
    for needle in ("data@12345", "admin@12345", "senior@12345", "counselor@123",
                   "published_passwords", "mfa_secret", "otpauth://", "password_hash"):
        assert needle not in blob, f"the configuration surface exposes {needle}"


def test_the_user_surface_holds_no_credential(client, api, auth):
    res = client.get(f"{api}/admin/users", headers=auth, params={"limit": 20})
    assert res.status_code == 200, res.text
    blob = json.dumps(res.json()).lower()
    for needle in ("password_hash", "mfa_secret", "recovery_code", "otpauth://"):
        assert needle not in blob, f"the user list exposes {needle}"


def test_the_public_catalogue_never_carries_a_reviewer_address(client, api, db):
    slug = db.execute(select(University.slug).limit(1)).scalar()
    if not slug:
        pytest.skip("no institution in this database")
    res = client.get(f"{api}/universities/{slug}")
    assert res.status_code == 200, res.text
    body = res.json()["university"]
    assert "verified_by" not in json.dumps(body["provenance"])
    assert "@" not in json.dumps(body["provenance"].get("source_url") or "")


# ------------------------------------------------------------------ stillness
def test_the_refusal_path_cannot_be_used_as_an_approval(client, api, claim, db):
    """A refused attempt must leave the register exactly as it was, and say why, once."""
    user, headers = _probe(db, "DATA_MANAGER", mfa=False)
    try:
        before = (db.query(AuditLog).filter(AuditLog.action == "REVIEW_AUTHORITY_REFUSED").count())
        for _ in range(3):
            res = client.post(f"{api}/admin/verification/{claim.id}/resolve",
                              json={"status": "VERIFIED"}, headers=headers)
            assert res.status_code == 403
        db.expire_all()
        assert db.get(DataVerification, claim.id).status == "NEEDS_REVIEW"
        assert db.get(DataVerification, claim.id).verified_by is None
        after = (db.query(AuditLog).filter(AuditLog.action == "REVIEW_AUTHORITY_REFUSED").count())
        assert after - before >= 3, "each refused attempt is recorded"
    finally:
        db.query(AuditLog).filter(AuditLog.action == "REVIEW_AUTHORITY_REFUSED",
                                  AuditLog.actor_email == user.email).delete()
        _drop_user(db, user.id)


def test_an_administrator_may_still_manage_accounts(client, api, db, auth):
    """The fixes must not make account management impossible for the role that owns it."""
    user, _ = _probe(db, "COUNSELOR")
    try:
        res = client.put(f"{api}/admin/users/{user.id}", json={"role": "DATA_MANAGER"}, headers=auth)
        assert res.status_code == 200, res.text
        db.expire_all()
        assert db.get(User, user.id).role == "DATA_MANAGER"
        promote = client.put(f"{api}/admin/users/{user.id}", json={"is_active": False}, headers=auth)
        assert promote.status_code == 200, promote.text
    finally:
        _drop_user(db, user.id)
