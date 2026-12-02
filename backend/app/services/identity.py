"""Verified email-identity change for staff accounts (Campaign 40).

An email address is a login identifier, so replacing one is an *identity* change, not ordinary data
entry. The previous generic admin edit set ``users.email`` directly from a request payload: no proof
that the new address belonged to the account, no pending state, and it was reachable by any staff
role. That is a silent account-takeover vector (point the login identifier at an address you control)
and, worse, it could be used to redirect the security mail of an administrator.

This module makes the change deliberate and proven:

1. An administrator proposes a new address for one account.
2. The address is normalised and validated, and rejected if it is already in use (by a live account
   or as another account's pending address).
3. A single-use, expiring token is generated and its SHA-256 *hash* stored with the proposal. The raw
   token is delivered only to the proposed mailbox (through the existing email service) and is never
   returned by an API, logged, or stored in plaintext.
4. The current ``email`` stays authoritative until the proposed mailbox presents the token.
5. Confirmation is atomic: ``email`` becomes the verified address, ``pending_*`` is cleared, the old
   address is notified, and an audit event records actor, old and new address (never the token).

No part of this changes a role, a password, MFA state or account activity, and confirmation never
creates a session - it only swaps a verified identity onto an existing account.
"""
from __future__ import annotations

import hashlib
import hmac
import re
import secrets
from datetime import datetime, timedelta, timezone
from typing import Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.crm import AuditLog, User
from app.services import email as email_service

#: How long a proposed address may be confirmed. Short enough that a leaked-but-unused token ages
#: out, long enough that an owner reading their mail on another device can still finish.
PENDING_EMAIL_TTL = timedelta(hours=24)

#: Minimum gap between two proposals for the same account. A re-propose IS the secure resend
#: (it rotates the token and re-sends), but it must not become a way for an administrator to
#: mail-bomb an address or to reset a token in a tight loop. Existing pending data is reused -
#: no new table or cache is introduced.
PENDING_EMAIL_MIN_RESEND_INTERVAL = timedelta(seconds=60)

#: A permissive but real single-address check. We do not try to be an RFC parser; we require a
#: plausible ``local@domain.tld`` with no spaces, angle brackets, commas or control characters, which
#: is what stops header/string injection through the stored address.
_EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}$")

MAX_EMAIL_LEN = 200


class EmailChangeError(Exception):
    """A refused email change. ``code`` is machine-readable; the message is user-safe."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def normalize_email(raw: Optional[str]) -> str:
    """Lower-case and trim. Case and surrounding space are not part of an address's identity."""
    return (raw or "").strip().lower()


def validate_email(raw: Optional[str]) -> str:
    """Return the normalised address, or raise ``EmailChangeError('invalid_email')``."""
    address = normalize_email(raw)
    if not address or len(address) > MAX_EMAIL_LEN or not _EMAIL_RE.match(address):
        raise EmailChangeError("invalid_email", "That is not a valid email address.")
    # Reject an address whose local part or domain contains a control char that slipped the regex.
    if any(ord(ch) < 32 or ch in "<>,;\"\\" for ch in address):
        raise EmailChangeError("invalid_email", "That is not a valid email address.")
    return address


def _token_hash(user_id: int, token: str) -> str:
    """Bind the stored hash to the account so a token from one user cannot verify another."""
    return hashlib.sha256(f"{int(user_id)}|{token}".encode("utf-8")).hexdigest()


def _new_token(user_id: int) -> str:
    """A self-describing token: ``<user_id>.<random>``. The user id is not secret; the random part is."""
    return f"{int(user_id)}.{secrets.token_urlsafe(32)}"


def _now() -> datetime:
    # Naive UTC, matching the DateTime columns (the rest of the app stores naive UTC).
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _active_email_holders(db: Session, address: str) -> list[User]:
    """Every account (other than the one being changed) that already owns or proposes this address."""
    return list(db.execute(
        select(User).where((User.email == address) | (User.pending_email == address))
    ).scalars().all())


