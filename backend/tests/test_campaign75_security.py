"""Campaign 75 — isolation, ownership and the reviewer boundary (tests 29-35).

An eligibility assessment contains a student's academic record, so every route that returns one has
to answer exactly one question first: is this caller the owner? These tests attack that from the
outside, over HTTP, and then attack the write boundary - an applicant's answers must never become
evidence about an institution.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from app.core.database import SessionLocal
from app.core.security import create_access_token
from app.models.crm import DataVerification
from app.services import eligibility_assessment as engine
from sqlalchemy import select

from c75_helpers import (
    APPLICANT_UK_TRAINED,
    CORE_REQUIREMENT,
    cleanup,
    make_program,
    make_requirement,
    make_university,
)

PROFILE = {
    "full_name": "C75 Isolated Student",
    "email": "c75.isolated@example.com",
    "highest_qualification": "Bachelor",
    "major": "Computer Science",
    "awarding_country": "United Kingdom",
    "cgpa": 3.4,
    "cgpa_scale": 4.0,
    "ielts_overall": 7.0,
}


@pytest.fixture()
def db():
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()


@pytest.fixture()
def programme(db):
    uni = make_university(db, slug="c75-sec-university", name="C75 Security University")
    program = make_program(db, uni, slug="c75-sec-program", name="MSc Security Studies")
    make_requirement(db, program, **CORE_REQUIREMENT)
    db.commit()
    db.refresh(program)
    try:
        yield uni, program
    finally:
        db.rollback()
        cleanup(db, program, uni)


def _two_students(client, api):
    tokens = []
    for name in ("C75 Student One", "C75 Student Two"):
        res = client.post(f"{api}/profiles", json={
            "full_name": name, "email": f"{name.split()[-1].lower()}@c75.example.com",
            "highest_qualification": "Bachelor", "cgpa": 3.4, "cgpa_scale": 4.0,
            "ielts_overall": 7.0})
        assert res.status_code == 200, res.text
        tokens.append(res.json()["token"])
    return tokens


def test_29_one_student_cannot_read_another_students_assessment(client, api, programme):
    _uni, program = programme
    first, second = _two_students(client, api)
    created = client.post(f"{api}/eligibility/assessments", json={
        "program_slug": program.slug, "applicant": APPLICANT_UK_TRAINED, "profile_token": first})
    assert created.status_code == 201, created.text
    assessment_id = created.json()["id"]
    token = created.json()["token"]

    # The owner, by token, sees it.
    assert client.get(f"{api}/eligibility/assessments/{assessment_id}",
                      params={"token": token}).status_code == 200
    # Anybody else's attempt is a 404 - not a 403, which would confirm the row exists.
    for attempt in (
        {"params": {"token": second}},
        {"params": {"token": "not-a-real-token"}},
        {},
    ):
        assert client.get(f"{api}/eligibility/assessments/{assessment_id}",
                          **attempt).status_code == 404
    assert client.get(
        f"{api}/eligibility/assessments/{assessment_id}/missing-information",
        params={"token": second}).status_code == 404


def test_30_a_student_cannot_reach_reviewer_only_apis(client, api, programme, student_token):
    _uni, program = programme
    headers = {"Authorization": f"Bearer {student_token}"}
    for path, body in (
        (f"{api}/admin/verification/1/resolve", {"status": "VERIFIED", "note": "self-approve"}),
        (f"{api}/admin/verification/queue", None),
        (f"{api}/admin/verification/prepare/1", {}),
    ):
        res = (client.post(path, json=body, headers=headers) if body is not None
               else client.get(path, headers=headers))
        assert res.status_code in (401, 403, 404), (path, res.status_code, res.text[:200])


def test_31_unauthenticated_requests_are_rejected(client, api, programme):
    _uni, program = programme
    assert client.post(f"{api}/eligibility/assessments", json={
        "program_slug": program.slug, "applicant": APPLICANT_UK_TRAINED}).status_code == 401
    # A bearer-less list request is a missing credential, not an empty list.
    assert client.get(f"{api}/eligibility/assessments").status_code == 401
    # An unknown profile token is a failed credential (401), not an unknown resource: saying
    # "404" would let a guesser tell "no such profile" from "exists but not yours".
    assert client.post(f"{api}/eligibility/assessments", json={
        "program_slug": program.slug, "applicant": APPLICANT_UK_TRAINED,
        "profile_token": "made-up"}).status_code == 401


def test_32_mfa_policy_still_governs_assessment_routes(client, api, programme, auth):
    """A challenge-scoped token is refused here exactly as it is refused everywhere else."""
    me = client.get(f"{api}/admin/auth/me", headers=auth).json()
    scoped = create_access_token(str(me["id"]), me["role"], extra={
        "scope": "mfa_challenge", "jti": "c75",
        "exp": datetime.now(timezone.utc) + timedelta(seconds=300)})
    res = client.get(f"{api}/eligibility/assessments",
                     headers={"Authorization": f"Bearer {scoped}"})
    assert res.status_code == 403


def test_33_applicant_input_cannot_modify_verified_evidence(client, api, db, programme):
    _uni, program = programme

    def snapshot():
        rows = db.execute(select(DataVerification)).scalars().all()
        return sorted((r.id, r.entity_type, r.entity_id, r.field_name, r.status,
                       r.field_value) for r in rows)

    before = snapshot()
    # An applicant tries to name the evidence itself.
    for payload in (
        {"status": "VERIFIED", "confidence": "VERIFIED"},
        {"field_name": "ielts_overall", "source_url": "https://evil.example/"},
        {"claim_status": "VERIFIED"},
    ):
        res = client.post(f"{api}/eligibility/assessments", json={
            "program_slug": program.slug,
            "applicant": dict(APPLICANT_UK_TRAINED, **payload),
            "profile_token": _two_students(client, api)[0]})
        assert res.status_code == 422, (payload, res.status_code)
    db.expire_all()
    assert snapshot() == before, "no applicant input may reach the verification register"


def test_34_applicant_input_cannot_promote_a_claim(db, programme):
    """The engine only reads claims; this pins that it has no write path at all."""
    _uni, program, = programme
    before = sorted((r.id, r.status) for r in db.execute(select(DataVerification)).scalars())
    engine.assess(db, program, dict(APPLICANT_UK_TRAINED, status="VERIFIED"))
    db.commit()
    db.expire_all()
    after = sorted((r.id, r.status) for r in db.execute(select(DataVerification)).scalars())
    assert before == after


def test_35_an_assessment_writes_no_admissions_claim(client, api, db, programme):
    _uni, program = programme
    table = {}
    for name, model in (("data_verifications", DataVerification),):
        table[name] = db.execute(select(model)).scalars().all()
    claim_count = len(table["data_verifications"])
    token = _two_students(client, api)[0]
    res = client.post(f"{api}/eligibility/assessments", json={
        "program_slug": program.slug, "applicant": APPLICANT_UK_TRAINED, "profile_token": token})
    assert res.status_code == 201, res.text
    db.expire_all()
    assert len(db.execute(select(DataVerification)).scalars().all()) == claim_count

    # The stored assessment is an audit record: it keeps the applicant's answers and the verdict,
    # and no institutional claim is duplicated into it.
    body = res.json()
    assert body["verdict"] in engine.VERDICTS
    assert body["evaluator_version"] == engine.EVALUATOR_VERSION
    assert "source_url" not in str(body.get("applicant_snapshot"))
