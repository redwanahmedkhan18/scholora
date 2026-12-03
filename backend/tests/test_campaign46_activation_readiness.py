"""Campaign 46 — activation-readiness regressions found while preparing the Gmail API release.

Campaign 45's own module (`test_campaign45_gmail_transport.py`) is left byte-identical: the fixes
below are pinned here instead, so "the transport still behaves as audited" and "the readiness gaps
are closed" stay separately visible.

Levels of evidence in this file: everything is mocked - no socket is opened, no token endpoint is
contacted and no email is sent. Live OAuth exchange and real delivery remain owner-dependent.
"""
from __future__ import annotations

import logging

import pytest
from app.core.config import Settings, settings
from app.main import log_email_configuration
from app.services import email as email_service
from app.services import email_gmail


class _Resp:
    def __init__(self, status_code: int, payload):
        self.status_code = status_code
        self._payload = payload

    def json(self):
        return self._payload


@pytest.fixture()
def gmail_on(monkeypatch):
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


# ------------------------------------------------------------------ pasted whitespace in secrets


def test_pasted_trailing_newline_does_not_break_the_token_request(gmail_on, monkeypatch):
    """A refresh token pasted into a dashboard arrives with a newline; it must still authenticate.

    Before the fix the value was sent verbatim, Google answered ``invalid_grant`` and the operator
    was told their refresh token had been revoked - the most expensive possible misdiagnosis,
    because the remedy is to rotate healthy credentials.

    Asserted through ``send()`` (POST only) so this test can never reach the network: an earlier
    draft used ``verify()``, whose ``users/me/profile`` GET is a *different* method and escaped the
    ``httpx.post`` patch, producing one real unauthenticated request with a fake bearer token.
    """
    monkeypatch.setattr(settings, "gmail_client_id", " client-id-123\n")
    monkeypatch.setattr(settings, "gmail_client_secret", "client-secret-XYZ \n")
    monkeypatch.setattr(settings, "gmail_refresh_token", "  refresh-token-ABC\n")
    captured = {}

    def _post(url, *a, **k):
        if "token" in url:
            captured.update(k.get("data") or {})
            return _Resp(200, {"access_token": "ya29.token"})
        assert "messages/send" in url
        return _Resp(200, {"id": "m1"})
    monkeypatch.setattr(email_gmail.httpx, "post", _post)
    monkeypatch.setattr(email_gmail.httpx, "get",
                        lambda *a, **k: (_ for _ in ()).throw(
                            AssertionError("this test must not perform any GET")))

    res = email_service.send("owner@example.test", "S", "b")

    assert res.ok is True
    assert captured["client_id"] == "client-id-123"
    assert captured["client_secret"] == "client-secret-XYZ"
    assert captured["refresh_token"] == "refresh-token-ABC"
    assert captured["grant_type"] == "refresh_token"


def test_scrub_redacts_the_stripped_credential_too(gmail_on, monkeypatch):
    """The value that is *sent* is the stripped one, so that is also the shape that can leak."""
    monkeypatch.setattr(settings, "gmail_refresh_token", "  refresh-token-ABC\n")
    scrubbed = email_gmail._scrub("Google said: refresh-token-ABC is invalid")

    assert "refresh-token-ABC" not in scrubbed
    assert "***" in scrubbed


# ------------------------------------------------------------------ boot-time tolerance


def test_malformed_numeric_gmail_env_degrades_email_instead_of_crashing_boot(monkeypatch):
    """A dashboard typo must not take the whole API down at import time.

    ``config.py`` states this rule for ``SMTP_PORT``; the Gmail numbers previously raised a
    pydantic ``ValidationError`` while ``Settings`` was being constructed, i.e. the service could
    not start at all because one optional mail setting was unparseable.
    """
    monkeypatch.setenv("GMAIL_TIMEOUT_SECONDS", "15s")
    monkeypatch.setenv("GMAIL_MAX_RETRIES", "two")

    built = Settings(_env_file=None)

    assert built.gmail_timeout_seconds == 15.0
    assert built.gmail_max_retries == 2
    assert built.email_provider_active == "smtp"


def test_blank_numeric_gmail_env_falls_back_to_the_documented_defaults(monkeypatch):
    monkeypatch.setenv("GMAIL_TIMEOUT_SECONDS", "")
    monkeypatch.setenv("GMAIL_MAX_RETRIES", " ")

    built = Settings(_env_file=None)

    assert built.gmail_timeout_seconds == 15.0
    assert built.gmail_max_retries == 2


# ------------------------------------------------------------------ unrecognised provider


def test_unrecognised_provider_still_selects_smtp_but_says_so(gmail_on, monkeypatch):
    """The transport choice stays fail-closed to smtp; the silence is what changes.

    On Render Free a typo routed mail to a blocked SMTP port and the only symptom was a failed
    verification email much later. The warning must not echo the value: an operator who pasted a
    secret into the wrong variable must not have it copied into a log or an API response.
    """
    monkeypatch.setattr(settings, "email_provider", "GMAIL")
    st = email_service.status()

    assert email_service.provider() == "smtp"
    assert st["provider"] == "smtp"
    assert st["provider_warning"]
    assert "GMAIL" not in st["provider_warning"]
    assert "gmail_api" in st["provider_warning"]


def test_recognised_provider_has_no_warning(gmail_on):
    assert settings.email_provider_warning == ""
    assert email_service.status()["provider_warning"] == ""


def test_unset_provider_is_not_a_warning(monkeypatch):
    monkeypatch.setattr(settings, "email_provider", "")
    assert email_service.provider() == "smtp"
    assert settings.email_provider_warning == ""


# ------------------------------------------------------------------ startup log


def test_startup_log_names_the_https_transport_and_not_host_none(gmail_on, caplog):
    with caplog.at_level(logging.INFO, logger="app.main"):
        log_email_configuration(email_service.status())

    text = "\n".join(record.getMessage() for record in caplog.records)
    assert "transport=https" in text
    assert "https://gmail.googleapis.com/gmail/v1" in text
    assert "host=None" not in text
    assert "client-secret-XYZ" not in text and "refresh-token-ABC" not in text


def test_startup_log_surfaces_the_provider_warning(monkeypatch, caplog):
    from smtp_fake import configure
    configure(monkeypatch)
    monkeypatch.setattr(settings, "email_provider", "gmail-api")

    with caplog.at_level(logging.WARNING, logger="app.main"):
        log_email_configuration(email_service.status())

    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any("unrecognised value" in message for message in warnings)


# ------------------------------------------------------------------ kill switch contract


def test_smtp_enabled_is_not_a_kill_switch_for_the_gmail_transport(gmail_on, monkeypatch):
    """Pinned because the runbook depends on it: SMTP_ENABLED=false does NOT stop Gmail mail.

    Rolling email off while `EMAIL_PROVIDER=gmail_api` means switching the provider (or clearing
    the credentials), not flipping the SMTP flag. This test exists so the operational contract
    cannot drift silently in either direction.
    """
    monkeypatch.setattr(settings, "smtp_enabled", False)
    st = email_service.status()

    assert st["provider"] == "gmail_api"
    assert st["configured"] is True and st["enabled"] is True