def start_change(db: Session, *, target: User, new_email: str, actor: User,
                 base_url: Optional[str] = None) -> dict:
    """Propose ``new_email`` for ``target``. Records a pending change and sends the token.

    Never mutates ``target.email``. Idempotent per call in the sense that a second proposal replaces
    the first (and invalidates the first token, because its hash is overwritten).
    """
    address = validate_email(new_email)
    current = normalize_email(target.email)

    if address == current:
        raise EmailChangeError("unchanged", "The proposed address is already this account's email.")

    for holder in _active_email_holders(db, address):
        if holder.id != target.id:
            # Deliberately vague about which account: an admin does not need to be told, and naming
            # the other account would leak one account's identity to whoever is editing another.
            raise EmailChangeError(
                "duplicate_email",
                "That address is already in use by another account (or is already pending there).",
            )

    token = _new_token(target.id)
    now = _now()

    # Rate limit a re-propose: it is the resend path, so guard it against rapid repeats while
    # still allowing an administrator to re-issue after they have fixed email delivery.
    if (target.pending_email and target.pending_email_requested_at
            and (now - target.pending_email_requested_at) < PENDING_EMAIL_MIN_RESEND_INTERVAL):
        raise EmailChangeError(
            "rate_limited",
            "A verification request was created for this account less than a minute ago. "
            "Wait a moment before trying again.",
        )

    target.pending_email = address
    target.pending_email_token_hash = _token_hash(target.id, token)
    target.pending_email_requested_at = now
    target.pending_email_expires_at = now + PENDING_EMAIL_TTL
    target.pending_email_requested_by = getattr(actor, "email", None)

    db.add(AuditLog(actor_id=getattr(actor, "id", None), actor_email=getattr(actor, "email", None),
                    action="EMAIL_CHANGE_REQUESTED", entity_type="users", entity_id=target.id,
                    detail={"old_email": target.email, "proposed_email": address,
                            "target_role": target.role,
                            "expires_at": target.pending_email_expires_at.isoformat()}))
    db.commit()

    verification_sent = _send_verification(target_email=target.email, new_email=address,
                                            token=token, base_url=base_url)
    # Report delivery honestly and actionably. "Sent" is only ever "the mail server accepted it";
    # when delivery is off, the reason names the missing SMTP settings so an administrator knows
    # exactly what to fix - and the pending row is kept so a later re-propose can resend.
    configured = email_service.configured()
    reason = ""
    if not verification_sent:
        try:
            reason = email_service.status().get("reason") or (
                "The mail server did not accept the message.")
        except Exception:  # noqa: BLE001 - status() is best-effort and must never mask the send result
            reason = "The mail server did not accept the message."
    return {
        "status": "pending_verification",
        "pending_email": address,
        "expires_at": target.pending_email_expires_at.isoformat(),
        "verification_sent": verification_sent,
        "delivery": {"sent": verification_sent, "configured": configured, "reason": reason or None},
        "note": ("The current email stays authoritative until the new address confirms the token. "
                 "No role, password, MFA or account-status change is made by an email change."),
    }


def cancel_change(db: Session, *, target: User, actor: User) -> dict:
    """Withdraw a pending change. The account's email is untouched."""
    if not target.pending_email:
        raise EmailChangeError("no_pending", "This account has no pending email change to cancel.")
    proposed = target.pending_email
    _clear_pending(target)
    db.add(AuditLog(actor_id=getattr(actor, "id", None), actor_email=getattr(actor, "email", None),
                    action="EMAIL_CHANGE_CANCELLED", entity_type="users", entity_id=target.id,
                    detail={"cancelled_email": proposed}))
    db.commit()
    return {"status": "cancelled", "cancelled_email": proposed}


