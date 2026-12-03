"""Campaign 45 — Gmail API (HTTPS) email transport and provider selection.

No real Google credentials and no real email: the token endpoint and the Gmail API are replaced by
in-memory fakes. These tests pin the contract that lets Scholara send mail on Render Free, where
outbound SMTP is blocked.
"""
from __future__ import annotations

import base64
import json

import pytest
from app.core.config import settings
from app.services import email as email_service
from app.services import email_gmail


# --------------------------------------------------------------------------- fakes / fixtures
class _Resp:
    def __init__(self, status_code: int, payload):
        self.status_code = status_code
        self._payload = payload

    def json(self):
        if isinstance(self._payload, Exception):
            raise self._payload
        return self._payload


@pytest.fixture()
def gmail_on(monkeypatch):
    """Provider = gmail_api with a complete, syntactically valid (fake) configuration."""
    for name, value in {
        "email_provider": "gmail_api",
        "gmail_client_id": "client-id-123",
        "gmail_client_secret": "client-secret-XYZ",
        "gmail_refresh_token": "refresh-token-ABC",
        "gmail_sender_email": "scholara.notify@gmail.com",
        "gmail_from_name": "Scholara",
        "gmail_timeout_seconds": 5.0,
        "gmail_max_retries": 2,
    }.items():
        monkeypatch.setattr(settings, name, value)
    monkeypatch.setattr(email_service, "RETRY_BACKOFF_SECONDS", (0.0, 0.0))
    return settings


def _token_ok(monkeypatch):
    def _post(url, *a, **k):
        assert url.endswith("/token") or "oauth2" in url
        assert k.get("data", {}).get("grant_type") == "refresh_token"
        return _Resp(200, {"access_token": "ya29.token", "expires_in": 3600,
                           "token_type": "Bearer"})
    monkeypatch.setattr(email_gmail.httpx, "post", _post)


def _send_sequence(monkeypatch, responses):
    """Patch _access_token to succeed and httpx.post (send) to walk `responses` in order."""
    monkeypatch.setattr(email_gmail, "_access_token", lambda: "ya29.token")
    seen = {"n": 0, "auth": []}

    def _post(url, *a, **k):
        assert "messages/send" in url
        seen["auth"].append(k.get("headers", {}).get("Authorization"))
        idx = min(seen["n"], len(responses) - 1)
        seen["n"] += 1
        return responses[idx]
    monkeypatch.setattr(email_gmail.httpx, "post", _post)
    return seen


def _mime_from_raw(raw_b64: str) -> str:
    padded = raw_b64 + "=" * (-len(raw_b64) % 4)
    return base64.urlsafe_b64decode(padded).decode("utf-8", "replace")


# --------------------------------------------------------------------------- provider selection
def test_default_provider_is_smtp(monkeypatch):
    monkeypatch.setattr(settings, "email_provider", "smtp")
    assert email_service.provider() == "smtp"
    assert email_service.status()["provider"] == "smtp"


def test_gmail_provider_selected_and_status_reports_no_secrets(gmail_on):
    assert email_service.provider() == "gmail_api"
    st = email_service.status()
    assert st["provider"] == "gmail_api" and st["transport"] == "https"
    blob = json.dumps(st)
    for secret in ("client-secret-XYZ", "refresh-token-ABC", "ya29"):
        assert secret not in blob


def test_gmail_not_configured_fails_closed_and_sends_nothing(gmail_on, monkeypatch):
    monkeypatch.setattr(settings, "gmail_refresh_token", "")  # incomplete
    called = {"n": 0}
    monkeypatch.setattr(email_gmail.httpx, "post", lambda *a, **k: called.__setitem__("n", 1))
    assert email_service.configured() is False
    res = email_service.send("someone@example.test", "Hi", "body")
    assert res.ok is False and res.detail.get("skipped") is True
    assert called["n"] == 0, "no HTTP call may be made when the provider is unconfigured"
    assert "GMAIL_REFRESH_TOKEN" in email_service.status()["missing"]


# --------------------------------------------------------------------------- happy path
def test_gmail_send_accepted(gmail_on, monkeypatch):
    seen = _send_sequence(monkeypatch, [_Resp(200, {"id": "msg_123", "threadId": "t1"})])
    res = email_service.send("owner@example.test", "Verify your email", "click here")
    assert res.ok is True and res.attempts == 1
    assert res.message_id == "msg_123"
    assert seen["auth"][0] == "Bearer ya29.token"


def test_gmail_raw_is_valid_mime_with_sender_and_unicode(gmail_on, monkeypatch):
    captured = {}
    monkeypatch.setattr(email_gmail, "_access_token", lambda: "ya29.token")

    def _post(url, *a, **k):
        captured["payload"] = k.get("json")
        return _Resp(200, {"id": "m1"})
    monkeypatch.setattr(email_gmail.httpx, "post", _post)
    email_service.send("owner@example.test", "Konfirmasi surel — Scholara", "plain body")
    mime = _mime_from_raw(captured["payload"]["raw"])
    assert "To: owner@example.test" in mime
    assert "scholara.notify@gmail.com" in mime            # From is the configured Gmail sender
    assert "plain body" in mime
    # base64url without '=' padding, as the Gmail API expects
    assert "=" not in captured["payload"]["raw"]


