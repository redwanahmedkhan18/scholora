"""Campaign 25B — the same guarantees in every destination, proved by parametrisation.

The engineering fixes of Campaigns 24–25B are only worth having if they hold *everywhere*. A
Glasgow-only fix would be a country-specific hack with extra steps, so each rule below runs against
four structurally different destinations: Germany (single country, one institution), the United
Kingdom (country with a Scotland region), Japan (the deep catalogue) and the United States (the
destination with the third-party-source problem).

Everything here is a fixture with an obviously synthetic name and a fixture reviewer. No real
institution is approved by these tests.
"""
from __future__ import annotations

from datetime import datetime

import pytest
from app.core import verification_policy as policy
from app.core.database import SessionLocal
from app.models.crm import DataVerification, KnowledgeChunk
from app.models.education import Country, University, UniversityAlias
from app.services import assistant_engine, retrieval, review

T = "TIER_1_OFFICIAL_UNIVERSITY"
REVIEWER = "fixture-reviewer@example.test"

#: (ISO country code, region ISO code or None, slug, name)
DESTINATIONS = [
    ("DE", None, "parity-de-university", "Parity DE University"),
    ("GB", "GB-SCT", "parity-scotland-university", "Parity Scotland University"),
    ("JP", None, "parity-jp-university", "Parity JP University"),
    ("US", None, "parity-us-university", "Parity US University"),
]


@pytest.fixture()
def db():
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()


def _make(db, iso: str, region_iso: str | None, slug: str, name: str) -> University:
    country = db.query(Country).filter(Country.iso2 == iso).first()
    if country is None:
        pytest.skip(f"{iso} is not seeded in this database")
    region = None
    if region_iso:
        region = db.query(Country).filter(Country.iso_code == region_iso).first()
        if region is None:
            pytest.skip(f"{region_iso} is not seeded in this database")
    row = University(
        country_id=country.id, region_id=region.id if region else None, name=name, slug=slug,
        city="Fixture City", campus="Fixture Campus", website=f"https://{slug}.example.edu",
        source_url=f"https://{slug}.example.edu", source_type=T, confidence="NEEDS_REVIEW",
        verified_by="Sample dataset - replace with a verified source extract",
        review_due_at=datetime(2030, 1, 1), is_published=True, faqs=[], partner_status="PROSPECT",
        is_featured=False, priority=0, noindex=False, institution_type="PUBLIC",
        overview=f"{name} is a synthetic fixture for the cross-destination parity tests.")
    db.add(row)
    db.flush()
    return row


def _claim(db, uni, field, value):
    row = DataVerification(entity_type="university", entity_id=uni.id, field_name=field,
                           field_value=value, source_url=f"https://{uni.slug}.example.edu/{field}",
                           source_type=T, retrieved_at=datetime(2026, 12, 1), status="NEEDS_REVIEW")
    db.add(row)
    db.flush()
    return row


def _drop(db, *unis):
    for uni in unis:
        db.query(KnowledgeChunk).filter(KnowledgeChunk.entity_type == "university",
                                        KnowledgeChunk.entity_id == uni.id).delete()
        db.query(DataVerification).filter(DataVerification.entity_id == uni.id).delete()
        db.query(UniversityAlias).filter(UniversityAlias.university_id == uni.id).delete()
        db.delete(uni)
    db.commit()


@pytest.mark.parametrize("iso,region_iso,slug,name", DESTINATIONS)
def test_identity_and_scope_are_destination_independent(db, iso, region_iso, slug, name):
    """An institution is owned by its country and (optionally) tagged to its region."""
    uni = _make(db, iso, region_iso, slug, name)
    db.commit()
    try:
        country = db.get(Country, uni.country_id)
        assert country.iso2 == iso
        if region_iso:
            region = db.get(Country, uni.region_id)
            assert region.iso_code == region_iso
            assert region.parent_country_id == country.id, "a region's parent is its sovereign country"
            assert region.iso2 is None, "a region never carries a sovereign code"
        else:
            assert uni.region_id is None
    finally:
        _drop(db, uni)


@pytest.mark.parametrize("iso,region_iso,slug,name", DESTINATIONS)
def test_a_pending_claim_withholds_and_a_retired_observation_does_not(db, iso, region_iso, slug, name):
    """The RETIRED rule is not a Glasgow rule: it holds in every destination."""
    uni = _make(db, iso, region_iso, slug, name)
    name_claim = _claim(db, uni, "official_name", name)
    site_claim = _claim(db, uni, "website", f"https://{slug}.example.edu")
    absence = _claim(db, uni, "bangladesh_eligibility", "BANGLADESH_ELIGIBILITY_NOT_VERIFIED")
    db.commit()
    try:
        review.resolve_field(db, name_claim, status="VERIFIED", actor_email=REVIEWER)
        review.resolve_field(db, site_claim, status="VERIFIED", actor_email=REVIEWER)
        db.commit()
        # Campaign 27: a cohort condition is derived on its own axis, so an undecided eligibility
        # observation neither withholds the institution nor certifies anybody. Both halves are
        # asserted per destination, because this must not become a rule that varies by country.
        derivation = review.explain_entity_state(db, "university", uni.id)
        assert derivation["state"] == "VERIFIED", derivation
        assert derivation["supplementary"] == {"bangladesh_eligibility": "NEEDS_REVIEW"}
        assert uni.id not in policy.verified_field_values(db, "bangladesh_eligibility"), (
            "an undecided observation must never be read as an eligibility finding")

        result = review.retire_field(db, absence, actor_email=REVIEWER,
                                     note="observation, not a claim")
        db.commit()
        db.refresh(uni)
        # Retirement is housekeeping here: it removes an observation that was never evidence, and it
        # must not read as an approval of anything.
        assert result["promoted_by_absence"] is False
        assert review.explain_entity_state(db, "university", uni.id)["state"] == "VERIFIED"
        assert uni.id not in policy.verified_field_values(db, "bangladesh_eligibility")
    finally:
        _drop(db, uni)