def confirm_change(db: Session, *, token: str, base_url: Optional[str] = None) -> dict:
    """Complete a pending change if ``token`` is the live token for that account's proposal.

    Single-use, expiring, and bound to the account and address it was issued for. On success the
    canonical email becomes the verified address in one transaction; the token hash is cleared so it
    cannot be replayed. No session is created.
    """
    raw = (token or "").strip()
    if not raw or "." not in raw:
        raise EmailChangeError("invalid_token", "This verification link is not valid.")
    head, _, _rest = raw.partition(".")
    if not head.isdigit():
        raise EmailChangeError("invalid_token", "This verification link is not valid.")
    user_id = int(head)

    target = db.get(User, user_id)
    if not target or not target.pending_email or not target.pending_email_token_hash:
        raise EmailChangeError("invalid_token", "This verification link is not valid or has expired.")
    if target.pending_email_expires_at and _now() > target.pending_email_expires_at:
        # Expiry is a refusal but not a silent success: leave the pending rows for the admin to
        # cancel or re-issue, but refuse the token.
        raise EmailChangeError("expired_token", "This verification link has expired. Ask an "
                                                "administrator to re-issue it.")

    expected = target.pending_email_token_hash
    supplied = _token_hash(target.id, raw)
    if not hmac.compare_digest(expected, supplied):
        raise EmailChangeError("invalid_token", "This verification link is not valid or has expired.")

    old_email = target.email
    new_email = target.pending_email
    # Re-check uniqueness at the moment of committing, not only at proposal time: between the two,
    # another account could have taken the address.
    for holder in _active_email_holders(db, normalize_email(new_email)):
        if holder.id != target.id:
            raise EmailChangeError("duplicate_email",
                                   "That address has since been taken by another account.")
    if not target.is_active:
        raise EmailChangeError("inactive", "This account is not active; the change was not applied.")

    target.email = new_email
    target.email_verified_at = _now()
    _clear_pending(target)
    db.add(AuditLog(actor_id=None, actor_email=target.email,
                    action="EMAIL_CHANGED", entity_type="users", entity_id=target.id,
                    detail={"old_email": old_email, "new_email": new_email,
                            "target_role": target.role, "verified": True}))
    db.commit()

    # Notify both mailboxes: the new one that it is now the login identity, and the old one that it
    # was replaced (so a hijack attempt is visible to the original holder).
    _notify_change(target_email=old_email, new_email=target.email)
    return {"ok": True, "email": target.email, "user_id": target.id}


def _clear_pending(target: User) -> None:
    target.pending_email = None
    target.pending_email_token_hash = None
    target.pending_email_requested_at = None
    target.pending_email_expires_at = None
    target.pending_email_requested_by = None


def identity_status(user: User) -> str:
    """A factual identity state - never a guess about whether an address is 'a placeholder'."""
    if user.pending_email:
        return "pending_verification"
    if user.email_verified_at is not None:
        return "verified"
    return "unverified"


def _send_verification(*, target_email: str, new_email: str, token: str,
                       base_url: Optional[str]) -> bool:
    """Email the token to the proposed mailbox. Returns whether delivery was accepted.

    Uses the existing SMTP service. If email is not configured, this returns False and the caller
    reports it honestly rather than pretending the owner was contacted.
    """
    if not email_service.configured():
        return False
    path = f"/verify-email?token={token}"
    link = (base_url.rstrip("/") + path) if base_url else path
    subject = "Confirm your new Scholara sign-in email"
    text = (
        f"A Scholara administrator asked to change the email for this account from {target_email} "
        f"to {new_email}.\n\nTo confirm, open this link within 24 hours:\n\n{link}\n\n"
        "If you did not expect this, ignore this message and tell the Scholara team; the current "
        "email stays in place and no change is made."
    )
    try:
        result = email_service.send(new_email, subject, text)
        return bool(getattr(result, "ok", False))
    except Exception:  # noqa: BLE001 - a mail failure must not roll back a safe pending change
        return False


def _notify_change(*, target_email: str, new_email: str) -> None:
    """Best-effort notice to old and new mailboxes after a change is verified."""
    if not email_service.configured():
        return
    for recipient, subject, body in (
        (new_email, "Your Scholara sign-in email was changed",
         "This address is now the sign-in email for your Scholara account. If this was not you, "
         "contact support immediately."),
        (target_email, "Your Scholara sign-in email was changed",
         f"The sign-in email for this account was changed to {new_email}. If this was not you, "
         f"contact support immediately."),
    ):
        try:
            email_service.send(recipient, subject, body)
        except Exception:  # noqa: BLE001
            continue


__all__ = [
    "EmailChangeError", "normalize_email", "validate_email", "start_change", "cancel_change",
    "confirm_change", "identity_status", "PENDING_EMAIL_TTL", "PENDING_EMAIL_MIN_RESEND_INTERVAL",
]
