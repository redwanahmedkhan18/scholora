"""Campaign 26 — who may certify a fact, and what stops the wrong answer being certified.

The scope of the campaign was "secure DATA_MANAGER authentication", and the standard it has to meet
is not "the role check exists" but "no account whose secret is public, or whose holder has not proved
a second factor, can move a claim from NEEDS_REVIEW to VERIFIED, by any route".

Each test names the attack it closes:

* a published demo password still works on a decision endpoint;
* a seeded demo account is treated as a legitimate reviewer;
* some other seeded staff account approves;
* approval is reached without an enrolled second factor;
* approval is reached by calling the service directly, bypassing the router;
* the audit trail records a reviewer who did not make the decision, or records nothing;
* one staff member sets another's password and takes over a reviewer account;
* a login refuses only in production, so a mis-set ENVIRONMENT re-opens the hole.
"""
from __future__ import annotations

import os
from datetime import datetime, timezone

import pytest
from app.core.database import SessionLocal
from app.core.security import create_access_token, hash_password
from app.models.crm import AuditLog, DataVerification, User
from app.models.education import Country, University
from app.services import review
from sqlalchemy import select

from task2_helpers import PROBE_TOTP_SECRET as PROBE_MFA_SECRET
from task2_helpers import cleanup, new_session

T = "TIER_1_OFFICIAL_UNIVERSITY"


# ------------------------------------------------------------------ fixtures
def _claim(db, field="official_name", value="Campaign 26 Fixture University"):
    country = db.execute(select(Country).where(Country.iso2 == "US")).scalars().first()
    uni = University(country_id=country.id, name=value, slug=f"c26-{os.urandom(4).hex()}",
                     city="Probe City", overview="Campaign 26 security fixture.",
                     source_url="https://c26.example.edu", source_type=T,
                     confidence="NEEDS_REVIEW", is_published=True, faqs=[])
    db.add(uni)
    db.flush()
    claim = DataVerification(entity_type="university", entity_id=uni.id, field_name=field,
                             field_value=value, source_url="https://c26.example.edu",
                             source_type=T, retrieved_at=datetime(2026, 12, 1),
                             status="NEEDS_REVIEW")
    db.add(claim)
    db.commit()
    return uni, claim


@pytest.fixture()
def db():
    session = new_session()
    try:
        yield session
    finally:
        session.close()


@pytest.fixture()
def pending(db):
    uni, claim = _claim(db)
    try:
        yield uni, claim
    finally:
        db.query(DataVerification).filter(DataVerification.entity_id == uni.id).delete()
        cleanup(db, uni)


def _seeded_login(client, api, email, password, secret=None):
    """Sign in exactly as a person would, and finish the challenge if one is demanded."""
    from app.core import mfa
    from app.seed_data import DEV_MFA_SECRET_ADMIN, DEV_MFA_SECRET_SENIOR

    secrets = {"admin@scholara.com.bd": DEV_MFA_SECRET_ADMIN,
               "senior@scholara.com.bd": DEV_MFA_SECRET_SENIOR,
               "data@scholara.com.bd": secret or DEV_MFA_SECRET_SENIOR}
    res = client.post(f"{api}/admin/auth/login", json={"email": email, "password": password})
    if res.status_code != 200:
        return res
    body = res.json()
    if body.get("access_token") and not body.get("mfa_enrolment_required"):
        token = body["access_token"]
        # An enrolment-scoped token is not a session: it exists only so the account can turn a second
        # factor on. Treat it as "no session", which is exactly what the application does.
        from app.core.security import decode_token

        if (decode_token(token) or {}).get("scope") == "mfa_enrolment":
            return None
        return token
    secret = secrets.get(email)
    if secret and body.get("challenge_token"):
        code = mfa.current_code(secret)
        two = client.post(f"{api}/admin/auth/mfa/challenge",
                          json={"challenge_token": body["challenge_token"], "code": code})
        if two.status_code == 200:
            return two.json().get("access_token")
    return body.get("challenge_token")


def _probe_staff(db, role: str, *, mfa: bool = False,
                 password_hash: str = "x") -> tuple[dict, int]:
    user = User(email=f"c26-{role.lower()}-{os.urandom(4).hex()}@scholara.test",
                full_name=f"C26 {role}", role=role, password_hash=password_hash, is_active=True)
    if mfa:
        user.mfa_secret = PROBE_MFA_SECRET
        user.mfa_confirmed_at = datetime.now(timezone.utc)
    db.add(user)
    db.commit()
    return {"Authorization": f"Bearer {create_access_token(str(user.id), role)}",
            "email": user.email}, int(user.id)


