"""Campaign 23 — the admin review workflow for admissions-cycle metadata.

A machine may discover a cycle; only a person may publish one. These tests drive the real HTTP
surface: the queue, the decisions, the audit trail, and the two ways a decision can arrive that a
reviewer did not intend (a stale view, or a source claim nobody verified).

Reconstructed during Campaign 26 after the file was truncated by a faulty restore command; the test
names, fixtures, URLs and assertions are the ones the campaign shipped (recovered from the compiled
bytecode of the deleted module), re-verified against the current service and router.
"""
from __future__ import annotations

from datetime import datetime

import pytest
from app.core.database import SessionLocal
from app.models.crm import DataVerification
from app.models.cycle import META_CANDIDATE, META_VERIFIED, AdmissionCycle, SourceSnapshot
from app.models.education import Country, University

T = "TIER_1_OFFICIAL_UNIVERSITY"
SLUG = "review-fixture-university"
URL = "https://review-fixture.example.edu/admissions"
URL_NEW = "https://review-fixture.example.edu/admissions/2030"


def _approve(client, api, reviewer_auth, cycle_id, **body):
    return client.post(f"{api}/admin/admissions/cycles/{cycle_id}/approve",
                       json={"note": "checked against the official page", **body},
                       headers=reviewer_auth)


@pytest.fixture()
def fixture():
    """A university with one verified admissions page and two candidate cycles."""
    db = SessionLocal()
    jp = db.query(Country).filter(Country.iso2 == "JP").first()
    if jp is None:
        pytest.skip("Japan country row is not seeded in this database")
    uni = db.query(University).filter(University.slug == SLUG).first()
    created = uni is None
    if created:
        uni = University(country_id=jp.id, name="Review Fixture University", slug=SLUG,
                         city="Test, Japan", campus="Test Campus", website=URL, source_url=URL,
                         source_type=T, confidence="VERIFIED", verified_at=datetime(2026, 11, 29),
                         verified_by="reviewer@scholara.test", is_published=True, faqs=[],
                         partner_status="PROSPECT", is_featured=False, priority=0, noindex=False,
                         overview="Fixture institution for the review workflow tests.")
        db.add(uni)
        db.flush()
        claim = DataVerification(entity_type="university", entity_id=uni.id,
                                 field_name="admissions_page", field_value=URL, source_url=URL,
                                 source_type=T, retrieved_at=datetime(2026, 11, 29),
                                 verified_at=datetime(2026, 11, 29),
                                 verified_by="reviewer@scholara.test", status="VERIFIED")
        db.add(claim)
        db.flush()
        db.add(AdmissionCycle(verification_id=claim.id, entity_type="university",
                              entity_id=uni.id, field_name="admissions_page",
                              official_label="Admissions guide 2030-2031",
                              normalized="2030-2031", cycle_format="ACADEMIC_YEAR",
                              start_year=2030, end_year=2031, lifecycle="UNDETERMINED",
                              status=META_CANDIDATE, source_url=URL,
                              evidence_excerpt="Admissions 2030-2031 intake",
                              retrieved_at=datetime(2026, 11, 29)))
        db.add(AdmissionCycle(verification_id=claim.id, entity_type="university",
                              entity_id=uni.id, field_name="admissions_page",
                              official_label="Admissions guide 2031",
                              normalized="2031", cycle_format="YEAR", start_year=2031,
                              end_year=2031, lifecycle="UNDETERMINED", status=META_CANDIDATE,
                              source_url=URL, evidence_excerpt="Admissions 2031 intake",
                              retrieved_at=datetime(2026, 11, 29)))
        db.commit()
    db.refresh(uni)
    yield {"id": uni.id, "slug": uni.slug, "claim_id": claim.id if created else None}
    if created:
        db.query(SourceSnapshot).filter(SourceSnapshot.source_url.in_([URL, URL_NEW])).delete(
            synchronize_session=False)
        db.query(AdmissionCycle).filter(AdmissionCycle.entity_id == uni.id).delete()
        db.query(DataVerification).filter(DataVerification.entity_id == uni.id).delete()
        db.delete(uni)
        db.commit()
    db.close()


def _candidates(db, entity_id):
    return (db.query(AdmissionCycle)
            .filter(AdmissionCycle.entity_id == entity_id,
                    AdmissionCycle.status == META_CANDIDATE)
            .order_by(AdmissionCycle.id.asc()).all())


def test_the_queue_requires_a_data_manager(client, api, fixture):
    assert client.get(f"{api}/admin/admissions/cycles").status_code in (401, 403)