@pytest.mark.parametrize("iso,region_iso,slug,name", DESTINATIONS)
def test_bangladesh_is_never_inferred_from_international_admissions(db, iso, region_iso, slug, name):
    """No destination gets a Bangladesh answer without a Bangladesh claim."""
    from app.services import bangladesh

    uni = _make(db, iso, region_iso, slug, name)
    claim = _claim(db, uni, "admissions_page", f"https://{slug}.example.edu/admissions")
    db.commit()
    try:
        review.resolve_field(db, claim, status="VERIFIED", actor_email=REVIEWER)
        db.commit()
        state = bangladesh.eligibility(db, university_id=uni.id)
        assert state["status"] == bangladesh.BANGLADESH_ELIGIBILITY_NOT_VERIFIED
        assert state["verified"] is False
    finally:
        _drop(db, uni)


@pytest.mark.parametrize("iso,region_iso,slug,name", DESTINATIONS)
def test_isolation_between_two_institutions_in_the_same_destination(db, iso, region_iso, slug, name):
    """A verified neighbour must never answer for the institution the student named."""
    from app.services import assistant

    first = _make(db, iso, region_iso, slug, name)
    second = _make(db, iso, region_iso, f"{slug}-neighbour", f"{name} Neighbour")
    good = _claim(db, first, "official_name", name)
    _claim(db, second, "official_name", f"{name} Neighbour")
    db.commit()
    try:
        review.resolve_field(db, good, status="VERIFIED", actor_email=REVIEWER)
        db.commit()
        retrieval.rebuild_index(db, embed=False)

        answer = assistant_engine.ask(db, f"Is {name} Neighbour accepting students?")
        assert answer["grounded"] is False
        assert answer["sources"] == []
        assert f"{name} Neighbour" in answer["answer"]
        assert name + " " not in answer["answer"] or f"{name} Neighbour" in answer["answer"]

        named = assistant.institution_for_question(db, f"Is {name} Neighbour accepting students?")
        assert named is not None and named.id == second.id
    finally:
        _drop(db, first, second)


@pytest.mark.parametrize("iso,region_iso,slug,name", DESTINATIONS)
def test_a_verified_claim_outranks_a_stale_column_in_the_payload(db, iso, region_iso, slug, name):
    """A student sees the value a reviewer approved, not whatever the column happens to hold.

    Measured (Campaign 25B): Ritsumeikan's register certified ``PRIVATE`` while the stored column
    still held the demonstration default ``PUBLIC``, and the serializer printed the column.
    """
    from app.api import serializers

    uni = _make(db, iso, region_iso, slug, name)          # column default is PUBLIC
    claim = _claim(db, uni, "institution_type", "PRIVATE")
    db.commit()
    try:
        assert serializers.verified_institution_type(uni) is None, (
            "an unverified claim must not surface as a type")
        review.resolve_field(db, claim, status="VERIFIED", actor_email=REVIEWER)
        db.commit()
        assert uni.institution_type == "PUBLIC"
        assert serializers.verified_institution_type(uni) == "PRIVATE", (
            "the payload must carry the approved value, not the stale column")
    finally:
        _drop(db, uni)


@pytest.mark.parametrize("iso,region_iso,slug,name", DESTINATIONS)
def test_admissions_levels_stay_separate_in_every_destination(db, iso, region_iso, slug, name):
    """Undergraduate and graduate destinations are distinct and level-scoped, whatever the country."""
    from app.services import admissions

    uni = _make(db, iso, region_iso, slug, name)
    under = _claim(db, uni, "admissions_page_undergraduate", f"https://{slug}.example.edu/ug")
    grad = _claim(db, uni, "admissions_page_graduate", f"https://{slug}.example.edu/pg")
    db.commit()
    try:
        review.resolve_field(db, under, status="VERIFIED", actor_email=REVIEWER)
        review.resolve_field(db, grad, status="VERIFIED", actor_email=REVIEWER)
        db.commit()
        links = {link["level"]: link["url"] for link in admissions.admissions_links(db, uni.id)}
        assert links.get("undergraduate") == f"https://{slug}.example.edu/ug"
        assert links.get("graduate") == f"https://{slug}.example.edu/pg"
        assert links["undergraduate"] != links["graduate"]
    finally:
        _drop(db, uni)
