"""Campaign 40 — verified email-identity change, and the generic-CRUD email lock.

Email is a login identifier. Before this campaign the generic admin form set ``users.email`` from a
payload for any staff role, with no proof the address belonged to the account — a silent
account-takeover vector. These tests pin the replacement: the generic form refuses ``email``, and the
only way to change it is an ADMIN-proposed, single-use-token, verified change that never touches a
role, password, MFA state or account status.

No real email is sent: the delivery seam is monkeypatched and the token is captured from the message.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

import pytest
from app.core.security import hash_password
from app.models.crm import User
from app.services import email as email_service
from app.services import identity


# --------------------------------------------------------------------------- helpers / fixtures
def _mk_user(db, *, email, role="DATA_MANAGER", password="Data@12345", mfa=False, active=True):
    u = User(email=email, full_name="Test Target", role=role,
             password_hash=hash_password(password), is_active=active)
    if mfa:
        u.mfa_secret = "JBSWY3DPEHPK3PXP"
        u.mfa_confirmed_at = datetime.now(timezone.utc).replace(tzinfo=None)
    db.add(u)
    db.commit()
    db.refresh(u)
    return u


@pytest.fixture()
def captured(monkeypatch):
    """Make the email service 'configured' and capture every message instead of sending it."""
    sent: list[dict] = []
    monkeypatch.setattr(email_service, "configured", lambda: True)

    class _R:
        ok = True

    def _send(to, subject, text, *a, **k):
        sent.append({"to": to, "subject": subject, "text": text})
        return _R()

    monkeypatch.setattr(email_service, "send", _send)
    return sent


def _token_from(sent, to):
    for msg in reversed(sent):
        if msg["to"] == to:
            m = re.search(r"token=([^\s&\"']+)", msg["text"])
            if m:
                return m.group(1)
    raise AssertionError(f"no token emailed to {to}")


# =============================================================== generic-CRUD email lock
def test_generic_user_edit_refuses_email(client, api, auth, db):
    u = _mk_user(db, email="lock-target@example.test")
    res = client.put(f"{api}/admin/users/{u.id}", headers=auth,
                     json={"email": "attacker@example.test"})
    assert res.status_code == 409, res.text
    db.expire_all()
    assert db.get(User, u.id).email == "lock-target@example.test"


def test_generic_user_edit_cannot_stamp_identity_columns(client, api, auth, db):
    u = _mk_user(db, email="identity-cols@example.test")
    res = client.put(f"{api}/admin/users/{u.id}", headers=auth,
                     json={"email_verified_at": "2020-01-01T00:00:00",
                           "pending_email": "x@example.test"})
    # 200 (blocked columns are silently dropped, as for other security columns) but nothing applied.
    assert res.status_code in (200, 403), res.text
    db.expire_all()
    row = db.get(User, u.id)
    assert row.email_verified_at is None
    assert row.pending_email is None


# =============================================================== authorization
def test_identity_endpoints_are_admin_only(client, api, auth, reviewer_auth, db):
    u = _mk_user(db, email="authz-target@example.test")
    # anonymous
    assert client.get(f"{api}/admin/identity/accounts").status_code in (401, 403)
    assert client.post(f"{api}/admin/identity/users/{u.id}/email-change",
                       json={"email": "n@example.test"}).status_code in (401, 403)
    # DATA_MANAGER (full session + MFA) is still not ADMIN
    assert client.get(f"{api}/admin/identity/accounts", headers=reviewer_auth).status_code == 403
    assert client.post(f"{api}/admin/identity/users/{u.id}/email-change", headers=reviewer_auth,
                       json={"email": "n@example.test"}).status_code == 403
    # ADMIN can read the inventory
    assert client.get(f"{api}/admin/identity/accounts", headers=auth).status_code == 200


# =============================================================== proposal lifecycle
def test_proposal_sets_pending_without_changing_email(client, api, auth, captured, db):
    u = _mk_user(db, email="propose@example.test")
    res = client.post(f"{api}/admin/identity/users/{u.id}/email-change", headers=auth,
                      json={"email": "New.Address@Example.TEST "})
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["status"] == "pending_verification"
    assert body["pending_email"] == "new.address@example.test"      # normalised
    assert body["verification_sent"] is True
    assert "token" not in body and "pending_email_token_hash" not in body
    db.expire_all()
    row = db.get(User, u.id)
    assert row.email == "propose@example.test"                      # canonical unchanged
    assert row.pending_email == "new.address@example.test"
    assert row.pending_email_token_hash and len(row.pending_email_token_hash) == 64
    assert row.pending_email_expires_at > datetime.now(timezone.utc).replace(tzinfo=None)


def test_proposal_rejects_invalid_email(client, api, auth, db):
    u = _mk_user(db, email="invalid@example.test")
    for bad in ("", "no-at-sign", "a@b", "a b@c.com", "x@y.com,evil@z.com"):
        res = client.post(f"{api}/admin/identity/users/{u.id}/email-change", headers=auth,
                          json={"email": bad})
        assert res.status_code == 400, (bad, res.text)


def test_proposal_rejects_duplicate_email(client, api, auth, db):
    _mk_user(db, email="taken@example.test")
    u = _mk_user(db, email="dup-proposer@example.test")
    res = client.post(f"{api}/admin/identity/users/{u.id}/email-change", headers=auth,
                      json={"email": "TAKEN@example.test"})   # case-insensitive duplicate
    assert res.status_code == 409, res.text


def test_proposal_rejects_unchanged_email(client, api, auth, db):
    u = _mk_user(db, email="same@example.test")
    res = client.post(f"{api}/admin/identity/users/{u.id}/email-change", headers=auth,
                      json={"email": "Same@Example.test"})
    assert res.status_code == 409


# =============================================================== confirmation
def test_valid_token_replaces_email_and_consumes_token(client, api, auth, captured, db):
    u = _mk_user(db, email="confirm@example.test")
    client.post(f"{api}/admin/identity/users/{u.id}/email-change", headers=auth,
                json={"email": "verified@example.test"})
    token = _token_from(captured, "verified@example.test")

    res = client.post(f"{api}/auth/email-change/confirm", json={"token": token})
    assert res.status_code == 200, res.text
    db.expire_all()
    row = db.get(User, u.id)
    assert row.email == "verified@example.test"
    assert row.email_verified_at is not None
    assert row.pending_email is None and row.pending_email_token_hash is None
    assert identity.identity_status(row) == "verified"

    # single use: the same token is now refused
    assert client.post(f"{api}/auth/email-change/confirm", json={"token": token}).status_code == 400


def test_confirm_rejects_token_for_another_user(client, api, auth, captured, db):
    u = _mk_user(db, email="owner@example.test")
    client.post(f"{api}/admin/identity/users/{u.id}/email-change", headers=auth,
                json={"email": "target@example.test"})
    token = _token_from(captured, "target@example.test")
    forged = re.sub(r"^\d+", str(u.id + 9999), token)     # point the token at another id
    assert client.post(f"{api}/auth/email-change/confirm", json={"token": forged}).status_code == 400


def test_confirm_rejects_expired_token(client, api, auth, captured, db):
    u = _mk_user(db, email="expired@example.test")
    client.post(f"{api}/admin/identity/users/{u.id}/email-change", headers=auth,
                json={"email": "late@example.test"})
    token = _token_from(captured, "late@example.test")
    db.expire_all()
    row = db.get(User, u.id)
    row.pending_email_expires_at = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(minutes=1)
    db.commit()
    assert client.post(f"{api}/auth/email-change/confirm", json={"token": token}).status_code == 400


def test_confirm_rejects_token_after_cancel(client, api, auth, captured, db):
    u = _mk_user(db, email="cancel@example.test")
    client.post(f"{api}/admin/identity/users/{u.id}/email-change", headers=auth,
                json={"email": "cancelled@example.test"})
    token = _token_from(captured, "cancelled@example.test")
    assert client.delete(f"{api}/admin/identity/users/{u.id}/email-change", headers=auth).status_code == 200
    assert client.post(f"{api}/auth/email-change/confirm", json={"token": token}).status_code == 400


def test_a_newer_proposal_invalidates_the_older_token(client, api, auth, captured, db):
    u = _mk_user(db, email="supersede@example.test")
    client.post(f"{api}/admin/identity/users/{u.id}/email-change", headers=auth,
                json={"email": "first@example.test"})
    old = _token_from(captured, "first@example.test")
    # A valid second proposal is a secure resend and is rate-limited for a minute; age the first
    # proposal so this models an administrator re-issuing after that minute (the point of the test).
    db.expire_all()
    row = db.get(User, u.id)
    row.pending_email_requested_at = row.pending_email_requested_at - timedelta(minutes=2)
    db.commit()
    client.post(f"{api}/admin/identity/users/{u.id}/email-change", headers=auth,
                json={"email": "second@example.test"})
    assert client.post(f"{api}/auth/email-change/confirm", json={"token": old}).status_code == 400
    new = _token_from(captured, "second@example.test")
    assert client.post(f"{api}/auth/email-change/confirm", json={"token": new}).status_code == 200


def test_confirm_refuses_an_address_taken_after_proposal(client, api, auth, captured, db):
    u = _mk_user(db, email="race-a@example.test")
    client.post(f"{api}/admin/identity/users/{u.id}/email-change", headers=auth,
                json={"email": "race-target@example.test"})
    token = _token_from(captured, "race-target@example.test")
    # Another account grabs the address between proposal and confirmation.
    _mk_user(db, email="race-target@example.test")
    assert client.post(f"{api}/auth/email-change/confirm", json={"token": token}).status_code == 400


def test_cancel_clears_pending(client, api, auth, db):
    u = _mk_user(db, email="clear@example.test")
    client.post(f"{api}/admin/identity/users/{u.id}/email-change", headers=auth,
                json={"email": "pending@example.test"})
    res = client.delete(f"{api}/admin/identity/users/{u.id}/email-change", headers=auth)
    assert res.status_code == 200
    db.expire_all()
    row = db.get(User, u.id)
    assert row.pending_email is None and row.email == "clear@example.test"


# =============================================================== DATA_MANAGER preserves security
def test_email_change_preserves_role_password_mfa_and_blockers(client, api, auth, captured, db):
    from app.core import reviewer

    # A seeded-style DATA_MANAGER: published password, MFA not enrolled.
    u = _mk_user(db, email="data.manager@example.test", role="DATA_MANAGER", password="Data@12345")
    before_hash = u.password_hash
    before_id = u.id
    client.post(f"{api}/admin/identity/users/{u.id}/email-change", headers=auth,
                json={"email": "reviewer.person@example.test"})
    token = _token_from(captured, "reviewer.person@example.test")
    assert client.post(f"{api}/auth/email-change/confirm", json={"token": token}).status_code == 200

    db.expire_all()
    row = db.get(User, before_id)
    # identity replaced, but nothing about security posture changed
    assert row.email == "reviewer.person@example.test"
    assert row.id == before_id
    assert row.role == "DATA_MANAGER"                 # not promoted to ADMIN
    assert row.is_active is True
    assert row.mfa_confirmed_at is None               # MFA still unenrolled
    assert row.password_hash == before_hash           # password untouched (still published)
    # still blocked from deciding: MFA blocker, then published-credential blocker behind it
    assert reviewer.refusal_reason(row) == reviewer.MFA_NOT_ENROLLED
    row.mfa_confirmed_at = datetime.now(timezone.utc).replace(tzinfo=None)
    assert reviewer.refusal_reason(row) == reviewer.PUBLISHED_CREDENTIAL


# =============================================================== inventory
def test_inventory_reports_identity_status_without_secrets(client, api, auth, db):
    u = _mk_user(db, email="inventory@example.test")
    u.pending_email = "inv-pending@example.test"
    u.pending_email_token_hash = "a" * 64
    db.commit()
    res = client.get(f"{api}/admin/identity/accounts?needs_attention=true", headers=auth)
    assert res.status_code == 200
    body = res.json()
    assert "counts" in body and "items" in body
    mine = [i for i in body["items"] if i["id"] == u.id]
    assert mine and mine[0]["identity_status"] == "pending_verification"
    assert mine[0]["pending_email"] == "inv-pending@example.test"
    # never leaks the token hash
    import json as _json
    assert "pending_email_token_hash" not in _json.dumps(body)
    assert "aaaaaaaa" not in _json.dumps(body)


def test_public_confirm_needs_no_session(client, api, db):
    # A malformed token from an anonymous caller is refused cleanly (400), not with an auth error.
    assert client.post(f"{api}/auth/email-change/confirm", json={"token": "garbage"}).status_code == 400
    assert client.post(f"{api}/auth/email-change/confirm", json={"token": ""}).status_code == 400


def test_proposal_rejects_an_address_pending_on_another_account(client, api, auth, db):
    a = _mk_user(db, email="pend-a@example.test")
    b = _mk_user(db, email="pend-b@example.test")
    client.post(f"{api}/admin/identity/users/{a.id}/email-change", headers=auth,
                json={"email": "shared-target@example.test"})
    res = client.post(f"{api}/admin/identity/users/{b.id}/email-change", headers=auth,
                      json={"email": "shared-target@example.test"})
    assert res.status_code == 409, res.text


def test_confirm_refuses_an_inactive_account(client, api, auth, captured, db):
    u = _mk_user(db, email="inactive-owner@example.test")
    client.post(f"{api}/admin/identity/users/{u.id}/email-change", headers=auth,
                json={"email": "inactive-new@example.test"})
    token = _token_from(captured, "inactive-new@example.test")
    db.expire_all()
    row = db.get(User, u.id)
    row.is_active = False
    db.commit()
    assert client.post(f"{api}/auth/email-change/confirm", json={"token": token}).status_code == 400
    db.expire_all()
    assert db.get(User, u.id).email == "inactive-owner@example.test"


def test_a_counselor_cannot_use_the_identity_endpoints(client, api, db):
    # A COUNSELOR is staff but not ADMIN; the inventory and the propose/cancel routes refuse it.
    from app.core.security import hash_password as _hp
    c = _mk_user(db, email="counselor@example.test", role="COUNSELOR", password="Counselor@123")
    from app.core.database import SessionLocal
    s = SessionLocal()
    try:
        c = s.query(User).filter(User.email == "counselor@example.test").first()
        c.password_hash = _hp("Counselor@123")
        s.commit()
    finally:
        s.close()
    tok = client.post(f"{api}/admin/auth/login",
                      json={"email": "counselor@example.test", "password": "Counselor@123"}).json().get("access_token")
    assert tok, "counselor should be able to sign in"
    h = {"Authorization": f"Bearer {tok}"}
    assert client.get(f"{api}/admin/identity/accounts", headers=h).status_code == 403


def test_proposal_email_link_is_absolute_on_public_origin(client, api, auth, captured, db):
    """The confirmation link emailed to the new mailbox must be an absolute URL on the public site
    origin, or the recipient cannot click it (Campaign 43 defect fix: a bare '/verify-email?...'
    path has no host)."""
    from app.core.config import settings

    u = _mk_user(db, email="origin-target@example.test")
    res = client.post(f"{api}/admin/identity/users/{u.id}/email-change", headers=auth,
                      json={"email": "origin-new@example.test"})
    assert res.status_code == 200, res.text
    msg = [m for m in captured if m["to"] == "origin-new@example.test"][-1]
    origin = settings.public_site_url.rstrip("/")
    assert origin.startswith("http"), origin
    assert f"{origin}/verify-email?token=" in msg["text"], msg["text"]


def test_proposal_link_origin_ignores_malicious_host_header(client, api, auth, captured, db):
    """The confirmation origin comes from validated settings, never from the request Host/forwarded
    header, so a spoofed Host cannot redirect the link to an attacker's domain."""
    from app.core.config import settings

    u = _mk_user(db, email="host-target@example.test")
    res = client.post(f"{api}/admin/identity/users/{u.id}/email-change", headers={**auth,
                      "Host": "evil.example", "X-Forwarded-Host": "evil.example"},
                      json={"email": "host-new@example.test"})
    assert res.status_code == 200, res.text
    msg = [m for m in captured if m["to"] == "host-new@example.test"][-1]
    origin = settings.public_site_url.rstrip("/")
    assert f"{origin}/verify-email?token=" in msg["text"], msg["text"]
    assert "evil.example" not in msg["text"], "Host header must not influence the link origin"


