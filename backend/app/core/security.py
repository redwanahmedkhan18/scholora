"""Password hashing + JWT issuing/validation."""
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any, Optional

import jwt
from passlib.context import CryptContext

if TYPE_CHECKING:  # type-only: ``jwt.types.Options`` ships from PyJWT 2.11, but requirements allow
    # PyJWT>=2.9, and this name is used only as an annotation. Importing it at runtime made the whole
    # module fail to import on 2.9-2.10 (a boot failure) for no behavioural gain. Under TYPE_CHECKING
    # the checker still sees the real TypedDict while the runtime has no such dependency.
    from jwt.types import Options

from app.core.config import settings

pwd_context = CryptContext(schemes=["pbkdf2_sha256"], deprecated="auto")

#: The one algorithm this application signs and verifies. It is a module constant, not a value
#: read from the token header and not a negotiated choice: HS256 is the only accepted algorithm
#: and ``alg=none`` / any asymmetric or unexpected symmetric algorithm is refused. Verification
#: passes this literal to PyJWT, so the header can never select the verifier.
ALGORITHM = "HS256"

#: Every accepted authentication token must carry a valid ``exp``. Without this a token minted
#: from a leaked signing key would be a *perpetual* credential; requiring ``exp`` means the
#: verifier itself refuses a token that has no expiry, rather than only the issuance path setting
#: one. ``require`` makes a missing claim a hard error, and PyJWT type-checks it (a string, null or
#: non-numeric ``exp`` is a decode error, not a pass).
_JWT_OPTIONS: "Options" = {
    "require": ["exp"],
    "verify_signature": True,
    "verify_exp": True,
}


def hash_password(raw: str) -> str:
    return pwd_context.hash(raw)


def verify_password(raw: str, hashed: str) -> bool:
    try:
        return pwd_context.verify(raw, hashed)
    except Exception:
        return False


def create_access_token(subject: str, role: str, extra: Optional[dict[str, Any]] = None) -> str:
    expire = datetime.now(timezone.utc) + timedelta(minutes=settings.access_token_expire_minutes)
    payload: dict[str, Any] = {"sub": subject, "role": role, "exp": expire, "iat": datetime.now(timezone.utc)}
    if extra:
        payload.update(extra)
    # Signed with the pinned algorithm, never ``settings.algorithm``: a deployment that set a
    # different value is refused at startup, so creation and verification can never disagree.
    return jwt.encode(payload, settings.secret_key, algorithm=ALGORITHM)


def decode_token(token: str) -> dict[str, Any]:
    """Verify a token: HS256 only, valid signature, and a mandatory, well-typed ``exp``.

    Two checks are stacked deliberately:

    * PyJWT verifies the signature against the pinned HS256 algorithm and enforces ``exp``
      (missing / expired / wrong-type are decode errors).
    * PyJWT's own ``_validate_exp`` does ``int(payload["exp"])``, which means a *numeric string*
      such as ``"9999999999"`` would be accepted as if it were a number. A claim that arrives as
      the wrong JSON type is malformed, so after PyJWT succeeds we require ``exp`` to be a real
      number (and not a bool, which Python treats as an int). This is stricter than the library
      default and closes the coercion gap.

    The caller turns any failure here into a 401 - the exception never reaches the response.
    """
    payload = jwt.decode(
        token,
        settings.secret_key,
        algorithms=[ALGORITHM],
        options=_JWT_OPTIONS,
    )
    exp = payload.get("exp")
    if isinstance(exp, bool) or not isinstance(exp, (int, float)):
        raise jwt.InvalidTokenError("Expiration Time claim (exp) must be a number.")
    return payload