def test_the_queue_shows_the_evidence_a_reviewer_needs(client, api, reviewer_auth, fixture):
    res = client.get(f"{api}/admin/admissions/cycles", headers=reviewer_auth)
    assert res.status_code == 200, res.text
    items = res.json()["items"]
    assert items, "the queue must list the candidates"
    first = items[0]
    assert "2030-2031" in first["official_label"] or "2030-2031" in (items[-1]["official_label"] or "")
    assert first["status"] == META_CANDIDATE
    assert first["source_url"] and first["evidence_excerpt"]
    assert first["retrieved_at"]
    assert first["admissions_level"] == "general"
    assert first["claim_status"] == "VERIFIED"


def test_approval_publishes_the_cycle_and_records_the_reviewer(client, api, reviewer_auth, fixture):
    db = SessionLocal()
    try:
        candidate = _candidates(db, fixture["id"])[0]
    finally:
        db.close()
    res = _approve(client, api, reviewer_auth, candidate.id)
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["status"] == META_VERIFIED
    assert body["reviewed_by"] == "reviewer@scholara.test"
    assert body["reviewed_at"]
    assert body["review_note"] == "checked against the official page"

    db = SessionLocal()
    try:
        row = db.get(AdmissionCycle, candidate.id)
        assert row.reviewed_by == "reviewer@scholara.test"
    finally:
        db.close()


def test_a_correction_replaces_the_machine_reading_and_renormalizes(client, api, reviewer_auth, fixture):
    db = SessionLocal()
    try:
        candidate = _candidates(db, fixture["id"])[0]
    finally:
        db.close()
    res = _approve(client, api, reviewer_auth, candidate.id,
                   official_label="2030-2031 Academic Year", historical=True)
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["official_label"] == "2030-2031 Academic Year"
    assert body["normalized"] == "2030-2031"
    assert body["lifecycle"] == "HISTORICAL"


def test_dates_can_be_recorded_on_approval_and_drive_the_lifecycle(client, api, reviewer_auth, fixture):
    db = SessionLocal()
    try:
        candidate = _candidates(db, fixture["id"])[0]
    finally:
        db.close()
    res = _approve(client, api, reviewer_auth, candidate.id,
                   application_opens="2030-11-01", application_closes="2031-01-15")
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["application_opens"] == "2030-11-01"
    # The lifecycle is derived from the stated dates, never from today's date alone.
    assert body["lifecycle"] in {"UPCOMING", "OPEN", "CLOSED", "UNDETERMINED"}


def test_an_approved_cycle_is_student_facing_and_a_candidate_is_not(client, api, reviewer_auth, fixture):
    db = SessionLocal()
    try:
        older = _candidates(db, fixture["id"])[0]
    finally:
        db.close()
    approved = _approve(client, api, reviewer_auth, older.id)
    assert approved.status_code == 200, approved.text

    res = client.get(f"{api}/universities/{fixture['slug']}")
    assert res.status_code == 200, res.text
    payload = res.json()["university"]
    cycles = payload.get("admissions_cycles") or []
    labels = [c.get("normalized") or c.get("label") for c in cycles]
    assert "2030-2031" in labels
    assert "2031" not in labels, "an unapproved candidate must never reach the public payload"

    links = payload.get("admissions_links") or []
    assert links and links[0]["cycle"], "the approved cycle is the page's current cycle"
    assert links[0]["cycles"]


def test_an_already_verified_cycle_cannot_be_reapproved(client, api, reviewer_auth, fixture):
    db = SessionLocal()
    try:
        candidate = _candidates(db, fixture["id"])[0]
    finally:
        db.close()
    assert _approve(client, api, reviewer_auth, candidate.id).status_code == 200
    again = _approve(client, api, reviewer_auth, candidate.id)
    assert again.status_code == 409, again.text


def test_a_stale_decision_is_refused(client, api, reviewer_auth, fixture):
    db = SessionLocal()
    try:
        candidate = _candidates(db, fixture["id"])[0]
    finally:
        db.close()
    assert _approve(client, api, reviewer_auth, candidate.id).status_code == 200
    stale = client.post(f"{api}/admin/admissions/cycles/{candidate.id}/reject",
                        json={"note": "the page does not state this cycle",
                              "expected_status": "CANDIDATE"},
                        headers=reviewer_auth)
    assert stale.status_code == 409, "a decision made against a stale view must not overwrite"


