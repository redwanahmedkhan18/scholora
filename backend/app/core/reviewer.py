"""Who may decide a verification claim — one policy, enforced everywhere.

Campaign 26 found the gap this module closes: approval endpoints were gated on *role* alone, and the
only `DATA_MANAGER` account was a seeded demonstration user whose password ships in this repository
(``Data@12345``). A role check that accepts a published password is not an authorization check: anyone
who can read the source can approve a claim that students will then be shown as verified fact.

Three conditions are required, and each of them closes a different hole:

1. **Role.** The account must hold at least ``DATA_MANAGER``. Enforced by ``require_role`` so the
   ranking stays in one place.
2. **A second factor that is enrolled.** Not "MFA is configured for this role" (a deployment setting
   can be wrong) but "this account has a confirmed TOTP secret right now". A session minted before an
   operator switched MFA off would otherwise keep approving claims until it expired.
3. **A credential that is not published.** The account's stored password is compared against the list
   of passwords that ship with the source. A match means the account cannot decide anything, whatever
   its role, because its secret is public. The comparison is made against the *hash*, so it works for
   accounts seeded long ago and for any future provider that changes the stored format.

A refusal is recorded (``REVIEW_AUTHORITY_REFUSED``) with the reason code but never with the password,
the hash or the token, so an operator can see attempted approvals without the log becoming a secret.
"""
from __future__ import annotations

import logging
from typing import Optional

from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.security import verify_password

log = logging.getLogger(__name__)

#: Reason codes. Machine-readable, safe to return to the caller, safe to log.
ROLE_INSUFFICIENT = "role_insufficient"
MFA_NOT_ENROLLED = "mfa_not_enrolled"
PUBLISHED_CREDENTIAL = "published_credential"
ACCOUNT_INACTIVE = "account_inactive"

MESSAGES = {
    ROLE_INSUFFICIENT: "This action requires the DATA_MANAGER role or above.",
    MFA_NOT_ENROLLED: ("Multi-factor authentication must be enrolled on this account before it can "
                       "decide a verification claim."),
    PUBLISHED_CREDENTIAL: ("This account's password is published in the repository, so its identity "
                           "cannot authorise a verification decision. An operator must set a new "
                           "password for this account."),
    ACCOUNT_INACTIVE: "This account is not active.",
}

#: Roles that may decide a claim, most privileged first. Mirrors ``ROLE_HIERARCHY`` without
#: importing it, because a role added to one and not the other must not silently gain approval.
REVIEWER_ROLES = ("ADMIN", "DATA_MANAGER")

#: Environments where a published demo password is an acceptable credential. Anywhere else the login
#: refuses it, so a deployment that mis-sets ENVIRONMENT still cannot be entered with a public secret.
DEMO_CREDENTIAL_ENVIRONMENTS = frozenset({"development", "dev", "test", "testing", "local", "ci"})

_CACHE: dict[tuple[int, str], bool] = {}


def environment_is_demo_safe() -> bool:
    return (settings.environment or "").strip().lower() in DEMO_CREDENTIAL_ENVIRONMENTS


def uses_published_password(user, *, cache: bool = True) -> bool:
    """Whether this account's stored password is one of the published demo passwords.

    ``verify_password`` is a pbkdf2 check (cheap) and short-circuits on the first match. The result is
    cached per (account, hash) so a queue of seven decisions does not re-verify seven times, and a
    password change invalidates the cache because the hash changes.
    """
    published = settings.published_password_list
    if not published:
        return False
    stored = getattr(user, "password_hash", None)
    if not stored:
        return False
    key = (int(user.id), str(stored))
    if cache and key in _CACHE:
        return _CACHE[key]
    matched = False
    for candidate in published:
        try:
            if verify_password(candidate, stored):
                matched = True
                break
        except Exception:                              # noqa: BLE001 - a bad hash is not a match
            continue
    if cache:
        _CACHE[key] = matched
        if len(_CACHE) > 512:                          # bounded: never grows without limit
            _CACHE.clear()
            _CACHE[key] = matched
    return matched


def refusal_reason(user) -> Optional[str]:
    """Why this account may not decide a claim, or ``None`` when it may."""
    if not getattr(user, "is_active", True):
        return ACCOUNT_INACTIVE
    if getattr(user, "role", None) not in REVIEWER_ROLES and not _role_above_data_manager(user):
        return ROLE_INSUFFICIENT
    if not getattr(user, "mfa_confirmed_at", None):
        return MFA_NOT_ENROLLED
    if uses_published_password(user):
        return PUBLISHED_CREDENTIAL
    return None


def _role_above_data_manager(user) -> bool:
    from app.core.deps import ROLE_HIERARCHY

    return (ROLE_HIERARCHY.get(getattr(user, "role", ""), 0)
            >= ROLE_HIERARCHY.get("DATA_MANAGER", 60))


def record_refusal(db: Session, user, reason: str, *, action: str,
                   entity_type: Optional[str], entity_id: Optional[int],
                   field: Optional[str] = None) -> None:
    """Write the refusal to the audit log, without any secret.

    Best effort: an audit failure must not turn a clean 403 into a 500, so a broken audit table does
    not become an outage - but it is logged so the failure is visible.
    """
    from app.models.crm import AuditLog

    try:
        db.add(AuditLog(
            actor_id=getattr(user, "id", None), actor_email=getattr(user, "email", None),
            action="REVIEW_AUTHORITY_REFUSED", entity_type=entity_type, entity_id=entity_id,
            detail={"reason": reason, "attempted_action": action, "field": field,
                    "role": getattr(user, "role", None),
                    "mfa_enrolled": bool(getattr(user, "mfa_confirmed_at", None))}))
        db.commit()
    except Exception:                                  # noqa: BLE001
        db.rollback()
        log.warning("could not record a refusal of review authority (reason=%s)", reason)
