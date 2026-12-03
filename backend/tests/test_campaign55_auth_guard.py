"""Campaign 55 — authentication guard remediation regression tests (G1–G4).

These lock in the three fixes Campaign 54 identified as exploitable:

* the production deployment guard must refuse the *published placeholder family* (the value
  this repository actually shipped in ``backend/.env.example``), not only an exact-match list;
* every accepted authentication JWT must carry a valid ``exp`` - a token with no expiry is a
  perpetual credential once the signing key leaks;
* JWT verification is pinned to HS256, so ``alg=none`` and unexpected algorithms are refused
  regardless of what the token header claims.

Values used here are synthetic. ``settings.secret_key`` is conftest's
``test-secret-key-not-for-production``; the published placeholder is asserted against because it
is already public in the repository's own history (it is not a secret).

The config tests call the real ``settings.validate_deployment`` exactly as startup does; the JWT
tests drive the real ``decode_token``/``create_access_token``; the authorization tests go through
the real HTTP stack via the ``client`` fixture.
"""
from __future__ import annotations

import secrets
from datetime import datetime, timedelta, timezone

import jwt
import pytest
from app.core.config import Settings, settings
from app.core.security import ALGORITHM, create_access_token, decode_token

# The exact value that was committed in backend/.env.example and that production has always used.
# It is public; asserting on it is safe and is precisely the bypass under test.
SHIPPED_PLACEHOLDER = "change-me-in-production-please-use-openssl-rand-hex-32"


def _settings(**overrides) -> Settings:
    """A complete production configuration, then the given overrides, on a fresh Settings."""
    values = {
        "environment": "production",
        "app_env": "",
        "allowed_origins": "",
        "cors_origins": "https://scholara.com.bd",
        "public_site_url": "https://scholara.com.bd",
        "secret_key": secrets.token_hex(32),
        "assistant_session_secret": secrets.token_hex(32),
        "internal_api_token": "i" + secrets.token_hex(20),
        "algorithm": "HS256",
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)


# --------------------------------------------------------------------------- G1
# Deployment placeholder rejection - posture-based, not exact-match.
def test_g1_the_shipped_placeholder_is_refused_in_production():
    with pytest.raises(RuntimeError, match="SECRET_KEY"):
        _settings(secret_key=SHIPPED_PLACEHOLDER).validate_deployment()


@pytest.mark.parametrize("candidate", [
    SHIPPED_PLACEHOLDER,
    "change-me-in-production-please-rotate-this-value",
    "CHANGE-ME-IN-PRODUCTION-PLEASE-USE-OPENSSL-RAND-HEX-32",   # case must not matter
    "changed_me_but_still_a_placeholder_please_use_a_real_one",  # near-miss family
    "example-secret-not-a-real-one-but-long-enough-to-pass-len",
])
def test_g1_placeholder_family_is_refused_by_posture(candidate):
    """A placeholder is refused by its *shape*, not by exact membership in a fixed list."""
    with pytest.raises(RuntimeError, match="SECRET_KEY"):
        _settings(secret_key=candidate).validate_deployment()


def test_g1_the_exception_does_not_leak_the_value():
    """The refusal must name the variable only - never echo the secret it rejected."""
    secret = "please-use-openssl-rand-hex-but-make-it-this-particular-string"
    with pytest.raises(RuntimeError) as excinfo:
        _settings(secret_key=secret).validate_deployment()
    message = str(excinfo.value)
    assert secret not in message
    assert "SECRET_KEY" in message


def test_g1_the_shipped_placeholder_session_secret_is_refused():
    with pytest.raises(RuntimeError, match="ASSISTANT_SESSION_SECRET"):
        _settings(assistant_session_secret=SHIPPED_PLACEHOLDER).validate_deployment()


def test_g1_a_strong_random_key_is_accepted():
    """A genuine 64-hex secret must pass - the guard must not reject real secrets."""
    _settings().validate_deployment()


# --------------------------------------------------------------------------- G2
# Missing JWT expiration.
def test_g2_a_correctly_signed_token_without_exp_is_rejected():
    """A valid HS256 token that carries no `exp` must not authenticate."""
    token = jwt.encode({"sub": "1", "role": "ADMIN"}, settings.secret_key, algorithm=ALGORITHM)
    with pytest.raises(jwt.MissingRequiredClaimError):
        decode_token(token)


