"""Campaign 31 (WT2) — the provisioning CLI's safety, tested independently.

The production reviewer will be created with ``python -m app.mgmt_admin --create-reviewer``. That means
the CLI itself is a security boundary, so these tests attack it: it must not create an ADMIN, must refuse
a duplicate, must never echo the password, and must audit the creation without a secret.
"""
from __future__ import annotations

import io
import os

import pytest
from app import mgmt_admin
from app.models.crm import AuditLog, User
from sqlalchemy import select

from task2_helpers import new_session


@pytest.fixture()
def db():
    session = new_session()
    try:
        yield session
    finally:
        session.close()


def _run(monkeypatch, password: str, *args: str, capsys) -> tuple[int, str]:
    # The guard requires the live target fingerprint for a remote (PostgreSQL) test database; on the
    # SQLite run a matching fingerprint is also accepted. Either way this is the real target.
    session = new_session()
    try:
        fingerprint = mgmt_admin.target_identity(session)["fingerprint"]
    finally:
        session.close()
    monkeypatch.setattr("sys.stdin", io.StringIO(password + "\n"))
    code = mgmt_admin.main([*args, "--expect-target", fingerprint])
    return code, capsys.readouterr().out


def _drop(db, email: str) -> None:
    db.rollback()
    db.query(AuditLog).filter(AuditLog.actor_email == "cli:operator").delete()
    db.query(User).filter(User.email == email).delete()
    db.commit()


def test_create_reviewer_makes_a_data_manager_not_an_admin(monkeypatch, capsys, db):
    email = f"c31-dm-{os.urandom(3).hex()}@example.test"
    try:
        code, out = _run(monkeypatch, "Unique-Reviewer-Passphrase-91!", "--create-reviewer", email, capsys=capsys)
        assert code == 0
        user = db.execute(select(User).where(User.email == email)).scalars().first()
        assert user is not None
        assert user.role == "DATA_MANAGER"
        assert user.mfa_confirmed_at is None          # MFA is the reviewer's own step
        assert "@" in out and "DATA_MANAGER" in out
    finally:
        _drop(db, email)


def test_create_reviewer_never_echoes_the_password(monkeypatch, capsys, db):
    email = f"c31-echo-{os.urandom(3).hex()}@example.test"
    secret = "Never-Print-This-Passphrase-92!"
    try:
        _code, out = _run(monkeypatch, secret, "--create-reviewer", email, capsys=capsys)
        assert secret not in out
        assert secret not in "\n".join(
            str(getattr(a, "detail", "")) for a in db.query(AuditLog).all())
    finally:
        _drop(db, email)


def test_create_reviewer_refuses_a_duplicate(monkeypatch, capsys, db):
    email = f"c31-dup-{os.urandom(3).hex()}@example.test"
    try:
        _run(monkeypatch, "First-Unique-Passphrase-93!", "--create-reviewer", email, capsys=capsys)
        with pytest.raises(SystemExit):
            _run(monkeypatch, "Second-Unique-Passphrase-94!", "--create-reviewer", email, capsys=capsys)
        count = db.execute(select(User).where(User.email == email)).scalars().all()
        assert len(count) == 1
    finally:
        _drop(db, email)


def test_create_reviewer_refuses_a_published_password(monkeypatch, capsys, db):
    email = f"c31-pub-{os.urandom(3).hex()}@example.test"
    with pytest.raises(SystemExit):
        _run(monkeypatch, "Data@12345", "--create-reviewer", email, capsys=capsys)
    assert db.execute(select(User).where(User.email == email)).scalars().first() is None


def test_the_creation_is_audited_without_a_secret(monkeypatch, capsys, db):
    email = f"c31-audit-{os.urandom(3).hex()}@example.test"
    try:
        _run(monkeypatch, "Audited-Unique-Passphrase-95!", "--create-reviewer", email, capsys=capsys)
        entry = db.execute(select(AuditLog).where(AuditLog.action == "CLI_REVIEWER_CREATED")
                           .order_by(AuditLog.id.desc())).scalars().first()
        assert entry is not None
        assert entry.actor_email == "cli:operator"
        blob = str(entry.detail)
        assert "role" in blob and "DATA_MANAGER" in blob
        for forbidden in ("password", "hash", "mfa_secret", "secret"):
            assert forbidden not in blob.lower()
    finally:
        _drop(db, email)
