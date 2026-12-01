"""Campaign 32 — the provisioning CLI cannot be pointed at the wrong database by accident.

Campaign 31's finding A1: ``mgmt_admin`` wrote to whatever ``DATABASE_URL`` held. These tests pin the
target-confirmation guard: a remote database write requires the fingerprint that ``--show-target`` prints
for *that same connection*, a wrong or missing fingerprint writes nothing, and an unidentifiable target
fails closed.
"""
from __future__ import annotations

import io
import os

import pytest
from app import mgmt_admin
from app.models.crm import User
from sqlalchemy import select

from task2_helpers import new_session

REMOTE = {"dialect": "postgresql", "is_remote": True, "database": "prod_db",
          "server_present": True, "user_present": True, "fingerprint": "abc123def456"}


@pytest.fixture()
def db():
    session = new_session()
    try:
        yield session
    finally:
        session.close()


def _run(monkeypatch, capsys, password: str, *args: str) -> tuple[int, str]:
    monkeypatch.setattr("sys.stdin", io.StringIO(password + "\n"))
    code = mgmt_admin.main(list(args))
    return code, capsys.readouterr().out


def _drop(db, email: str) -> None:
    db.rollback()
    db.query(User).filter(User.email == email).delete()
    db.commit()


def test_describe_target_never_contains_a_url_or_password():
    ident = mgmt_admin.target_identity(new_session())
    text = mgmt_admin.describe_target(ident)
    assert "://" not in text and "@" not in text
    assert "password" not in text.lower()
    assert ident["fingerprint"]


def test_a_remote_write_without_expect_target_is_refused(monkeypatch, capsys, db):
    email = f"c32-noexpect-{os.urandom(3).hex()}@example.test"
    monkeypatch.setattr(mgmt_admin, "target_identity", lambda _db: dict(REMOTE))
    with pytest.raises(SystemExit) as exc:
        _run(monkeypatch, capsys, "Unique-Passphrase-11!", "--create-reviewer", email)
    assert "expect-target" in str(exc.value).lower()
    assert db.execute(select(User).where(User.email == email)).scalars().first() is None


def test_a_remote_write_with_a_wrong_expect_target_is_refused(monkeypatch, capsys, db):
    email = f"c32-wrong-{os.urandom(3).hex()}@example.test"
    monkeypatch.setattr(mgmt_admin, "target_identity", lambda _db: dict(REMOTE))
    with pytest.raises(SystemExit) as exc:
        _run(monkeypatch, capsys, "Unique-Passphrase-12!",
             "--create-reviewer", email, "--expect-target", "000000000000")
    assert "does not match" in str(exc.value).lower()
    assert db.execute(select(User).where(User.email == email)).scalars().first() is None


def test_a_remote_write_with_the_correct_fingerprint_succeeds(monkeypatch, capsys, db):
    email = f"c32-ok-{os.urandom(3).hex()}@example.test"
    monkeypatch.setattr(mgmt_admin, "target_identity", lambda _db: dict(REMOTE))
    try:
        code, _out = _run(monkeypatch, capsys, "Unique-Passphrase-13!",
                          "--create-reviewer", email, "--expect-target", REMOTE["fingerprint"])
        assert code == 0
        user = db.execute(select(User).where(User.email == email)).scalars().first()
        assert user is not None and user.role == "DATA_MANAGER"
    finally:
        _drop(db, email)


def test_a_local_target_with_a_production_fingerprint_is_refused(monkeypatch, capsys, db):
    """The operator meant production but the connection is local: refuse, do not write locally."""
    email = f"c32-local-{os.urandom(3).hex()}@example.test"
    local = {"dialect": "sqlite", "is_remote": False, "database": "local.db",
             "server_present": False, "user_present": False, "fingerprint": "local0000000"}
    monkeypatch.setattr(mgmt_admin, "target_identity", lambda _db: dict(local))
    with pytest.raises(SystemExit):
        _run(monkeypatch, capsys, "Unique-Passphrase-14!",
             "--create-reviewer", email, "--expect-target", "abc123def456")
    assert db.execute(select(User).where(User.email == email)).scalars().first() is None


def test_an_unidentifiable_target_fails_closed(monkeypatch, capsys, db):
    email = f"c32-unknown-{os.urandom(3).hex()}@example.test"
    unknown = {"dialect": "oracle", "is_remote": True, "database": None,
               "server_present": False, "user_present": False, "fingerprint": None}
    monkeypatch.setattr(mgmt_admin, "target_identity", lambda _db: dict(unknown))
    with pytest.raises(SystemExit):
        _run(monkeypatch, capsys, "Unique-Passphrase-15!", "--create-reviewer", email,
             "--expect-target", "whatever00000")
    assert db.execute(select(User).where(User.email == email)).scalars().first() is None


def test_show_target_prints_a_fingerprint_and_no_secret(monkeypatch, capsys, db):
    code, out = _run(monkeypatch, capsys, "", "--show-target")
    assert code == 0
    assert "fingerprint=" in out
    assert "://" not in out and "@" not in out


def test_set_contact_is_guarded_like_any_other_write(monkeypatch, capsys):
    """Campaign 33 finding T5: ``--set-contact`` also writes the database, so it must confirm the target."""
    monkeypatch.setattr(mgmt_admin, "target_identity", lambda _db: dict(REMOTE))
    with pytest.raises(SystemExit) as exc:
        _run(monkeypatch, capsys, "", "--contact", "+8801000000000")
    assert "expect-target" in str(exc.value).lower()
