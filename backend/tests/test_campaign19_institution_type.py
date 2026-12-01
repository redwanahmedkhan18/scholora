"""Campaign 19 — an institution's type is evidence, not a column default.

`institution_type` defaults to "PUBLIC" at the model level, so every importer-created row carries a
value no source ever stated. Campaign 18 stopped the answer renderer from printing it. This campaign
found the same default leaking through two further paths — the public API payload and the *index
chunk text* (which a student could be quoted verbatim) — and gated all three on one question: is
there an active VERIFIED claim for this field?

These tests pin all three surfaces, plus the withdrawal state, so a future change cannot quietly
re-open one of them.
"""
from __future__ import annotations

from datetime import datetime

import pytest
from app.core.database import SessionLocal
from app.core.verification_policy import verified_field_values
from app.models.crm import DataVerification
from app.models.education import Country, University
from app.services import assistant, retrieval

T = "TIER_1_OFFICIAL_UNIVERSITY"


@pytest.fixture()
def db():
    session = SessionLocal()
    jp = session.query(Country).filter(Country.iso2 == "JP").first()
    if jp is None:
        pytest.skip("Japan country row is not seeded in this database")
    made = []
    # claim = "VERIFIED" | "UNVERIFIED" | None (no claim at all, value comes from the default)
    for name, slug, claim in [
        ("Default Type University", "default-type-university", None),
        ("Verified National University", "verified-national-university", "VERIFIED"),
        ("Withdrawn Type University", "withdrawn-type-university", "UNVERIFIED"),
    ]:
        if session.query(University).filter(University.slug == slug).first():
            continue
        row = University(country_id=jp.id, name=name, slug=slug, city="Test, Japan",
                         campus="Test Campus, 1-1 Test, Japan",
                         website="https://example.ac.jp", source_url="https://example.ac.jp/about",
                         source_type=T, confidence="VERIFIED", verified_at=datetime(2026, 11, 29),
                         verified_by="reviewer@scholara.test", is_published=True, faqs=[],
                         partner_status="PROSPECT", is_featured=False, priority=0, noindex=False,
                         overview="A university used by the Campaign 19 regression tests.")
        session.add(row)
        session.flush()
        if claim:
            session.add(DataVerification(
                entity_type="university", entity_id=row.id, field_name="institution_type",
                field_value="PUBLIC", source_url="https://example.ac.jp/about", source_type=T,
                retrieved_at=datetime(2026, 11, 29),
                verified_at=datetime(2026, 11, 29) if claim == "VERIFIED" else None,
                verified_by="reviewer@scholara.test" if claim == "VERIFIED" else None,
                status=claim))
        made.append(row)
    session.commit()
    try:
        yield session
    finally:
        for row in made:
            session.query(DataVerification).filter(
                DataVerification.entity_id == row.id).delete()
            session.delete(row)
        session.commit()
        session.close()


def _tool_type(db, name):
    rows = assistant.search_universities(db, q=name, limit=1)
    return rows[0].get("institution_type") if rows else "NOT_FOUND"


def test_a_defaulted_type_is_not_exposed_by_the_tool(db):
    assert _tool_type(db, "Default Type University") is None


def test_a_defaulted_type_is_not_exposed_by_the_public_api(db):
    from app.api import serializers

    row = db.query(University).filter(University.slug == "default-type-university").first()
    payload = serializers.university(row)
    assert payload["institution_type"] is None, (
        "a column default is not provenance and must not reach an API consumer")


def test_a_defaulted_type_is_not_written_into_the_index(db):
    chunk = retrieval._chunk_for("university",
                                 db.query(University).filter(
                                     University.slug == "default-type-university").first(),
                                 set())
    assert "Institution type" not in chunk["content"], (
        "the chunk text can be quoted to a student, so a default must never enter it")


def test_a_verified_claim_is_exposed_everywhere(db):
    from app.api import serializers

    assert _tool_type(db, "Verified National University") == "PUBLIC"
    row = db.query(University).filter(University.slug == "verified-national-university").first()
    assert serializers.university(row)["institution_type"] == "PUBLIC"
    claim = (db.query(DataVerification)
             .filter(DataVerification.entity_id == row.id,
                     DataVerification.field_name == "institution_type").first())
    chunk = retrieval._chunk_for("university", row, {row.id})
    assert "Institution type: PUBLIC" in chunk["content"]
    assert verified_field_values(db, "institution_type")[row.id] == claim.field_value


def test_a_withdrawn_claim_is_not_exposed(db):
    from app.api import serializers

    row = db.query(University).filter(University.slug == "withdrawn-type-university").first()
    assert _tool_type(db, "Withdrawn Type University") is None
    assert serializers.university(row)["institution_type"] is None
    assert row.id not in verified_field_values(db, "institution_type"), (
        "the withdrawal row is kept for the audit trail but no longer asserts anything")