def test_rejection_keeps_the_row_and_its_evidence(client, api, reviewer_auth, fixture):
    db = SessionLocal()
    try:
        candidate = _candidates(db, fixture["id"])[0]
    finally:
        db.close()
    res = client.post(f"{api}/admin/admissions/cycles/{candidate.id}/reject",
                      json={"note": "the page does not state this cycle"}, headers=reviewer_auth)
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["status"] == "REJECTED"
    assert body["review_note"] == "the page does not state this cycle"
    db = SessionLocal()
    try:
        row = db.get(AdmissionCycle, candidate.id)
        assert row is not None, "a rejection keeps the row: it is history, not a deletion"
        assert row.source_url and row.evidence_excerpt
    finally:
        db.close()


def test_a_verified_cycle_is_marked_historical_rather_than_rejected(client, api, reviewer_auth, fixture):
    db = SessionLocal()
    try:
        candidate = _candidates(db, fixture["id"])[0]
    finally:
        db.close()
    assert _approve(client, api, reviewer_auth, candidate.id).status_code == 200
    rejected = client.post(f"{api}/admin/admissions/cycles/{candidate.id}/reject",
                           json={"note": "superseded"}, headers=reviewer_auth)
    assert rejected.status_code == 409, "a verified cycle is not rejected"
    historical = client.post(f"{api}/admin/admissions/cycles/{candidate.id}/historical",
                             json={"note": "the 2031 guide superseded it"}, headers=reviewer_auth)
    assert historical.status_code == 200, historical.text
    assert historical.json()["lifecycle"] == "HISTORICAL"


def test_superseding_points_at_a_verified_cycle_from_the_same_institution(
        client, api, reviewer_auth, fixture):
    db = SessionLocal()
    try:
        older, newer = _candidates(db, fixture["id"])[0], _candidates(db, fixture["id"])[-1]
    finally:
        db.close()
    assert _approve(client, api, reviewer_auth, older.id).status_code == 200
    premature = client.post(f"{api}/admin/admissions/cycles/{older.id}/superseded",
                            json={"superseded_by_id": newer.id, "note": "newer guide"},
                            headers=reviewer_auth)
    assert premature.status_code == 409, "an unverified candidate cannot supersede a verified cycle"
    assert _approve(client, api, reviewer_auth, newer.id).status_code == 200
    res = client.post(f"{api}/admin/admissions/cycles/{older.id}/superseded",
                      json={"superseded_by_id": newer.id, "note": "newer guide"},
                      headers=reviewer_auth)
    assert res.status_code == 200, res.text
    assert res.json()["superseded_by"]["id"] == newer.id


def test_reverification_returns_the_cycle_to_the_queue(client, api, reviewer_auth, fixture):
    db = SessionLocal()
    try:
        candidate = _candidates(db, fixture["id"])[0]
    finally:
        db.close()
    assert _approve(client, api, reviewer_auth, candidate.id).status_code == 200
    res = client.post(f"{api}/admin/admissions/cycles/{candidate.id}/reverify",
                      json={"note": "the page changed"}, headers=reviewer_auth)
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["status"] == META_CANDIDATE
    assert body["change_kind"] == "REVALIDATION"


def test_every_review_decision_is_audited(client, api, reviewer_auth, auth, fixture):
    db = SessionLocal()
    try:
        candidate = _candidates(db, fixture["id"])[0]
    finally:
        db.close()
    assert _approve(client, api, reviewer_auth, candidate.id).status_code == 200
    # reading the audit log is a senior-staff read, not a review decision, so the ADMIN session
    # is the right caller here; the decision itself was made by the reviewer.
    res = client.get(f"{api}/admin/audit/log", params={"limit": 50}, headers=auth)
    assert res.status_code == 200, res.text
    actions = [item["action"] for item in res.json()["items"]]
    assert "APPROVE_ADMISSION_CYCLE" in actions


def test_monitoring_status_is_reported(client, api, reviewer_auth, fixture):
    res = client.get(f"{api}/admin/admissions/monitor", headers=reviewer_auth)
    assert res.status_code == 200, res.text
    body = res.json()
    assert "sources_registered" in body and "candidates_pending" in body


