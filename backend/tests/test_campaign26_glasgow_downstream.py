"""Campaign 26 — what a Glasgow-shaped record does *before* and *after* a legitimate review.

The seven Glasgow claims are still `NEEDS_REVIEW`: no human DATA_MANAGER has decided them, and this
campaign does not decide them either. What it can prove is that the machinery either side of that
review behaves, so the review is the only thing left outstanding:

* **pending** — the record is present in the catalogue (it is published) but every trust-bearing
  answer says "not verified": no admissions links, `provenance.verified` false, no index entry, and
  Ask Scholara abstains rather than describing a university it cannot vouch for;
* **approved** — the same record, after the seven fields are decided by a named reviewer, becomes
  presentable: links appear, the index carries it, and the assistant answers *with a citation of the
  official page and no other institution's evidence*.

Every fixture here is synthetic and named so (``Glasgow Downstream University``,
``fixture-reviewer@example.test``). Nothing in this file is evidence about the real University of
Glasgow; the real claims remain queued for a person.
"""
from __future__ import annotations

from datetime import datetime

import pytest
from app.core import verification_policy as policy
from app.core.database import SessionLocal
from app.models.crm import AuditLog, DataVerification, KnowledgeChunk
from app.models.education import Country, University, UniversityAlias
from app.services import assistant_engine, retrieval, review

T = "TIER_1_OFFICIAL_UNIVERSITY"
REVIEWER = "fixture-reviewer@example.test"
BASE = "https://glasgow-downstream.example.edu"
OTHER_BASE = "https://edinburgh-downstream.example.edu"

#: The seven facts the Glasgow package asks a reviewer to decide, mirrored exactly.
FIELDS = [
    ("website", BASE),
    ("official_name", "Glasgow Downstream University"),
    ("admissions_page", f"{BASE}/international/"),
    ("admissions_page_undergraduate", f"{BASE}/undergraduate/apply/"),
    ("admissions_page_graduate", f"{BASE}/postgraduate/apply/"),
    ("established_year", "1451"),
    ("city", "Glasgow"),
]


@pytest.fixture()
def db():
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()


def _university(db, *, slug, name, city="Glasgow", website=BASE, iso2="GB",
                established_year=1451):
    country = db.query(Country).filter(Country.iso2 == iso2).first()
    if country is None:
        pytest.skip(f"{iso2} is not seeded in this database")
    row = University(country_id=country.id, name=name, slug=slug, city=city,
                     established_year=established_year,
                     campus=f"{city} campus", website=website,
                     source_url=f"{website}/", source_type=T, confidence="NEEDS_REVIEW",
                     verified_at=None, verified_by="Sample dataset - replace with a verified "
                                                  "source extract",
                     review_due_at=datetime(2030, 1, 1), is_published=True, faqs=[],
                     partner_status="PROSPECT", is_featured=False, priority=0, noindex=False,
                     institution_type="PUBLIC",
                     overview=f"{name} is a fixture used to prove the review boundary.",
                     international_website=f"{website}/international/")
    db.add(row)
    db.flush()
    return row


def _claims(db, uni, fields=FIELDS, base=BASE):
    rows = []
    for field, value in fields:
        row = DataVerification(entity_type="university", entity_id=uni.id, field_name=field,
                               field_value=value, source_url=value if value.startswith("http")
                               else f"{base}/",
                               source_type=T, retrieved_at=datetime(2026, 12, 1),
                               status="NEEDS_REVIEW")
        db.add(row)
        rows.append(row)
    db.flush()
    return rows


def _cleanup(db, *unis):
    for uni in unis:
        db.query(KnowledgeChunk).filter(KnowledgeChunk.entity_type == "university",
                                        KnowledgeChunk.entity_id == uni.id).delete()
        db.query(DataVerification).filter(DataVerification.entity_id == uni.id).delete()
        db.query(UniversityAlias).filter(UniversityAlias.university_id == uni.id).delete()
        db.delete(uni)
    db.commit()


def _approve_all(db, uni, *, via_http=None):
    """Decide every field the way a reviewer does - through the service, or through the API."""
    claims = (db.query(DataVerification)
              .filter(DataVerification.entity_id == uni.id)
              .order_by(DataVerification.id.asc()).all())
    for claim in claims:
        if via_http is not None:
            res = via_http(claim.id)
            assert res.status_code == 200, res.text
        else:
            review.resolve_field(db, claim, status="VERIFIED", actor_email=REVIEWER,
                                 note="read the page myself")
            db.commit()
    db.expire_all()
    return claims


# ------------------------------------------------------------------ pending
def test_a_pending_record_is_listed_but_never_presented_as_verified(client, api, db):
    uni = _university(db, slug="glasgow-downstream-university",
                      name="Glasgow Downstream University")
    _claims(db, uni)
    db.commit()
    try:
        detail = client.get(f"{api}/universities/{uni.slug}")
        assert detail.status_code == 200, detail.text
        payload = detail.json()["university"]
        assert payload["provenance"]["verified"] is False
        assert payload["provenance"]["verification_reason"]
        assert payload["admissions_links"] == [], (
            "an unverified record must not offer an admissions page")

        listing = client.get(f"{api}/universities", params={"q": "Glasgow Downstream"})
        assert listing.status_code == 200, listing.text
        items = listing.json()["items"]
        assert any(item["slug"] == uni.slug for item in items), "it is published, so it is listed"
        assert all(item["provenance"]["verified"] is False for item in items
                   if item["slug"] == uni.slug)
    finally:
        _cleanup(db, uni)