def _refusals(db, action="REVIEW_AUTHORITY_REFUSED"):
    return db.execute(select(AuditLog).where(AuditLog.action == action)).scalars().all()


# ------------------------------------------------------------------ A1: the published password
def _enrol_seeded_data_manager(db):
    """Give the demonstration account a second factor, as its own README instructions say to.

    The point of the test that follows is *not* that the account lacks a factor - it is that the
    factor does not save it. Anyone following the published instructions to the letter still must not
    be able to certify a claim, because the password is public.
    """
    from app.seed_data import DEV_MFA_SECRET_SENIOR

    user = db.query(User).filter(User.email == "data@scholara.com.bd").first()
    assert user is not None, "the development seed creates the demonstration data manager"
    user.mfa_secret = DEV_MFA_SECRET_SENIOR
    user.mfa_confirmed_at = datetime.now(timezone.utc)
    # A TOTP step cannot be spent twice (the replay guard), and this fixture signs in more than once.
    user.mfa_last_used_step = None
    db.commit()
    return user


def test_the_seeded_data_manager_cannot_even_obtain_a_session(client, api):
    """MFA is now mandatory for DATA_MANAGER, so the published password yields no session at all."""
    res = client.post(f"{api}/admin/auth/login",
                      json={"email": "data@scholara.com.bd", "password": "Data@12345"})
    assert res.status_code == 200, res.text
    body = res.json()
    assert body.get("mfa_enrolment_required") is True, (
        "an unenrolled DATA_MANAGER must be handed an enrolment token, not a session")
    from app.core.security import decode_token

    assert (decode_token(body["access_token"]) or {}).get("scope") == "mfa_enrolment"
    probe = client.get(f"{api}/admin/admissions/cycles",
                       headers={"Authorization": f"Bearer {body['access_token']}"})
    assert probe.status_code in (401, 403), "an enrolment token is not a session"


def test_the_published_data_manager_password_cannot_approve_anything(client, api, pending, db):
    """The seeded DATA_MANAGER is a demonstration account: its password is in this repository.

    Even with a second factor enrolled - the published instructions - the account must not decide a
    claim, otherwise anybody who can read the source can certify facts students are shown as fact.
    """
    _, claim = pending
    _enrol_seeded_data_manager(db)
    token = _seeded_login(client, api, "data@scholara.com.bd", "Data@12345")
    assert isinstance(token, str) and token, "the demo account signs in locally with its published code"
    from app.core.security import decode_token

    assert (decode_token(token) or {}).get("scope") is None, "a full session was issued"
    res = client.post(f"{api}/admin/verification/{claim.id}/resolve",
                      json={"status": "VERIFIED"}, headers={"Authorization": f"Bearer {token}"})
    assert res.status_code == 403, res.text
    assert "published" in res.json()["detail"].lower()

    db = SessionLocal()
    try:
        assert db.get(DataVerification, claim.id).status == "NEEDS_REVIEW"
        reasons = [(row.detail or {}).get("reason") for row in _refusals(db)]
        assert "published_credential" in reasons
    finally:
        db.close()


def test_the_request_is_audited_without_the_secret(client, api, pending, db):
    _, claim = pending
    _enrol_seeded_data_manager(db)
    token = _seeded_login(client, api, "data@scholara.com.bd", "Data@12345")
    client.post(f"{api}/admin/verification/{claim.id}/resolve",
                json={"status": "VERIFIED"}, headers={"Authorization": f"Bearer {token}"})
    db = SessionLocal()
    try:
        rows = _refusals(db)
        assert rows, "a refused approval must be visible to an operator"
        blob = " ".join(str(row.detail) + " " + str(row.actor_email) for row in rows)
        assert "Data@12345" not in blob
        assert "password_hash" not in blob and "Bearer " not in blob
        assert rows[-1].actor_email == "data@scholara.com.bd"
    finally:
        db.close()


def test_the_seeded_senior_counselor_cannot_approve(client, api, pending):
    _, claim = pending
    token = _seeded_login(client, api, "senior@scholara.com.bd", "Senior@12345")
    res = client.post(f"{api}/admin/verification/{claim.id}/resolve",
                      json={"status": "VERIFIED"}, headers={"Authorization": f"Bearer {token}"})
    assert res.status_code == 403, res.text


