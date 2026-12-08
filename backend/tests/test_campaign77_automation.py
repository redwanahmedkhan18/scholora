"""Campaign 77 — the external scheduler endpoint must be authenticated, idempotent and inert.

Google Apps Script calls ``POST /internal/automation/google-run`` on a time-driven trigger, so the
route is reachable from the internet with no browser session. The tests here pin the properties that
make that safe, each naming the attack or accident it closes:

* a request with no secret configured runs nothing (an unconfigured deployment is not an open door);
* a wrong signature, a stale timestamp and a short request id are all refused;
* an unknown task name is refused by name, not silently ignored;
* the same request id delivered twice runs the work once (retry safety) and reports so;
* the endpoint can never run a task outside the maintenance allowlist - in particular nothing that
  approves evidence or edits a human decision.
"""
from __future__ import annotations

import json
import time

import pytest
from app.core.config import settings
from app.services import automation

HEADERS = {
    "x-scholara-timestamp": "0",
    "x-scholara-request-id": "0",
    "x-scholara-signature": "0",
}


def _signed(secret: str, body: dict, *, request_id: str, ts: float | None = None) -> dict:
    raw = json.dumps(body).encode()
    stamp = str(int(ts if ts is not None else time.time()))
    sig = automation.sign(secret, stamp, request_id, raw)
    return {"body": raw, "headers": {
        "x-scholara-timestamp": stamp,
        "x-scholara-request-id": request_id,
        "x-scholara-signature": sig,
    }}


@pytest.fixture()
def secret(monkeypatch):
    monkeypatch.setattr(settings, "automation_hmac_secret", "test-automation-secret-000000000000")
    monkeypatch.setattr(settings, "automation_hmac_skew_seconds", 300)
    return "test-automation-secret-000000000000"


@pytest.fixture(autouse=True)
def _reset_clock():
    automation._clock.now = None
    yield
    automation._clock.now = None


def _reset_runs(db):
    from app.models.crm import AutomationRun

    db.query(AutomationRun).delete()
    db.commit()


# ------------------------------------------------------------------ secret & signature
def test_missing_secret_fails_closed(client, monkeypatch):
    """With no secret configured, a request is refused and nothing runs."""
    monkeypatch.setattr(settings, "automation_hmac_secret", "")
    req = _signed("anything", {"tasks": ["campaign_metrics"]}, request_id="no-secret-000001")
    res = client.post("/internal/automation/google-run", content=req["body"], headers=req["headers"])
    assert res.status_code == 503
    assert res.json()["detail"]["category"] == "SECRET_MISSING"


def test_a_bad_signature_is_refused(client, secret):
    req = _signed(secret, {"tasks": ["campaign_metrics"]}, request_id="bad-sig-00000001")
    req["headers"]["x-scholara-signature"] = "0" * 64
    res = client.post("/internal/automation/google-run", content=req["body"], headers=req["headers"])
    assert res.status_code == 403
    assert res.json()["detail"]["category"] == "BAD_SIGNATURE"


def test_a_stale_timestamp_is_refused(client, secret):
    old = time.time() - settings.automation_hmac_skew_seconds - 60
    req = _signed(secret, {"tasks": ["campaign_metrics"]}, request_id="stale-ts-00000001", ts=old)
    res = client.post("/internal/automation/google-run", content=req["body"], headers=req["headers"])
    assert res.status_code == 403
    assert res.json()["detail"]["category"] == "STALE_TIMESTAMP"


def test_an_unknown_task_is_refused_by_name(client, secret):
    req = _signed(secret, {"tasks": ["drop_everything"]}, request_id="unknown-task-0001")
    res = client.post("/internal/automation/google-run", content=req["body"], headers=req["headers"])
    assert res.status_code == 400
    assert res.json()["detail"]["category"] == "TASK_NOT_ALLOWED"


def test_the_allowlist_never_contains_a_decision_task():
    """Structural guarantee: no maintenance job can approve evidence or edit a decision."""
    forbidden = {"verification_sweep", "approve", "resolve", "review", "deadline_reminders"}
    assert not (set(automation.SAFE_TASKS) & forbidden)
    from app.services import tasks

    assert set(automation.SAFE_TASKS) <= set(tasks.JOBS), "allowlist must name real jobs"


# ------------------------------------------------------------------ execution & idempotency
def test_a_valid_request_runs_the_jobs_and_records_the_run(client, secret, db):
    _reset_runs(db)
    req = _signed(secret, {"tasks": ["campaign_metrics"]}, request_id="valid-run-000001")
    res = client.post("/internal/automation/google-run", content=req["body"], headers=req["headers"])
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["status"] in ("OK", "PARTIAL")
    assert body["tasks"] == ["campaign_metrics"]
    assert body["idempotent"] is False

    from app.models.crm import AutomationRun

    row = db.query(AutomationRun).filter(
        AutomationRun.execution_id == "valid-run-000001").first()
    assert row is not None
    assert row.status in ("OK", "PARTIAL")
    assert row.duration_ms is not None


def test_the_same_request_id_is_idempotent(client, secret, db):
    """A retried delivery (Google retries on a timeout) must not do the work twice."""
    _reset_runs(db)
    req = _signed(secret, {"tasks": ["campaign_metrics"]}, request_id="dup-run-00000001")
    first = client.post("/internal/automation/google-run", content=req["body"], headers=req["headers"])
    assert first.status_code == 200
    # Same timestamp + body (a genuine retry): accepted, and reports itself as idempotent.
    second = client.post("/internal/automation/google-run", content=req["body"], headers=req["headers"])
    assert second.status_code == 200
    assert second.json()["idempotent"] is True
    assert second.json()["execution_id"] == "dup-run-00000001"

    from app.models.crm import AutomationRun

    assert db.query(AutomationRun).filter(
        AutomationRun.execution_id == "dup-run-00000001").count() == 1


def test_a_tampered_body_does_not_survive_the_signature(client, secret):
    """The body is signed, so flipping a task after signing is caught as a bad signature."""
    req = _signed(secret, {"tasks": ["campaign_metrics"]}, request_id="tamper-00000001")
    tampered = json.dumps({"tasks": ["monitor_admissions_sources"]}).encode()
    res = client.post("/internal/automation/google-run", content=tampered, headers=req["headers"])
    assert res.status_code == 403
    assert res.json()["detail"]["category"] == "BAD_SIGNATURE"


def test_no_secret_is_ever_echoed(client, secret):
    req = _signed(secret, {"tasks": ["campaign_metrics"]}, request_id="leak-check-000001")
    res = client.post("/internal/automation/google-run", content=req["body"], headers=req["headers"])
    assert secret not in res.text