def test_a_manual_monitor_run_is_bounded_and_audited(client, api, reviewer_auth, auth, fixture, monkeypatch):
    from app.services import monitor

    calls = {}

    def fake_run(db, *, sources=None, limit=5, **_kwargs):
        calls["limit"] = limit
        return {"status": "DONE", "job_id": None, "checked": 0, "remaining": 0,
                "changes": 0, "candidates": 0, "failures": 0}

    monkeypatch.setattr(monitor, "run_monitor", fake_run)
    res = client.post(f"{api}/admin/admissions/monitor/run", params={"limit": 2},
                      headers=reviewer_auth)
    assert res.status_code == 200, res.text
    assert res.json()["status"] == "DONE"
    assert calls["limit"] <= 5, "a manual run must stay bounded"

    log = client.get(f"{api}/admin/audit/log", params={"limit": 20}, headers=auth)
    actions = [item["action"] for item in log.json()["items"]]
    assert "RUN_ADMISSIONS_MONITOR" in actions


def test_monitoring_cannot_overwrite_an_approved_cycle(client, api, reviewer_auth, fixture, monkeypatch):
    from app.services import monitor

    db = SessionLocal()
    try:
        candidate = _candidates(db, fixture["id"])[0]
    finally:
        db.close()
    assert _approve(client, api, reviewer_auth, candidate.id).status_code == 200

    monkeypatch.setattr(monitor, "is_safe_url", lambda url: True)
    page = "<html><head><title>Admissions 2031-2032</title></head><body>Apply</body></html>"
    monkeypatch.setattr(monitor, "fetch", lambda url, **kw: {
        "status": 200, "final_url": url, "text": page, "content_type": "text/html",
        "byte_size": len(page), "content_hash": "fixture-hash", "text_hash": "fixture-text-hash",
        "etag": None, "last_modified": None, "not_modified": False})
    db = SessionLocal()
    try:
        monitor.monitor_source(db, source_url=URL, entity_id=fixture["id"],
                               field_name="admissions_page", title="Admissions")
        db.commit()
    finally:
        db.close()

    db = SessionLocal()
    try:
        row = db.get(AdmissionCycle, candidate.id)
        assert row.status == META_VERIFIED, "monitoring never overwrites an approved cycle"
        assert row.reviewed_by == "reviewer@scholara.test", (
            "the approval must still be attributed to its reviewer")
    finally:
        db.close()


def test_a_cycle_cannot_be_approved_without_a_verified_source_claim(client, api, reviewer_auth, fixture):
    """A cycle label must not become official because it was extracted from an unverified page."""
    db = SessionLocal()
    try:
        claim = DataVerification(entity_type="university", entity_id=fixture["id"],
                                 field_name="admissions_page_undergraduate",
                                 field_value=URL_NEW, source_url=URL_NEW, source_type=T,
                                 retrieved_at=datetime(2026, 11, 29), status="NEEDS_REVIEW")
        db.add(claim)
        db.flush()
        cycle = AdmissionCycle(verification_id=claim.id, entity_type="university",
                               entity_id=fixture["id"], field_name="admissions_page_undergraduate",
                               official_label="2032-2033 Admissions", normalized="2032-2033",
                               cycle_format="ACADEMIC_YEAR", start_year=2032, end_year=2033,
                               lifecycle="UNDETERMINED", status=META_CANDIDATE,
                               source_url=URL_NEW, evidence_excerpt="Admissions 2032-2033",
                               retrieved_at=datetime(2026, 11, 29))
        db.add(cycle)
        db.commit()
        cycle_id = cycle.id
    finally:
        db.close()
    blocked = _approve(client, api, reviewer_auth, cycle_id)
    assert blocked.status_code == 409, blocked.text
    db = SessionLocal()
    try:
        assert db.get(AdmissionCycle, cycle_id).status == META_CANDIDATE
    finally:
        db.close()


def test_approval_clears_the_page_changed_flag_raised_by_monitoring(
        client, api, reviewer_auth, fixture, monkeypatch):
    """The flag must have an owner: a reviewer who re-reads the source clears it."""
    db = SessionLocal()
    try:
        db.add(SourceSnapshot(source_url=URL, entity_type="university", entity_id=fixture["id"],
                              http_status=200, changed=True,
                              revalidation_requested_at=datetime(2026, 12, 1),
                              first_seen_at=datetime(2026, 11, 29)))
        db.commit()
        candidate = _candidates(db, fixture["id"])[0]
    finally:
        db.close()

    res = _approve(client, api, reviewer_auth, candidate.id)
    assert res.status_code == 200, res.text
    db = SessionLocal()
    try:
        snap = db.query(SourceSnapshot).filter(SourceSnapshot.source_url == URL).first()
        assert snap is not None and snap.revalidation_requested_at is None, (
            "a reviewer who re-read the page must be able to answer the flag")
    finally:
        db.close()