def test_a_login_with_a_published_password_is_refused_outside_a_demo_environment(
        client, api, monkeypatch):
    """A deployment that mis-sets ENVIRONMENT must still not be enterable with a public secret."""
    from app.core.config import settings

    monkeypatch.setattr(settings, "environment", "staging")
    res = client.post(f"{api}/admin/auth/login",
                      json={"email": "data@scholara.com.bd", "password": "Data@12345"})
    assert res.status_code == 403, res.text
    assert "default password" in res.json()["detail"].lower()


# ------------------------------------------------------------------ A2: the second factor
def test_a_data_manager_without_an_enrolled_factor_cannot_approve(client, api, pending, db):
    _, claim = pending
    headers, _ = _probe_staff(db, "DATA_MANAGER", mfa=False)
    res = client.post(f"{api}/admin/verification/{claim.id}/resolve",
                      json={"status": "VERIFIED"}, headers=headers)
    assert res.status_code == 403, res.text
    assert "factor" in res.json()["detail"].lower()
    db.expire_all()
    assert db.get(DataVerification, claim.id).status == "NEEDS_REVIEW"


def test_an_enrolled_reviewer_can_approve_and_is_named(client, api, pending, reviewer_auth):
    _, claim = pending
    res = client.post(f"{api}/admin/verification/{claim.id}/resolve",
                      json={"status": "VERIFIED"}, headers=reviewer_auth)
    assert res.status_code == 200, res.text
    db = SessionLocal()
    try:
        row = db.get(DataVerification, claim.id)
        assert row.status == "VERIFIED"
        assert row.verified_by == "reviewer@scholara.test"
    finally:
        db.close()


def test_a_counselor_can_never_approve(client, api, pending, db):
    _, claim = pending
    headers, _ = _probe_staff(db, "COUNSELOR", mfa=True)
    res = client.post(f"{api}/admin/verification/{claim.id}/resolve",
                      json={"status": "VERIFIED"}, headers=headers)
    assert res.status_code == 403, res.text


def test_the_reviewer_identity_comes_from_the_session_not_the_body(client, api, pending, reviewer_auth):
    _, claim = pending
    res = client.post(f"{api}/admin/verification/{claim.id}/resolve",
                      json={"status": "VERIFIED", "verified_by": "data@scholara.com.bd",
                            "actor_email": "data@scholara.com.bd"}, headers=reviewer_auth)
    assert res.status_code == 200, res.text
    db = SessionLocal()
    try:
        assert db.get(DataVerification, claim.id).verified_by == "reviewer@scholara.test"
    finally:
        db.close()


def test_every_decision_route_is_gated_by_the_same_policy(client, api, db):
    """A gate on one endpoint is not a policy; each decision route is checked separately."""
    uni, claim = _claim(db)
    try:
        probe, _ = _probe_staff(db, "DATA_MANAGER", mfa=False)
        change = None
        from app.models.crm import CatalogueChange
        change = CatalogueChange(entity_type="university", entity_id=uni.id,
                                 field_name="official_name", previous_value="A", new_value="B",
                                 status="PENDING", source_url="https://c26.example.edu")
        db.add(change)
        db.commit()
        for path, body in (
            (f"/admin/verification/{claim.id}/resolve", {"status": "VERIFIED"}),
            (f"/admin/verification/{claim.id}/withdraw", {"reason": "probe"}),
            (f"/admin/verification/{claim.id}/retire", {"reason": "probe"}),
            (f"/admin/verification/changes/{change.id}/decide", {"status": "APPROVED"}),
        ):
            res = client.post(f"{api}{path}", json=body, headers=probe)
            assert res.status_code == 403, f"{path} accepted a reviewer with no second factor"
        db.expire_all()
        assert db.get(DataVerification, claim.id).status == "NEEDS_REVIEW"
        assert db.get(CatalogueChange, change.id).status == "PENDING"
    finally:
        db.query(CatalogueChange).filter(CatalogueChange.entity_id == uni.id).delete()
        db.query(DataVerification).filter(DataVerification.entity_id == uni.id).delete()
        cleanup(db, uni)


# ------------------------------------------------------------------ A3: self-approval
def test_the_service_layer_refuses_a_reviewer_without_an_identity(db, pending):
    """Calling the service directly skips the router, so the service enforces what it can."""
    _, claim = pending
    with pytest.raises(review.ReviewError):
        review.resolve_field(db, claim, status="VERIFIED", actor_email="")
    db.rollback()
    db.expire_all()
    assert db.get(DataVerification, claim.id).status == "NEEDS_REVIEW"


