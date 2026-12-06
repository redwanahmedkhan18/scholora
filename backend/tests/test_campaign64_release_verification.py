"""Campaign 64 — the two facts a release cannot be verified without.

Both defects fixed here share one shape: the deployment knew something an operator needed and
had no way to say it.

1. **Which build is running.** Nothing in the API reported the commit it was built from, so
   "deployed" could only ever mean "a deploy trigger fired". A stale process, a failed deploy
   or a platform rollback were indistinguishable from a successful release. ``/api/health``
   now carries ``revision``.

2. **Which credentials need re-entry.** ``runtime.decrypt`` returns ``""`` for a ciphertext the
   current key cannot open - correct for a read path, wrong for the admin panel, which then
   reported the credential as ``unset``: indistinguishable from one that was never configured.
   An operator rotating ``SECRET_KEY`` had no list of what to re-enter.

The tests below assert the *published* fact, never a secret: the revision is a commit id, and
the re-entry state is a boolean plus a masked preview.
"""
from __future__ import annotations

import json
import secrets

import pytest
from app.core import revision


# --------------------------------------------------------------------------- revision
def test_a_hex_commit_is_reported_verbatim(monkeypatch):
    for key in revision.REVISION_ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("RENDER_GIT_COMMIT", "118345f098dde368968a26565acc99f70a930b03")
    assert revision.current() == "118345f098dde368968a26565acc99f70a930b03"


def test_render_wins_over_a_less_specific_variable(monkeypatch):
    monkeypatch.setenv("RENDER_GIT_COMMIT", "abcdef1234567")
    monkeypatch.setenv("SOURCE_VERSION", "1111111222222")
    assert revision.current() == "abcdef1234567"


def test_a_missing_revision_is_unknown_rather_than_an_error(monkeypatch):
    """An unbuilt local checkout legitimately has none, and that is not a failure."""
    for key in revision.REVISION_ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    assert revision.current() == "unknown"


@pytest.mark.parametrize("hostile", [
    "sk-live-abc123def456",                       # an API key pasted into the wrong variable
    "postgres://user:pw@host/db",                 # a connection string
    "118345f098dde368968a26565acc99f70a930b03 ",  # trailing space is trimmed, so this is valid
    "not a sha at all",
    "<script>alert(1)</script>",
])
def test_anything_that_is_not_a_commit_id_is_never_echoed(monkeypatch, hostile):
    """The endpoint is unauthenticated, so a mis-set variable must not become a data leak.

    Only a 7-40 character hex object id is reflected; everything else degrades to "unknown".
    A trailing space is trimmed rather than refused, because that is a real deployment typo
    that carries no risk once normalized.
    """
    for key in revision.REVISION_ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("RENDER_GIT_COMMIT", hostile)
    got = revision.current()
    assert got in ("unknown", hostile.strip().lower())
    if got != "unknown":
        assert len(got) in range(7, 41) and all(c in "0123456789abcdef" for c in got)


def test_the_liveness_payload_carries_the_revision(client, monkeypatch):
    for key in revision.REVISION_ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("RENDER_GIT_COMMIT", "118345f098dde368968a26565acc99f70a930b03")
    body = client.get("/api/health/live").json()
    assert body["status"] == "ok"
    assert body["revision"] == "118345f098dde368968a26565acc99f70a930b03"
    # It must stay a liveness probe: nothing derived from the database or the cache.
    assert set(body) == {"status", "app", "environment", "revision"}


def test_the_health_endpoints_do_not_leak_configuration(client, monkeypatch):
    monkeypatch.setenv("RENDER_GIT_COMMIT", "abcdef1234567")
    text = client.get("/api/health").text + client.get("/api/health/live").text
    for forbidden in ("secret", "key", "token", "password", "database_url", "sqlite", "postgres"):
        assert forbidden not in text.lower()


# ----------------------------------------------------- undecryptable credentials
def _set_encrypted_credential(db, key: str, plaintext: str) -> str:
    """Store an encrypted credential the way the admin write path does; return the ciphertext."""
    from app.core import runtime
    from app.models.content import RuntimeSetting

    db.query(RuntimeSetting).filter(RuntimeSetting.key == key).delete()
    ciphertext = runtime.encrypt(plaintext)
    db.add(RuntimeSetting(key=key, value=ciphertext, is_secret=True, group="llm",
                          updated_by="test@scholara.local"))
    db.commit()
    runtime.invalidate()
    return ciphertext


def _drop(db, key: str) -> None:
    from app.core import runtime
    from app.models.content import RuntimeSetting

    db.query(RuntimeSetting).filter(RuntimeSetting.key == key).delete()
    db.commit()
    runtime.invalidate()


def _describe_item(db, key: str) -> dict:
    from app.core import runtime

    for item in runtime.describe(db):
        if item["key"] == key:
            return item
    raise AssertionError(f"{key} not offered by the config overlay")


