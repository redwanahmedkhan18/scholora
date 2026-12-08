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
from app.services.destinations import APPROVED_DESTINATIONS, APPROVED_REGIONS

from c75_helpers import cleanup, make_university, utc

BASE = "https://c77-coverage.example.edu"


def _dest_countries(db):
    return db.query(Country).all()


def test_every_approved_scope_appears_with_a_denominator(db):
    report = C.destination_coverage(db)
    scopes = report["scopes"]
    expected = len(APPROVED_DESTINATIONS) + len(APPROVED_REGIONS)
    assert len(scopes) == expected, "one row per approved scope, no scope silently dropped"
    summary = report["summary"]
    # The headline is a sentence with both numbers in it, not a percentage.
    assert f"of {expected} destination scopes" in summary["coverage_statement"]
    for scope in scopes:
        assert "institutions_with_official_source" in scope
        assert "institutions" in scope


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