def test_proposal_reports_delivery_failure_honestly(client, api, auth, db, monkeypatch):
    """When email delivery is not configured, the proposal is recorded but the response says so
    truthfully (verification_sent=False with an actionable reason) and sends nothing."""
    sent: list = []
    monkeypatch.setattr(email_service, "configured", lambda: False)
    monkeypatch.setattr(email_service, "send", lambda *a, **k: sent.append(a))
    monkeypatch.setattr(email_service, "status",
                        lambda: {"configured": False,
                                 "reason": "Not configured: set SMTP_HOST, SMTP_USER, SMTP_PASSWORD."})
    u = _mk_user(db, email="nodeliv@example.test")
    res = client.post(f"{api}/admin/identity/users/{u.id}/email-change", headers=auth,
                      json={"email": "nodeliv-new@example.test"})
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["verification_sent"] is False
    assert body["delivery"]["sent"] is False
    assert body["delivery"]["configured"] is False
    assert body["delivery"]["reason"] and "SMTP" in body["delivery"]["reason"]
    assert sent == [], "no email must be attempted when delivery is not configured"
    # The pending row is kept so a later re-propose can resend once SMTP is fixed.
    db.expire_all()
    assert db.get(User, u.id).pending_email == "nodeliv-new@example.test"


def test_repropose_is_rate_limited(client, api, auth, captured, db):
    """A second proposal for the same account within a minute is refused (429), so re-propose
    cannot become a mail-bomb or token-churn loop."""
    u = _mk_user(db, email="ratelimit@example.test")
    r1 = client.post(f"{api}/admin/identity/users/{u.id}/email-change", headers=auth,
                     json={"email": "ratelimit-new@example.test"})
    assert r1.status_code == 200, r1.text
    r2 = client.post(f"{api}/admin/identity/users/{u.id}/email-change", headers=auth,
                     json={"email": "ratelimit-new2@example.test"})
    assert r2.status_code == 429, r2.text
