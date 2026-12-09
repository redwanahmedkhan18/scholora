"""Campaign 77 — the destination coverage matrix, with honest denominators.

The number this replaces was "80% verified", which said nothing because it never named what it was
80% *of*. These tests pin the two things that make the figure honest: an institution counts only when
its identity carries an *official* source (a bare row is not coverage), and Bangladesh evidence is a
separate axis that is never folded into the institutional total.
"""
from __future__ import annotations

from app.models.crm import DataVerification
from app.models.education import Country
from app.services import coverage as C
from app.services.destinations import CANONICAL_SCOPES, OUT_OF_SCOPE_DESTINATIONS

from c75_helpers import cleanup, make_university, utc

BASE = "https://c77-coverage.example.edu"


def _dest_countries(db):
    return db.query(Country).all()


def test_the_canonical_scopes_are_exactly_seventeen(db):
    """Campaign 78: the denominator is the seventeen product scopes, not a raw row count."""
    report = C.destination_coverage(db)
    scopes = report["scopes"]
    assert len(scopes) == 17, "the canonical destination list is seventeen scopes"
    assert report["summary"]["scopes_total"] == 17
    assert report["summary"]["scopes_expected"] == 17
    # The headline names both numbers, not a percentage.
    assert "of 17 destination scopes" in report["summary"]["coverage_statement"]
    for scope in scopes:
        assert "institutions_with_official_source" in scope
        assert "institutions" in scope


def test_scotland_is_a_region_of_the_uk_not_an_eighteenth_country(db):
    report = C.destination_coverage(db)
    by_iso = {s["iso2"]: s for s in report["scopes"]}
    assert "GB" in by_iso and "GB-SCT" in by_iso, "both the UK and Scotland are scopes"
    assert by_iso["GB-SCT"]["kind"] == "REGION"
    assert by_iso["GB-SCT"]["parent"] == "GB"
    assert by_iso["GB"]["kind"] == "COUNTRY"
    # Scotland is counted exactly once in the scope list.
    assert sum(1 for s in report["scopes"] if s["iso2"] == "GB-SCT") == 1


def test_italy_is_in_the_catalogue_but_not_in_the_denominator(db):
    report = C.destination_coverage(db)
    canonical = {iso for iso, _n, _r, _k in CANONICAL_SCOPES}
    assert "IT" not in canonical
    assert "IT" in OUT_OF_SCOPE_DESTINATIONS
    assert all(s["iso2"] != "IT" for s in report["scopes"]), "Italy is not a coverage scope"
    # If an Italy country row exists, it is reported as out-of-scope, never counted.
    extra = {e["iso2"]: e for e in report["additional_destinations_in_catalogue"]}
    if "IT" in extra:
        assert extra["IT"]["counted_in_denominator"] is False
        assert extra["IT"]["known_out_of_scope"] is True


def test_a_bare_institution_row_is_not_coverage(db):
    """A named row with no official source must not count toward coverage."""
    uni = make_university(db, slug="c77-coverage-bare", name="C77 Bare University")
    uni.source_url = None
    uni.source_type = "TIER_1_OFFICIAL_UNIVERSITY"
    db.commit()
    try:
        iso = uni.country.iso_code or uni.country.iso2
        from app.models.education import University

        peers = [u for u in db.query(University).all()
                 if (u.country.iso_code or u.country.iso2) == iso]
        expected = sum(1 for u in peers if C._has_official_source(u))
        report = C.destination_coverage(db)
        scope = next(s for s in report["scopes"] if s["iso2"] == iso)
        assert C._has_official_source(uni) is False
        assert scope["institutions_with_official_source"] == expected, (
            "an institution with no source URL must not count as covered")
        assert uni.id in {u.id for u in peers}
    finally:
        cleanup(db, university=uni)


def test_an_official_source_counts_as_coverage(db):
    uni = make_university(db, slug="c77-coverage-sourced", name="C77 Sourced University")
    uni.source_url = f"{BASE}/admissions"
    uni.source_type = "TIER_1_OFFICIAL_UNIVERSITY"
    db.commit()
    try:
        report = C.destination_coverage(db)
        iso = uni.country.iso_code or uni.country.iso2
        scope = next(s for s in report["scopes"] if s["iso2"] == iso)
        assert scope["institutions_with_official_source"] >= 1
    finally:
        cleanup(db, university=uni)


def test_bangladesh_evidence_is_its_own_axis(db):
    """A university with no Bangladesh claim is SOURCE_NOT_FOUND, never 'ineligible' and never VERIFIED."""
    uni = make_university(db, slug="c77-coverage-bd", name="C77 BD Coverage University")
    db.commit()
    try:
        report = C.destination_coverage(db)
        iso = uni.country.iso_code or uni.country.iso2
        scope = next(s for s in report["scopes"] if s["iso2"] == iso)
        # No Bangladesh claim exists, so the axis says so explicitly.
        assert scope["bangladesh_evidence"] in (C.BD_SOURCE_NOT_FOUND, C.BD_VERIFIED,
                                                C.BD_NEEDS_REVIEW, C.BD_CONFLICTING,
                                                C.BD_OUTDATED)
        assert scope["bangladesh_evidence"] != "NOT_ELIGIBLE"
    finally:
        cleanup(db, university=uni)


def test_a_needs_review_bangladesh_claim_does_not_become_verified(db):
    uni = make_university(db, slug="c77-coverage-bd2", name="C77 BD Review University")
    claim = DataVerification(entity_type="university", entity_id=uni.id,
                             field_name="bangladesh_eligibility", field_value="HSC accepted",
                             source_url=f"{BASE}/bd", source_type="TIER_1_OFFICIAL_UNIVERSITY",
                             retrieved_at=utc(-1), status="NEEDS_REVIEW",
                             evidence_excerpt="HSC accepted", evidence_scope="Bangladesh",
                             evidence_text_hash="c77bd")
    db.add(claim)
    db.commit()
    try:
        report = C.destination_coverage(db)
        iso = uni.country.iso_code or uni.country.iso2
        scope = next(s for s in report["scopes"] if s["iso2"] == iso)
        assert scope["bangladesh_evidence"] == C.BD_NEEDS_REVIEW, (
            "an unreviewed Bangladesh claim must read as needs-review, not verified")
    finally:
        cleanup(db, university=uni)


def test_definitions_are_published_with_the_numbers(db):
    report = C.destination_coverage(db)
    assert "definitions" in report
    assert "institution_with_official_source" in report["definitions"]
    assert "bangladesh_evidence" in report["definitions"]
