"""Campaign 30 — reviewer readiness, enriched queue and owner-controlled reviewer provisioning.

The review panel could previously show a claim id with no idea which institution it belonged to, and a
reviewer whose account could not decide had no explanation. These tests pin the readiness report, the
enriched queue payload, and the CLI path that lets the owner create a separate DATA_MANAGER without
inventing a credential or approving anything.
"""
from __future__ import annotations

import io
import os
from datetime import datetime

import pytest
from app import mgmt_admin
from app.core.security import create_access_token, hash_password
from app.models.crm import AuditLog, DataVerification, User
from app.models.education import Country, University
from sqlalchemy import select

from task2_helpers import cleanup, new_session

T = "TIER_1_OFFICIAL_UNIVERSITY"


@pytest.fixture()
def db():
    session = new_session()
    try:
        yield session
    finally:
        session.close()


@pytest.fixture()
def probe(db):
    """A real institution with a pending admissions claim, attached to a country."""
    country = db.execute(select(Country).where(Country.iso2 == "US")).scalars().first()
    uni = University(country_id=country.id, name="Campaign 30 Readiness University",
                     slug=f"c30-readiness-{os.urandom(3).hex()}", city="Probe City",
                     overview="Campaign 30 readiness fixture.", source_url="https://c30probe.example.edu",
                     source_type=T, confidence="NEEDS_REVIEW", is_published=True, faqs=[])
    db.add(uni)
    db.flush()
    row = DataVerification(entity_type="university", entity_id=uni.id,
                           field_name="admissions_page", field_value="https://c30probe.example.edu/apply",
                           source_url="https://c30probe.example.edu/apply", source_type=T,
                           retrieved_at=datetime(2026, 12, 1), status="NEEDS_REVIEW")
    db.add(row)
    db.commit()
    try:
        yield uni, row
    finally:
        db.query(DataVerification).filter(DataVerification.entity_id == uni.id,
                                          DataVerification.entity_type == "university").delete()
        cleanup(db, uni)


def _token(user: User) -> str:
    return create_access_token(str(user.id), user.role)


def test_queue_names_the_institution_and_scope(client, api, reviewer_auth, probe):
    uni, row = probe
    res = client.get(f"{api}/admin/verification/queue", headers=reviewer_auth)
    assert res.status_code == 200, res.text
    body = res.json()
    assert "readiness" in body
    item = next(i for i in body["items"] if i["id"] == row.id)
    assert item["entity_label"] == "Campaign 30 Readiness University"
    assert item["destination"] == "United States"
    assert item["scope"] == "ADMISSIONS"
    assert item["entity_state"] in ("NEEDS_REVIEW", "VERIFIED")
    assert item["source_url"].endswith("/apply")
    assert item["source_type"] == T


def test_a_reviewer_with_mfa_is_ready_to_decide(client, api, reviewer_auth):
    res = client.get(f"{api}/admin/verification/readiness", headers=reviewer_auth)
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["can_decide"] is True
    assert body["reason"] is None
    assert body["mfa_enrolled"] is True


def test_a_data_manager_without_mfa_sees_the_exact_block(client, api, db):
    # A real DATA_MANAGER account with no enrolled factor: the queue is readable, a decision is not.
    user = User(email=f"c30-nomfa-{os.urandom(3).hex()}@example.test", full_name="No MFA",
                password_hash=hash_password("Unique-Passphrase-For-C30!"),
                role="DATA_MANAGER", is_active=True)
    db.add(user)
    db.commit()
    try:
        res = client.get(f"{api}/admin/verification/readiness",
                         headers={"Authorization": f"Bearer {_token(user)}"})
        assert res.status_code == 200, res.text
        body = res.json()
        assert body["can_decide"] is False
        assert body["reason"] == "mfa_not_enrolled"
        assert body["mfa_enrolled"] is False
        assert "factor" in body["message"].lower()
    finally:
        db.delete(user)
        db.commit()