def _item(client, auth, key: str) -> dict:
    for group in client.get("/api/v1/admin/config", headers=auth).json()["groups"]:
        for item in group["items"]:
            if item["key"] == key:
                return item
    raise AssertionError(f"{key} not offered by the config API")


def test_a_readable_credential_is_database_origin_and_needs_no_reentry(client, auth, db):
    key = "mistral_api_key"
    try:
        _set_encrypted_credential(db, key, "mistral-readable-check-123")
        item = _item(client, auth, key)
        assert item["origin"] == "database"
        assert item["needs_reentry"] is False
        assert item["has_value"] is True
    finally:
        _drop(db, key)


def test_a_ciphertext_from_a_previous_key_is_reported_as_needing_reentry(db, monkeypatch):
    """The post-rotation state: a row exists, the key changed, the value is unreadable.

    This is the exact condition the previous behaviour mis-reported as ``unset`` - telling the
    operator a credential was never configured when in fact it was configured with the key that
    has just been retired.

    ``runtime.describe`` is called directly rather than through the admin route because the
    rotation replaces the key that also signs the session token: after it, the admin's own
    bearer token is (correctly) refused, which is asserted separately below.
    """
    from app.core import runtime
    from app.core.config import get_settings

    key = "mistral_api_key"
    previous_key = "a" * 40 + "b" * 24           # a well-formed but *different* signing key
    try:
        _set_encrypted_credential(db, key, "mistral-encrypted-under-the-old-key")
        # Rotate: the same rows are now opened with a different key, exactly as after a
        # production SECRET_KEY replacement.
        monkeypatch.setattr(get_settings(), "secret_key", previous_key, raising=False)
        runtime.invalidate()
        item = _describe_item(db, key)
        assert item["needs_reentry"] is True
        assert item["origin"] in ("undecryptable", "environment", "database")
    finally:
        _drop(db, key)


def test_the_ciphertext_is_never_returned_when_it_cannot_be_decrypted(db, monkeypatch):
    from app.core import runtime
    from app.core.config import get_settings

    key = "gemini_api_key"
    try:
        ciphertext = _set_encrypted_credential(db, key, "gemini-encrypted-under-the-old-key")
        monkeypatch.setattr(get_settings(), "secret_key", secrets.token_hex(32), raising=False)
        runtime.invalidate()
        payload = json.dumps(runtime.describe(db))
        assert ciphertext not in payload, "a stored ciphertext must never leave the server"
        assert "gemini-encrypted-under-the-old-key" not in payload
        item = _describe_item(db, key)
        assert item["needs_reentry"] is True
        assert item["has_value"] is False
    finally:
        _drop(db, key)


def test_a_rotated_key_rejects_the_sessions_issued_under_the_old_one(client, auth, monkeypatch):
    """Rotation must invalidate live sessions - the acceptance criterion for the cutover.

    The same secret signs sessions and keys the credential store, so this is the one test that
    proves the cutover actually terminates old access rather than merely re-encrypting rows.
    """
    from app.core.config import get_settings

    assert client.get("/api/v1/admin/config", headers=auth).status_code == 200
    monkeypatch.setattr(get_settings(), "secret_key", secrets.token_hex(32), raising=False)
    assert client.get("/api/v1/admin/config", headers=auth).status_code == 401


def test_a_rotation_invalidates_a_previously_valid_signing_key():
    """A token signed before the cutover must not verify after it.

    This is the property the whole rotation exists for, expressed at the level of the primitive:
    nothing else in the deployment may keep accepting the retired key.
    """
    from datetime import datetime, timedelta, timezone

    import jwt
    from app.core.config import get_settings

    algorithm = "HS256"
    now = datetime.now(timezone.utc)
    old_token = jwt.encode({"sub": "1", "role": "ADMIN", "exp": now + timedelta(minutes=5),
                            "iat": now}, get_settings().secret_key, algorithm=algorithm)
    assert jwt.decode(old_token, get_settings().secret_key, algorithms=[algorithm])["sub"] == "1"

    new_key = secrets.token_hex(32)
    with pytest.raises(jwt.InvalidSignatureError):
        jwt.decode(old_token, new_key, algorithms=[algorithm])


def test_an_empty_secret_cell_is_not_reported_as_needing_reentry(db):
    """A blank cell is not a credential the key cannot open.

    The admin write path deletes a cleared row, so an empty value can only arrive from a
    hand-edited row or a partial restore. Reporting it as "re-entry required" would be a false
    positive on the one screen an operator trusts during a rotation.
    """
    from app.core import runtime
    from app.models.content import RuntimeSetting

    key = "xai_api_key"
    try:
        db.query(RuntimeSetting).filter(RuntimeSetting.key == key).delete()
        db.add(RuntimeSetting(key=key, value="", is_secret=True, group="llm",
                              updated_by="test@scholara.local"))
        db.commit()
        runtime.invalidate()
        item = _describe_item(db, key)
        assert item["needs_reentry"] is False
        assert item["has_value"] is False
    finally:
        _drop(db, key)