def test_a_pending_record_is_not_in_the_index_and_the_assistant_abstains(client, api, db):
    uni = _university(db, slug="glasgow-downstream-university",
                      name="Glasgow Downstream University")
    _claims(db, uni)
    db.commit()
    try:
        retrieval.rebuild_index(db, embed=False)
        # The index may hold the row (a rebuild is not a verification step) - what matters is that
        # retrieval refuses to serve it, because the read-time policy withholds the record.
        hits = retrieval.search(db, "Glasgow Downstream University admission requirements", limit=5)
        assert not any(hit.get("entity_id") == uni.id or hit.get("slug") == uni.slug
                       for hit in hits), [hit.get("slug") or hit.get("title") for hit in hits]

        answer = assistant_engine.ask(
            db, "What are the admissions requirements at Glasgow Downstream University?")
        assert answer["grounded"] is False
        assert answer["sources"] == []
        assert "Glasgow Downstream University" in answer["answer"]
        assert BASE not in answer["answer"], "no unverified URL may be quoted as evidence"
    finally:
        _cleanup(db, uni)


# ------------------------------------------------------------------ approved
def test_a_reviewed_record_becomes_presentable(client, api, db, reviewer_auth):
    uni = _university(db, slug="glasgow-downstream-university",
                      name="Glasgow Downstream University")
    _claims(db, uni)
    db.commit()
    try:
        _approve_all(db, uni, via_http=lambda claim_id: client.post(
            f"{api}/admin/verification/{claim_id}/resolve",
            json={"status": "VERIFIED", "note": "read the page myself"}, headers=reviewer_auth))
        detail = client.get(f"{api}/universities/{uni.slug}")
        payload = detail.json()["university"]
        assert payload["provenance"]["verified"] is True, payload["provenance"]
        assert payload["website"] == BASE
        assert payload["established_year"] == 1451
        assert payload["city"] == "Glasgow"
        links = payload["admissions_links"]
        assert links, "the approved admissions pages must be offered"
        levels = {link.get("level") for link in links}
        assert {"undergraduate", "graduate"} <= levels, links
        assert all(link["url"].startswith(BASE) for link in links)
        assert policy.evaluate_record(db, db.get(University, uni.id)).usable is True
    finally:
        _cleanup(db, uni)


def test_a_reviewed_record_is_indexed_and_cited(client, db):
    uni = _university(db, slug="glasgow-downstream-university",
                      name="Glasgow Downstream University")
    _claims(db, uni)
    db.commit()
    try:
        _approve_all(db, uni)
        retrieval.rebuild_index(db, embed=False)
        assert db.query(KnowledgeChunk).filter(
            KnowledgeChunk.entity_type == "university",
            KnowledgeChunk.entity_id == uni.id).count() >= 1

        answer = assistant_engine.ask(
            db, "What are the admissions requirements at Glasgow Downstream University?")
        assert answer["grounded"] is True, answer
        assert "Glasgow Downstream University" in answer["answer"]
        urls = {s.get("url") for s in answer["sources"]}
        assert urls, "a grounded answer must cite its source"
        assert all(str(url).startswith(BASE) for url in urls), urls
        assert OTHER_BASE not in str(answer)
    finally:
        _cleanup(db, uni)


def test_the_decisions_are_attributed_to_the_reviewer_in_the_audit_log(
        client, api, db, reviewer_auth):
    uni = _university(db, slug="glasgow-downstream-university",
                      name="Glasgow Downstream University")
    claims = _claims(db, uni)
    db.commit()
    headers = reviewer_auth
    before = (db.query(AuditLog)
              .filter(AuditLog.action == "RESOLVE_VERIFICATION",
                      AuditLog.entity_id == uni.id).count())
    try:
        for claim in claims:
            res = client.post(f"{api}/admin/verification/{claim.id}/resolve",
                              json={"status": "VERIFIED", "note": "read the page myself"},
                              headers=headers)
            assert res.status_code == 200, res.text
        db.expire_all()
        rows = db.query(DataVerification).filter(DataVerification.entity_id == uni.id).all()
        # The stamp is the identity of whoever actually decided, never a value from the request.
        assert {row.verified_by for row in rows} == {"reviewer@scholara.test"}
        entries = (db.query(AuditLog)
                   .filter(AuditLog.action == "RESOLVE_VERIFICATION",
                           AuditLog.entity_type == "university",
                           AuditLog.entity_id == uni.id).all())
        assert len(entries) - before == len(claims), (
            "each decision must leave its own audit entry")
        assert {entry.actor_email for entry in entries} == {"reviewer@scholara.test"}
    finally:
        db.query(AuditLog).filter(AuditLog.action == "RESOLVE_VERIFICATION",
                                  AuditLog.entity_id == uni.id).delete()
        _cleanup(db, uni)


def test_a_reviewed_institution_never_answers_for_a_pending_one(client, api, db):
    """Cross-institution leakage: an approved neighbour must not become another's evidence."""
    approved = _university(db, slug="glasgow-downstream-university",
                           name="Glasgow Downstream University")
    pending = _university(db, slug="edinburgh-downstream-university",
                          name="Edinburgh Downstream University", city="Edinburgh",
                          website=OTHER_BASE)
    _claims(db, approved)
    _claims(db, pending, base=OTHER_BASE,
            fields=[("official_name", "Edinburgh Downstream University"),
                    ("website", OTHER_BASE),
                    ("admissions_page", f"{OTHER_BASE}/apply/")])
    db.commit()
    try:
        _approve_all(db, approved)
        retrieval.rebuild_index(db, embed=False)

        answer = assistant_engine.ask(
            db, "Can I apply to Edinburgh Downstream University for a master's degree?")
        assert answer["grounded"] is False, answer
        assert answer["sources"] == []
        assert BASE not in answer["answer"], "the approved institution's URL leaked"
        assert "Edinburgh Downstream University" in answer["answer"]
    finally:
        _cleanup(db, approved, pending)