def test_html_alternative_present_when_given(gmail_on, monkeypatch):
    captured = {}
    monkeypatch.setattr(email_gmail, "_access_token", lambda: "ya29.token")

    def _post(url, *a, **k):
        captured["payload"] = k.get("json")
        return _Resp(200, {"id": "m2"})
    monkeypatch.setattr(email_gmail.httpx, "post", _post)
    email_service.send("owner@example.test", "Sub", "text part", "<p>html part</p>")
    mime = _mime_from_raw(captured["payload"]["raw"])
    assert "text part" in mime and "html part" in mime


# --------------------------------------------------------------------------- token + error classes
def test_invalid_grant_is_permanent_and_not_retried(gmail_on, monkeypatch):
    calls = {"n": 0}

    def _post(url, *a, **k):
        calls["n"] += 1
        return _Resp(400, {"error": "invalid_grant", "error_description": "Bad Request"})
    monkeypatch.setattr(email_gmail.httpx, "post", _post)
    res = email_service.send("owner@example.test", "S", "b")
    assert res.ok is False
    assert res.attempts == 1 and res.detail.get("permanent") is True
    assert calls["n"] == 1, "a revoked refresh token must not be retried"


def test_insufficient_scope_403_is_permanent(gmail_on, monkeypatch):
    _send_sequence(monkeypatch, [_Resp(403, {"error": {"errors": [{"reason": "insufficientPermissions"}]}})])
    res = email_service.send("owner@example.test", "S", "b")
    assert res.ok is False and res.attempts == 1 and res.detail.get("permanent") is True
    assert "gmail.send" in (res.error or "")


def test_rate_limit_then_success_retries(gmail_on, monkeypatch):
    _send_sequence(monkeypatch, [
        _Resp(403, {"error": {"errors": [{"reason": "rateLimitExceeded"}]}}),
        _Resp(200, {"id": "after-retry"}),
    ])
    res = email_service.send("owner@example.test", "S", "b")
    assert res.ok is True and res.attempts == 2 and res.message_id == "after-retry"


def test_transient_5xx_exhausts_then_fails(gmail_on, monkeypatch):
    _send_sequence(monkeypatch, [_Resp(503, {})])
    res = email_service.send("owner@example.test", "S", "b")
    assert res.ok is False and res.detail.get("exhausted") is True and res.attempts >= 2


def test_invalid_recipient_400_is_permanent(gmail_on, monkeypatch):
    _send_sequence(monkeypatch, [_Resp(400, {"error": {"errors": [{"reason": "invalidArgument"}]}})])
    res = email_service.send("owner@example.test", "S", "b")
    assert res.ok is False and res.detail.get("permanent") is True


def test_error_text_never_contains_secrets(gmail_on, monkeypatch):
    # An error body that echoes the credentials must be scrubbed before it reaches the caller.
    _send_sequence(monkeypatch, [_Resp(400, {"error": {"message": "bad client-secret-XYZ refresh-token-ABC",
                                                       "errors": [{"reason": "invalidArgument"}]}})])
    res = email_service.send("owner@example.test", "S", "b")
    blob = json.dumps(res.as_dict())
    assert "client-secret-XYZ" not in blob and "refresh-token-ABC" not in blob


# --------------------------------------------------------------------------- no-send verify
def test_verify_uses_profile_and_sends_nothing(gmail_on, monkeypatch):
    monkeypatch.setattr(email_gmail, "_access_token", lambda: "ya29.token")
    paths = {"get": 0}
    monkeypatch.setattr(email_gmail.httpx, "post",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("verify must not POST")))

    def _get(url, *a, **k):
        paths["get"] += 1
        assert url.endswith("/users/me/profile")
        return _Resp(200, {"emailAddress": "scholara.notify@gmail.com"})
    monkeypatch.setattr(email_gmail.httpx, "get", _get)
    res = email_service.verify_connection()
    assert res.ok is True and paths["get"] == 1


def test_verify_reports_invalid_grant(gmail_on, monkeypatch):
    monkeypatch.setattr(email_gmail.httpx, "post",
                        lambda *a, **k: _Resp(400, {"error": "invalid_grant"}))
    res = email_service.verify_connection()
    assert res.ok is False and "invalid_grant" in (res.error or "")


# --------------------------------------------------------------------------- identity workflow intact
def test_email_change_proposal_routes_through_gmail_transport(client, api, auth, gmail_on, db, monkeypatch):
    """The verified email-change workflow is unchanged; only the transport behind send() differs."""
    from app.core.security import hash_password
    from app.models.crm import User

    cap = {}

    def _fake_send(*, to, mime_bytes):
        cap["to"] = to
        cap["mime"] = mime_bytes.decode("utf-8", "replace")
        return email_gmail.GmailOutcome(ok=True, message_id="id-1")
    monkeypatch.setattr(email_gmail, "send", _fake_send)

    u = User(email="gmail-target@example.test", full_name="T", role="DATA_MANAGER",
             password_hash=hash_password("Data@12345"), is_active=True)
    db.add(u)
    db.commit()
    db.refresh(u)
    res = client.post(f"{api}/admin/identity/users/{u.id}/email-change", headers=auth,
                      json={"email": "gmail-new@example.test"})
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["verification_sent"] is True
    assert body["delivery"]["configured"] is True and body["delivery"]["sent"] is True
    assert cap["to"] == "gmail-new@example.test"
    assert "/verify-email?token=" in cap["mime"]
    # Email is still authoritative until confirmation (unchanged security semantics).
    db.expire_all()
    assert db.get(User, u.id).email == "gmail-target@example.test"
