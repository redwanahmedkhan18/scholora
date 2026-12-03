"""Gmail API outbound transport over HTTPS.

Render's Free plan blocks every outbound SMTP port: ``smtplib`` to ``smtp.gmail.com:587`` fails
with ``[Errno 101] Network is unreachable``. The Gmail API speaks only HTTPS (443), which is
allowed, so this module delivers the same messages without a paid plan or a third-party email
provider.

Flow (mirrors https://developers.google.com/gmail/api/guides/sending):

1. Exchange the stored **refresh token** for a short-lived **access token** at Google's OAuth
   token endpoint (``https://oauth2.googleapis.com/token``).
2. POST a base64url-encoded RFC-822 message to ``.../users/me/messages/send`` with that token.

Security posture:
* The refresh token, client secret and access token are **never** logged or returned; error text
  is scrubbed. Only a masked sender address and a presence flag reach the admin UI.
* A revoked/expired refresh token (``invalid_grant``) and a missing ``gmail.send`` scope are
  **permanent** failures — retrying would only burn quota and hide the real cause.
* Network errors, 5xx and explicit rate limits are **transient** (bounded retries live in
  ``app.services.email``).
* HTTPS only; no SMTP, no configurable host that could be pointed at an arbitrary service.
"""
from __future__ import annotations

import base64
import logging
from dataclasses import dataclass, field
from typing import Any, Dict, Optional

import httpx

from app.core.config import settings

log = logging.getLogger(__name__)

#: Google token endpoint + Gmail API defaults are fixed unless overridden by configuration.
DEFAULT_TOKEN_URI = "https://oauth2.googleapis.com/token"
DEFAULT_API_BASE = "https://gmail.googleapis.com/gmail/v1"

#: Gmail reasons inside a 403 that mean "slow down", not "you may not".
RATE_REASONS = frozenset({
    "rateLimitExceeded", "userRateLimitExceeded", "dailyLimitExceeded",
    "limitExceeded", "quotaExceeded",
})


class GmailError(RuntimeError):
    """Base class for every Gmail API failure."""


class GmailNotConfigured(GmailError):
    """Incomplete Gmail settings. Never retried."""


class GmailAuthError(GmailError):
    """Refresh token invalid/revoked, or credentials rejected. Permanent until fixed."""


class GmailPermissionError(GmailError):
    """The token lacks the ``gmail.send`` scope, or the API is disabled. Permanent."""


class GmailPermanentError(GmailError):
    """The message itself was refused (bad recipient, malformed MIME). Permanent."""


class GmailRateLimited(GmailError):
    """A quota / rate limit. Transient — safe to retry after a short wait."""


class GmailTransientError(GmailError):
    """Network failure or 5xx. Transient."""


@dataclass
class GmailOutcome:
    """The result of one Gmail API attempt, classified for the caller's retry decision."""

    ok: bool
    error: Optional[str] = None
    message_id: Optional[str] = None
    retryable: bool = False
    permanent: bool = False
    not_configured: bool = False
    detail: Dict[str, Any] = field(default_factory=dict)


# --------------------------------------------------------------------------- helpers
def _mask(address: Optional[str]) -> str:
    value = (address or "").strip()
    if "@" not in value:
        return "***" if value else ""
    local, _, domain = value.partition("@")
    head = local[:1] if len(local) <= 2 else f"{local[0]}***{local[-1]}"
    return f"{head}@{domain}"


def _scrub(text: Any) -> str:
    """Redact any Gmail credential that could appear in an error body or exception.

    Both the raw configured value and its whitespace-stripped form are redacted: a dashboard value
    that arrived as ``" <secret>\\n"`` is sent stripped, so either spelling can turn up in a body.
    """
    value = str(text or "")
    credentials = settings.gmail_credentials
    for secret in (settings.gmail_client_secret, settings.gmail_refresh_token,
                   credentials["client_secret"], credentials["refresh_token"]):
        if secret and secret in value:
            value = value.replace(secret, "***")
    return value[:400]