def test_a_published_credential_account_is_reported_as_blocked(client, api, db):
    user = User(email=f"c30-published-{os.urandom(3).hex()}@example.test", full_name="Published",
                password_hash=hash_password("Data@12345"), role="DATA_MANAGER",
                is_active=True, mfa_confirmed_at=datetime(2026, 12, 1),
                mfa_secret="JBSWY3DPEHPK3PXP")
    db.add(user)
    db.commit()
    try:
        res = client.get(f"{api}/admin/verification/readiness",
                         headers={"Authorization": f"Bearer {_token(user)}"})
        assert res.status_code == 200, res.text
        body = res.json()
        assert body["can_decide"] is False
        assert body["reason"] == "published_credential"
    finally:
        review_module_cache_clear()
        db.delete(user)
        db.commit()


def review_module_cache_clear():
    from app.core import reviewer
    reviewer._CACHE.clear()


def test_scope_classification_distinguishes_the_four_layers():
    from app.api.v1.routers.admin_platform import _claim_scope

    def claim(entity_type, field):
        from types import SimpleNamespace
        return SimpleNamespace(entity_type=entity_type, field_name=field)

    assert _claim_scope(claim("university", "official_name")) == "INSTITUTION"
    assert _claim_scope(claim("university", "admissions_page_graduate")) == "ADMISSIONS"
    assert _claim_scope(claim("university", "bangladesh_eligibility")) == "COHORT"
    assert _claim_scope(claim("program_requirement", "ielts_overall")) == "PROGRAMME"


def test_cli_creates_a_data_manager_and_refuses_a_published_password(monkeypatch, db):
    email = f"c30-cli-reviewer-{os.urandom(3).hex()}@example.test"
    # Published password: refused before any row is written.
    monkeypatch.setattr("sys.stdin", io.StringIO("Data@12345\n"))
    with pytest.raises(SystemExit):
        mgmt_admin.main(["--create-reviewer", email])
    assert db.execute(select(User).where(User.email == email)).scalars().first() is None

    # Unique password: a DATA_MANAGER with MFA still unenrolled (so it cannot decide yet).
    fp = mgmt_admin.target_identity(db)["fingerprint"]
    monkeypatch.setattr("sys.stdin", io.StringIO("A-Unique-Reviewer-Passphrase-7!\n"))
    try:
        assert mgmt_admin.main(["--create-reviewer", email, "--name", "Reviewer",
                                "--expect-target", fp]) == 0
    finally:
        pass
    created = db.execute(select(User).where(User.email == email)).scalars().first()
    assert created is not None and created.role == "DATA_MANAGER"
    assert created.mfa_confirmed_at is None
    audit = db.execute(select(AuditLog).where(AuditLog.action == "CLI_REVIEWER_CREATED",
                                              ).order_by(AuditLog.id.desc())).scalars().first()
    assert audit is not None
    db.delete(created)
    db.commit()


def test_cli_set_role_promotes_an_existing_account(monkeypatch, db):
    email = f"c30-cli-role-{os.urandom(3).hex()}@example.test"
    user = User(email=email, full_name="Promote Me",
                password_hash=hash_password("Another-Unique-Passphrase-8!"),
                role="COUNSELOR", is_active=True)
    db.add(user)
    db.commit()
    try:
        fp = mgmt_admin.target_identity(db)["fingerprint"]
        assert mgmt_admin.main(["--set-role", email, "--role", "DATA_MANAGER",
                                "--expect-target", fp]) == 0
        db.expire_all()
        assert db.execute(select(User).where(User.email == email)).scalars().first().role == "DATA_MANAGER"
        with pytest.raises(SystemExit):
            mgmt_admin.main(["--set-role", email, "--role", "NOT_A_ROLE",
                             "--expect-target", fp])
    finally:
        user = db.execute(select(User).where(User.email == email)).scalars().first()
        if user is not None:
            db.delete(user)
            db.commit()