@pytest.mark.parametrize("bad_exp", ["not-a-number", "9999999999", None, True, [], {"a": 1}])
def test_g2_a_malformed_exp_claim_is_rejected(bad_exp):
    """A non-numeric / null / wrong-typed `exp` is a decode error, not a pass.

    Includes the numeric-string case (`"9999999999"`): PyJWT coerces it with ``int()``, so
    without an explicit type check a wrong-typed claim would be accepted as a valid future date.
    """
    token = jwt.encode({"sub": "1", "role": "ADMIN", "exp": bad_exp},
                       settings.secret_key, algorithm=ALGORITHM)
    with pytest.raises(jwt.InvalidTokenError):
        decode_token(token)


def test_g2_an_expired_token_is_rejected():
    token = jwt.encode(
        {"sub": "1", "role": "ADMIN",
         "exp": datetime.now(timezone.utc) - timedelta(minutes=5)},
        settings.secret_key, algorithm=ALGORITHM)
    with pytest.raises(jwt.ExpiredSignatureError):
        decode_token(token)


def test_g2_the_real_token_creator_always_sets_a_valid_exp():
    """Every token the application issues carries a future `exp` that the verifier accepts."""
    token = create_access_token("1", "ADMIN")
    payload = decode_token(token)
    assert "exp" in payload
    assert int(payload["exp"]) > datetime.now(timezone.utc).timestamp()


# --------------------------------------------------------------------------- G3
# Production deployment validation - the guard runs through the real config path.
def test_g3_missing_signing_key_fails_closed():
    """An empty SECRET_KEY is refused, through the real validator."""
    with pytest.raises(RuntimeError, match="SECRET_KEY"):
        _settings(secret_key="").validate_deployment()


@pytest.mark.parametrize("algo", ["none", "RS256", "HS512"])
def test_g3_a_non_hs256_algorithm_is_refused_at_startup(algo):
    """`ALGORITHM=none`/RS256/HS512 must be refused before the app ever verifies a token."""
    with pytest.raises(RuntimeError, match="ALGORITHM"):
        _settings(algorithm=algo).validate_deployment()


def test_g3_production_accepts_a_valid_configuration():
    _settings().validate_deployment()


# --------------------------------------------------------------------------- G4
# Algorithm pinning and signature verification at the verifier itself.
def test_g4_a_valid_hs256_token_is_accepted():
    token = create_access_token("7", "ADMIN")
    payload = decode_token(token)
    assert payload["sub"] == "7" and payload["role"] == "ADMIN"


def test_g4_alg_none_is_rejected():
    """An unsigned token (`alg=none`) must never be accepted, whatever its claims say."""
    unsigned = jwt.encode({"sub": "1", "role": "ADMIN", "exp": 9999999999},
                          key="", algorithm="none")
    with pytest.raises(jwt.InvalidAlgorithmError):
        decode_token(unsigned)


def test_g4_an_unexpected_algorithm_is_rejected():
    """A token whose header names an algorithm the app does not pin is refused."""
    forged = jwt.encode({"sub": "1", "role": "ADMIN", "exp": 9999999999},
                        settings.secret_key, algorithm="HS512")
    with pytest.raises(jwt.InvalidAlgorithmError):
        decode_token(forged)


def test_g4_a_signature_mismatch_is_rejected():
    """A token signed with a *different* key is refused even with valid structure + exp."""
    wrong = jwt.encode({"sub": "1", "role": "ADMIN", "exp": 9999999999},
                       "not-the-real-key-" + "z" * 32, algorithm="HS256")
    with pytest.raises(jwt.InvalidSignatureError):
        decode_token(wrong)


@pytest.mark.parametrize("garbage", ["not-a-token", "a.b.c", "", ".."])
def test_g4_a_malformed_token_is_rejected(garbage):
    with pytest.raises(jwt.InvalidTokenError):
        decode_token(garbage)


# --------------------------------------------------- real HTTP authorization stack
def test_an_anonymous_request_is_refused(client, api):
    assert client.get(f"{api}/admin/dashboard").status_code == 401


def test_a_forged_signature_cannot_reach_the_back_office(client, api):
    """A token signed with a different key is refused even with a valid structure and exp."""
    wrong = jwt.encode({"sub": "1", "role": "ADMIN", "exp": 9999999999},
                       "not-the-real-key-" + "z" * 32, algorithm="HS256")
    assert client.get(f"{api}/admin/dashboard",
                      headers={"Authorization": f"Bearer {wrong}"}).status_code == 401


def test_an_alg_none_forgery_cannot_reach_the_back_office(client, api):
    unsigned = jwt.encode({"sub": "1", "role": "ADMIN", "exp": 9999999999},
                          key="", algorithm="none")
    assert client.get(f"{api}/admin/dashboard",
                      headers={"Authorization": f"Bearer {unsigned}"}).status_code == 401