def _token_uri() -> str:
    return str(settings.gmail_token_uri or DEFAULT_TOKEN_URI).strip() or DEFAULT_TOKEN_URI


def _api_base() -> str:
    return str(settings.gmail_api_base or DEFAULT_API_BASE).strip().rstrip("/") or DEFAULT_API_BASE


def _timeout() -> float:
    try:
        return max(1.0, float(settings.gmail_timeout_seconds or 15.0))
    except (TypeError, ValueError):
        return 15.0


def missing_settings() -> list[str]:
    return list(settings.gmail_missing)


def configured() -> bool:
    return bool(settings.gmail_configured)


def status() -> Dict[str, Any]:
    """Secret-free diagnostics for the admin UI and startup log."""
    missing = missing_settings()
    return {
        "provider": "gmail_api",
        "configured": configured(),
        "missing": missing,
        "reason": (f"Not configured: set {', '.join(missing)}." if missing else ""),
        "sender": _mask(settings.gmail_sender_address) or None,
        "from_name": settings.gmail_sender_name,
        "token_uri": _token_uri(),
        "api_base": _api_base(),
        "timeout_seconds": _timeout(),
        "max_retries": int(settings.gmail_max_retries or 0),
        "transport": "https",
    }


def _classify_token_error(response: httpx.Response) -> GmailError:
    """Map a failed token-endpoint response onto a typed error (permanent unless proven otherwise)."""
    reason = ""
    try:
        body = response.json()
        reason = str(body.get("error") or "")
    except Exception:  # noqa: BLE001 - a non-JSON error body is still a failure
        body = {}
    if reason in {"invalid_grant", "invalid_client", "unauthorized_client"}:
        return GmailAuthError(
            "Google rejected the OAuth credentials (invalid_grant). The refresh token was "
            "revoked, expired, or the client id/secret is wrong. Re-run the owner consent step."
        )
    if response.status_code == 429 or response.status_code >= 500:
        return GmailTransientError(f"Token endpoint transient failure (HTTP {response.status_code}).")
    return GmailAuthError(f"Token endpoint refused the request (HTTP {response.status_code}).")


def _access_token() -> str:
    """Exchange the refresh token for a short-lived access token. Raises a typed GmailError."""
    if not configured():
        raise GmailNotConfigured(
            f"Gmail API is not configured: set {', '.join(missing_settings())}.")
    # Stripped, not raw: a trailing newline pasted into the hosting dashboard is invisible and
    # otherwise becomes an ``invalid_client`` reported as "your refresh token was revoked".
    credentials = settings.gmail_credentials
    data = {
        "client_id": credentials["client_id"],
        "client_secret": credentials["client_secret"],
        "refresh_token": credentials["refresh_token"],
        "grant_type": "refresh_token",
    }
    try:
        response = httpx.post(_token_uri(), data=data, timeout=_timeout())
    except httpx.HTTPError as exc:
        raise GmailTransientError(_scrub(f"Could not reach the token endpoint: {exc}")) from exc
    if response.status_code != 200:
        raise _classify_token_error(response)
    try:
        token = str((response.json() or {}).get("access_token") or "")
    except Exception as exc:  # noqa: BLE001
        raise GmailTransientError(_scrub(f"Token response was not JSON: {exc}")) from exc
    if not token:
        raise GmailAuthError("The token endpoint returned no access token.")
    return token


def _gmail_error_reason(response: httpx.Response) -> str:
    try:
        body = response.json()
        err = body.get("error") or {}
        if isinstance(err, dict):
            errors = err.get("errors") or []
            if errors and isinstance(errors, list):
                return str(errors[0].get("reason") or "")
            return str(err.get("status") or "")
        return str(err or "")
    except Exception:  # noqa: BLE001
        return ""