def test_an_uploader_cannot_approve_the_row_they_imported(client, api, db):
    """Self-approval: the person who staged the row is not the person who may certify it."""
    uni, claim = _claim(db)
    try:
        uploader, _ = _probe_staff(db, "DATA_MANAGER", mfa=True)
        import_batch = None
        from app.models.crm import ImportBatch, ImportRow

        import_batch = ImportBatch(reference="c26-batch", filename="c26.csv",
                                   entity_type="university", status="COMMITTED",
                                   uploaded_by=uploader["email"],
                                   source_url="https://c26.example.edu", source_type=T)
        db.add(import_batch)
        db.flush()
        db.add(ImportRow(batch_id=import_batch.id, line_number=1, natural_key=uni.slug,
                         action="CREATE", target_id=uni.id, decision="APPLIED", applied=True))
        db.commit()
        res = client.post(f"{api}/admin/verification/{claim.id}/resolve",
                          json={"status": "VERIFIED"}, headers=uploader)
        assert res.status_code == 409, res.text
        assert "uploaded by the same account" in res.json()["detail"]
        db.expire_all()
        assert db.get(DataVerification, claim.id).status == "NEEDS_REVIEW"
    finally:
        db.query(DataVerification).filter(DataVerification.entity_id == uni.id).delete()
        db.query(ImportRow).filter(ImportRow.natural_key == uni.slug).delete()
        db.query(ImportBatch).filter(ImportBatch.reference == "c26-batch").delete()
        cleanup(db, uni)


# ------------------------------------------------------------------ A4: credentials of other accounts
def test_a_counselor_cannot_set_another_users_password(client, api, db):
    """Measured defect: `PUT /admin/users/{id}` with a password was open to any staff session."""
    target = User(email=f"c26-target-{os.urandom(4).hex()}@scholara.test", full_name="Target",
                  role="DATA_MANAGER", password_hash=hash_password("Target-Passphrase-2026!"),
                  is_active=True, mfa_confirmed_at=datetime.now(timezone.utc),
                  mfa_secret=PROBE_MFA_SECRET)
    db.add(target)
    db.commit()
    original = target.password_hash
    try:
        for role in ("COUNSELOR", "SENIOR_COUNSELOR", "APPLICATION_OFFICER"):
            probe, _ = _probe_staff(db, role, mfa=True)
            res = client.put(f"{api}/admin/users/{target.id}",
                             json={"password": "Attacker-Passphrase-2026!"}, headers=probe)
            assert res.status_code == 403, f"{role} could replace another account's password"
        db.expire_all()
        assert db.get(User, target.id).password_hash == original
    finally:
        db.delete(db.get(User, target.id))
        db.commit()


def test_an_administrator_password_change_is_audited(client, api, db, auth):
    target = User(email=f"c26-admin-set-{os.urandom(4).hex()}@scholara.test", full_name="Target",
                  role="COUNSELOR", password_hash=hash_password("Target-Passphrase-2026!"),
                  is_active=True)
    db.add(target)
    db.commit()
    try:
        res = client.put(f"{api}/admin/users/{target.id}",
                         json={"password": "Rotated-Passphrase-2026!"}, headers=auth)
        assert res.status_code == 200, res.text
        db.expire_all()
        entries = db.execute(select(AuditLog).where(
            AuditLog.action == "USER_PASSWORD_SET_BY_FORM",
            AuditLog.entity_id == target.id)).scalars().all()
        assert entries and entries[-1].actor_email == "admin@scholara.com.bd"
    finally:
        db.query(AuditLog).filter(AuditLog.action == "USER_PASSWORD_SET_BY_FORM").delete()
        db.delete(db.get(User, target.id))
        db.commit()


# ------------------------------------------------------------------ A5: nothing approves itself
def test_pending_claims_are_never_auto_approved(db):
    """No scheduled job, derivation or retrieval step promotes a claim. Only a person does."""
    uni, claim = _claim(db)
    try:
        for _ in range(2):
            review.recompute_entity_confidence(db, "university", uni.id)
            review.refresh_entity_state(db, "university", uni.id, "system@scholara.test")
            db.commit()
        db.expire_all()
        assert db.get(DataVerification, claim.id).status == "NEEDS_REVIEW"
        assert db.get(University, uni.id).confidence == "NEEDS_REVIEW"
    finally:
        db.query(DataVerification).filter(DataVerification.entity_id == uni.id).delete()
        cleanup(db, uni)