def test_an_admin_token_without_exp_cannot_reach_the_back_office(client, api, auth):
    """The hardened verifier refuses a no-exp token at the HTTP layer, not just in a helper."""
    # A genuine admin session does work…
    assert client.get(f"{api}/admin/dashboard", headers=auth).status_code == 200
    # …but a correctly-signed token with no `exp` is refused by the same stack.
    no_exp = jwt.encode({"sub": "1", "role": "ADMIN"}, settings.secret_key, algorithm=ALGORITHM)
    assert client.get(f"{api}/admin/dashboard",
                      headers={"Authorization": f"Bearer {no_exp}"}).status_code == 401


def test_an_mfa_challenge_token_cannot_reach_protected_routes(client, api, auth):
    """A challenge-scoped token is not a session, whatever its expiry or signature.

    The admin subject is a real active account; the 403 is produced by the scope check that
    runs before the account can be treated as a full session.
    """
    me = client.get(f"{api}/admin/auth/me", headers=auth).json()
    scoped = create_access_token(str(me["id"]), me["role"], extra={
        "scope": "mfa_challenge", "jti": "c55",
        "exp": datetime.now(timezone.utc) + timedelta(seconds=300)})
    assert client.get(f"{api}/admin/dashboard",
                      headers={"Authorization": f"Bearer {scoped}"}).status_code == 403


def test_a_counselor_session_cannot_reach_an_admin_only_route(client, api):
    """COUNSELOR authority is DB-backed; an ADMIN-only route still refuses it."""
    res = client.post(f"{api}/admin/auth/login", json={
        "email": "counselor@scholara.com.bd", "password": "Counselor@123"})
    if res.status_code != 200:
        pytest.skip("seeded counselor account is not available in this environment")
    body = res.json()
    if body.get("mfa_required"):
        pytest.skip("seeded counselor requires MFA enrolment; covered elsewhere")
    access = body.get("access_token")
    if not access:
        pytest.skip("seeded counselor did not receive a session token")
    headers = {"Authorization": f"Bearer {access}"}
    # A normal staff read is allowed…
    assert client.get(f"{api}/admin/leads", headers=headers).status_code == 200
    # …but an ADMIN-only route is refused.
    assert client.get(f"{api}/admin/settings", headers=headers).status_code == 403


def test_a_forged_admin_role_claim_cannot_elevate_a_counselor(client, api):
    """The DB role governs authority; a JWT `role` claim cannot promote an account."""
    res = client.post(f"{api}/admin/auth/login", json={
        "email": "counselor@scholara.com.bd", "password": "Counselor@123"})
    if res.status_code != 200 or res.json().get("mfa_required"):
        pytest.skip("seeded counselor account is not available in this environment")
    me = client.get(f"{api}/admin/auth/me",
                    headers={"Authorization": f"Bearer {res.json()['access_token']}"}).json()
    forged = create_access_token(str(me["id"]), "ADMIN")   # claim ADMIN, DB role COUNSELOR
    assert client.get(f"{api}/admin/settings",
                      headers={"Authorization": f"Bearer {forged}"}).status_code == 403


def test_inactive_account_tokens_are_rejected(client, api, auth):
    """A previously valid session is refused once the account is deactivated.

    The admin is deactivated for the duration of this test only and restored in ``finally``;
    nothing is deleted, so no foreign-key cascade is triggered.
    """
    from app.core.database import SessionLocal
    from app.models.crm import User

    me = client.get(f"{api}/admin/auth/me", headers=auth).json()
    db = SessionLocal()
    try:
        user = db.get(User, me["id"])
        try:
            user.is_active = False
            db.commit()
            assert client.get(f"{api}/admin/dashboard",
                              headers=auth).status_code == 401
        finally:
            user = db.get(User, me["id"])
            user.is_active = True
            db.commit()
    finally:
        db.close()


def test_mfa_is_still_required_for_a_privileged_login(client, api):
    """The remediation must not have weakened the mandatory-MFA gate for ADMIN."""
    res = client.post(f"{api}/admin/auth/login", json={
        "email": "admin@scholara.com.bd", "password": "Admin@12345"})
    assert res.status_code == 200, res.text
    body = res.json()
    # In the seeded test environment the ADMIN is MFA-enrolled, so login returns a challenge,
    # never a session token.
    assert body.get("access_token") is None or body.get("mfa_required") is True