def _classify_send_error(response: httpx.Response) -> GmailError:
    code = response.status_code
    reason = _gmail_error_reason(response)
    if code == 401:
        return GmailAuthError("Gmail rejected the access token (HTTP 401).")
    if code == 403:
        if reason in RATE_REASONS:
            return GmailRateLimited(f"Gmail rate limit reached ({reason}).")
        return GmailPermissionError(
            f"Gmail refused the send (HTTP 403, {reason or 'permission'}). The OAuth token may lack "
            "the https://www.googleapis.com/auth/gmail.send scope, or the Gmail API is disabled.")
    if code == 429:
        return GmailRateLimited("Gmail rate limit reached (HTTP 429).")
    if code >= 500:
        return GmailTransientError(f"Gmail API transient failure (HTTP {code}).")
    if 400 <= code < 500:
        return GmailPermanentError(
            f"Gmail refused the message (HTTP {code}, {reason or 'invalid request'}).")
    return GmailPermanentError(f"Unexpected Gmail API response (HTTP {code}).")


def _encode_raw(mime_bytes: bytes) -> str:
    """base64url without padding, as the Gmail API requires for the ``raw`` field."""
    return base64.urlsafe_b64encode(mime_bytes).decode("ascii").rstrip("=")


# --------------------------------------------------------------------------- public API (one attempt)
def send(*, to: str, mime_bytes: bytes) -> GmailOutcome:
    """Perform ONE send attempt. Retries are the caller's responsibility (``email.send``)."""
    try:
        token = _access_token()
    except GmailNotConfigured as exc:
        return GmailOutcome(ok=False, error=_scrub(exc), not_configured=True)
    except (GmailAuthError, GmailPermissionError) as exc:
        return GmailOutcome(ok=False, error=_scrub(exc), permanent=True)
    except GmailError as exc:
        return GmailOutcome(ok=False, error=_scrub(exc), retryable=True)

    payload = {"raw": _encode_raw(mime_bytes)}
    url = f"{_api_base()}/users/me/messages/send"
    try:
        response = httpx.post(
            url,
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
            json=payload,
            timeout=_timeout(),
        )
    except httpx.HTTPError as exc:
        return GmailOutcome(ok=False, error=_scrub(f"Could not reach the Gmail API: {exc}"),
                            retryable=True)

    if response.status_code in (200, 202):
        message_id = None
        try:
            message_id = (response.json() or {}).get("id")
        except Exception:  # noqa: BLE001
            message_id = None
        return GmailOutcome(ok=True, message_id=message_id, detail={"to": _mask(to)})

    error = _classify_send_error(response)
    retryable = isinstance(error, (GmailRateLimited, GmailTransientError))
    return GmailOutcome(ok=False, error=_scrub(error), retryable=retryable,
                        permanent=not retryable)


def verify() -> GmailOutcome:
    """Prove credentials + scope WITHOUT sending (admin connection test).

    Exchanges the refresh token, then reads ``users/me/profile`` — a read that requires a valid
    token and an enabled Gmail API, but composes and sends no message.
    """
    try:
        token = _access_token()
    except GmailNotConfigured as exc:
        return GmailOutcome(ok=False, error=_scrub(exc), not_configured=True)
    except (GmailAuthError, GmailPermissionError) as exc:
        return GmailOutcome(ok=False, error=_scrub(exc), permanent=True)
    except GmailError as exc:
        return GmailOutcome(ok=False, error=_scrub(exc), retryable=True)

    url = f"{_api_base()}/users/me/profile"
    try:
        response = httpx.get(url, headers={"Authorization": f"Bearer {token}"}, timeout=_timeout())
    except httpx.HTTPError as exc:
        return GmailOutcome(ok=False, error=_scrub(f"Could not reach the Gmail API: {exc}"),
                            retryable=True)
    if response.status_code == 200:
        address = ""
        try:
            address = str((response.json() or {}).get("emailAddress") or "")
        except Exception:  # noqa: BLE001
            address = ""
        return GmailOutcome(ok=True, detail={
            "message": "Authenticated to the Gmail API; no email was sent.",
            "sender": _mask(address) or _mask(settings.gmail_sender_address),
        })
    error = _classify_send_error(response)
    retryable = isinstance(error, (GmailRateLimited, GmailTransientError))
    return GmailOutcome(ok=False, error=_scrub(error), retryable=retryable,
                        permanent=not retryable)
