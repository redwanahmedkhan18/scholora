"""Campaign 24 — global destination parity: one standard for every country.

These tests pin the properties that make the catalogue global rather than Japan-specific:

* every destination in scope exists exactly once, with Scotland as a *region* of the United Kingdom;
* an institution can be in Scotland without a duplicate country or institution record;
* a former name resolves to the current record (aliases) and never creates a second institution;
* Bangladesh eligibility is a separate, gated fact — never inferred from "international admissions
  are open";
* the admissions-cycle machinery behaves identically for a non-Japanese institution;
* research evidence produced outside a human review stays unverified.
"""
from __future__ import annotations

from datetime import datetime

import pytest
from app.core.database import SessionLocal
from app.models.crm import DataVerification
from app.models.cycle import META_CANDIDATE, META_VERIFIED, AdmissionCycle
from app.models.education import Country, Program, University, UniversityAlias
from app.services import admissions, assistant_engine, bangladesh, destinations, institutions

T = "TIER_1_OFFICIAL_UNIVERSITY"
REQUIRED = {
    "US": "United States", "GB": "United Kingdom", "CA": "Canada", "AU": "Australia",
    "IE": "Ireland", "DE": "Germany", "HU": "Hungary", "CY": "Cyprus", "SA": "Saudi Arabia",
    "NZ": "New Zealand", "JP": "Japan", "MY": "Malaysia", "KR": "South Korea", "ES": "Spain",
    "AE": "United Arab Emirates", "FI": "Finland",
}


@pytest.fixture()
def db():
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()


# ------------------------------------------------------------------ destinations
def test_every_destination_in_scope_exists_exactly_once(db):
    rows = {c.iso2: c for c in db.query(Country).filter(Country.kind == "COUNTRY").all()}
    missing = [iso for iso in REQUIRED if iso not in rows]
    assert not missing, f"destinations missing from the catalogue: {missing}"
    for iso in REQUIRED:
        assert rows[iso].iso_code == iso
    names = [c.name for c in db.query(Country).all()]
    assert len(names) == len(set(names)), "a destination must never be duplicated by name"


def test_scotland_is_a_region_of_the_uk_not_a_country(db):
    scotland = db.query(Country).filter(Country.iso_code == "GB-SCT").one()
    assert scotland.kind == "REGION"
    assert scotland.iso2 is None, "a region must not carry a sovereign ISO 3166-1 code"
    parent = db.get(Country, scotland.parent_country_id)
    assert parent is not None and parent.iso2 == "GB"
    # The same country must not be reachable as two sovereign destinations.
    assert db.query(Country).filter(Country.name == "Scotland", Country.kind == "COUNTRY").count() == 0


def test_ireland_and_northern_ireland_are_not_conflated(db):
    ireland = db.query(Country).filter(Country.iso2 == "IE").one()
    assert ireland.kind == "COUNTRY"
    # No destination row may claim Northern Ireland as Ireland; the UK owns it.
    assert db.query(Country).filter(Country.name.ilike("%northern ireland%")).count() == 0


def test_a_scottish_institution_stays_in_the_uk_and_is_found_by_region(db):
    scotland = db.query(Country).filter(Country.iso_code == "GB-SCT").one()
    uk = db.query(Country).filter(Country.iso2 == "GB").one()
    glasgow = db.query(University).filter(University.slug == "university-of-glasgow").first()
    if glasgow is None:
        pytest.skip("Glasgow is not in this catalogue")
    assert glasgow.country_id == uk.id, "ownership stays with the sovereign country"
    assert glasgow.region_id == scotland.id, "the region link is how a Scotland page filters"
    # Both scopes return the institution exactly once.
    from sqlalchemy import select

    in_uk = list(db.scalars(select(University).where(destinations.university_scope(db, uk))))
    in_scotland = list(db.scalars(select(University).where(
        destinations.university_scope(db, scotland))))
    assert in_uk.count(glasgow) == 1 and in_scotland.count(glasgow) == 1


def test_a_countrys_institution_count_matches_its_own_list(db):
    """A card that says "5 universities" over a list of four is a counting bug, not a rounding one.

    Scotland's institutions carry ``country_id = United Kingdom``, so adding the region's total to
    the parent counted the same record twice (the United Kingdom reported 5 with 4 in its list).
    """
    from app.api.v1.routers import public

    counts = public._country_counts(db)
    uk = db.query(Country).filter(Country.iso2 == "GB").one()
    scotland = db.query(Country).filter(Country.iso_code == "GB-SCT").one()
    uk_owned = db.query(University).filter(University.country_id == uk.id).count()
    scotland_owned = db.query(University).filter(University.region_id == scotland.id).count()
    assert counts[uk.id]["universities"] == uk_owned
    assert counts[scotland.id]["universities"] == scotland_owned
    assert counts[uk.id]["universities"] >= counts[scotland.id]["universities"]


def test_region_resolution_prefers_the_region_row(db):
    assert destinations.resolve_destination(db, "Scotland").iso_code == "GB-SCT"
    assert destinations.resolve_destination(db, "UK").iso2 == "GB"


# ------------------------------------------------------------------ aliases
@pytest.fixture()
def alias_fixture(db):
    jp = db.query(Country).filter(Country.iso2 == "JP").first()
    uni = University(country_id=jp.id, name="Alias Fixture University", slug="alias-fixture-university",
                     city="Tokyo", campus="Main", website="https://alias-fixture.example.edu",
                     source_url="https://alias-fixture.example.edu", source_type=T,
                     confidence="VERIFIED", verified_at=datetime(2026, 11, 30),
                     verified_by="reviewer@scholara.test", is_published=True, faqs=[],
                     partner_status="PROSPECT", is_featured=False, priority=0, noindex=False,
                     overview="Fixture institution for alias tests.")
    db.add(uni)
    db.flush()
    try:
        yield db, uni
    finally:
        db.query(UniversityAlias).filter(UniversityAlias.university_id == uni.id).delete()
        db.query(DataVerification).filter(DataVerification.entity_id == uni.id).delete()
        db.delete(uni)
        db.commit()


def test_a_former_name_resolves_to_the_same_institution(alias_fixture):
    db, uni = alias_fixture
    institutions.add_alias(db, university_id=uni.id, name="Old Alias Fixture College",
                           kind="FORMER_NAME", source_url="https://alias-fixture.example.edu/about")
    db.commit()
    assert institutions.resolve(db, "Old Alias Fixture College").id == uni.id
    assert institutions.normalize_name("  Old   Alias Fixture College ") == "old alias fixture college"
    count_before = db.query(University).count()
    assert institutions.resolve(db, "Old Alias Fixture College") is not None
    assert db.query(University).count() == count_before, "an alias must never create an institution"


def test_a_name_cannot_belong_to_two_institutions(alias_fixture):
    db, uni = alias_fixture
    jp = db.query(Country).filter(Country.iso2 == "JP").first()
    other = University(country_id=jp.id, name="Other Alias Fixture", slug="other-alias-fixture",
                       city="Osaka", website="https://other.example.edu",
                       source_url="https://other.example.edu", source_type=T, confidence="VERIFIED",
                       verified_at=datetime(2026, 11, 30), verified_by="reviewer@scholara.test",
                       is_published=True, faqs=[], partner_status="PROSPECT", is_featured=False,
                       priority=0, noindex=False, overview="Second fixture.")
    db.add(other)
    db.flush()
    institutions.add_alias(db, university_id=uni.id, name="Shared Name Institute")
    db.commit()
    with pytest.raises(ValueError):
        institutions.add_alias(db, university_id=other.id, name="Shared Name Institute")
    db.rollback()
    db.query(UniversityAlias).filter(UniversityAlias.university_id == other.id).delete()
    db.query(DataVerification).filter(DataVerification.entity_id == other.id).delete()
    db.delete(other)
    db.commit()


def test_the_assistant_finds_an_institution_by_its_former_name(db, alias_fixture):
    _, uni = alias_fixture
    institutions.add_alias(db, university_id=uni.id, name="Alias Fixture Polytechnic")
    db.commit()
    result = assistant_engine.ask(db, "Where is Alias Fixture Polytechnic located?")
    assert uni.name in result["answer"], "the former name must reach the current record"


# ------------------------------------------------------------------ Bangladesh eligibility
@pytest.fixture()
def bd_fixture(db):
    jp = db.query(Country).filter(Country.iso2 == "JP").first()
    uni = University(country_id=jp.id, name="Bangladesh Fixture University",
                     slug="bangladesh-fixture-university", city="Tokyo", campus="Main",
                     website="https://bd-fixture.example.edu", source_url="https://bd-fixture.example.edu",
                     source_type=T, confidence="VERIFIED", verified_at=datetime(2026, 11, 30),
                     verified_by="reviewer@scholara.test", is_published=True, faqs=[],
                     partner_status="PROSPECT", is_featured=False, priority=0, noindex=False,
                     overview="Fixture institution for Bangladesh eligibility tests.")
    db.add(uni)
    db.flush()
    programme = Program(university_id=uni.id, name="MSc Fixture Programme",
                        slug="msc-fixture-programme", degree_level="MASTER", duration_months=24,
                        tuition_annual=5000, currency="USD", is_published=True, source_type=T,
                        confidence="VERIFIED", verified_at=datetime(2026, 11, 30),
                        verified_by="reviewer@scholara.test", source_url="https://bd-fixture.example.edu/msc")
    db.add(programme)
    db.flush()
    try:
        yield db, uni, programme
    finally:
        db.query(DataVerification).filter(DataVerification.entity_id.in_([uni.id, programme.id])).delete()
        db.delete(programme)
        db.delete(uni)
        db.commit()


def _bd_claim(db, entity_type, entity_id, value, *, status="VERIFIED", url=None):
    row = DataVerification(entity_type=entity_type, entity_id=entity_id,
                           field_name=bangladesh.FIELD, field_value=value,
                           source_url=url or "https://bd-fixture.example.edu/bangladesh",
                           source_type=T, retrieved_at=datetime(2026, 11, 30),
                           verified_at=datetime(2026, 11, 30) if status == "VERIFIED" else None,
                           verified_by="reviewer@scholara.test" if status == "VERIFIED" else None,
                           status=status)
    db.add(row)
    db.flush()
    return row


def test_no_statement_is_an_honest_not_verified(bd_fixture):
    db, uni, _ = bd_fixture
    state = bangladesh.eligibility(db, university_id=uni.id)
    assert state["status"] == bangladesh.BANGLADESH_ELIGIBILITY_NOT_VERIFIED
    assert state["verified"] is False and state["source_url"] is None


def test_an_unverified_bangladesh_claim_is_not_student_facing(bd_fixture):
    db, uni, _ = bd_fixture
    _bd_claim(db, "university", uni.id, bangladesh.VERIFIED_BANGLADESH_ELIGIBLE, status="NEEDS_REVIEW")
    db.commit()
    state = bangladesh.eligibility(db, university_id=uni.id)
    assert state["verified"] is False
    assert state["status"] == bangladesh.BANGLADESH_ELIGIBILITY_NOT_VERIFIED


def test_a_verified_bangladesh_statement_is_shown_with_its_source(bd_fixture):
    db, uni, _ = bd_fixture
    _bd_claim(db, "university", uni.id, bangladesh.VERIFIED_BANGLADESH_ELIGIBLE)
    db.commit()
    state = bangladesh.eligibility(db, university_id=uni.id)
    assert state["verified"] is True
    assert state["status"] == bangladesh.VERIFIED_BANGLADESH_ELIGIBLE
    assert state["source_url"].startswith("https://")


def test_a_programme_statement_overrides_the_institution(bd_fixture):
    db, uni, programme = bd_fixture
    _bd_claim(db, "university", uni.id, bangladesh.VERIFIED_BANGLADESH_ELIGIBLE)
    _bd_claim(db, "program", programme.id, bangladesh.BANGLADESH_QUALIFICATION_RESTRICTED)
    db.commit()
    assert bangladesh.eligibility(db, university_id=uni.id)["status"] == \
        bangladesh.VERIFIED_BANGLADESH_ELIGIBLE
    per_programme = bangladesh.eligibility(db, university_id=uni.id, program_id=programme.id)
    assert per_programme["status"] == bangladesh.BANGLADESH_QUALIFICATION_RESTRICTED
    summary = bangladesh.summary(db, university_id=uni.id)
    assert summary["programme_overrides"] and \
        summary["programme_overrides"][0]["programme"]["slug"] == "msc-fixture-programme"


def test_a_programme_statement_cannot_answer_for_another_institution(bd_fixture):
    db, uni, programme = bd_fixture
    jp = db.query(Country).filter(Country.iso2 == "JP").first()
    other = University(country_id=jp.id, name="Bangladesh Other University",
                       slug="bangladesh-other-university", city="Kyoto", website="https://x.example.edu",
                       source_url="https://x.example.edu", source_type=T, confidence="VERIFIED",
                       verified_at=datetime(2026, 11, 30), verified_by="reviewer@scholara.test",
                       is_published=True, faqs=[], partner_status="PROSPECT", is_featured=False,
                       priority=0, noindex=False, overview="Other fixture.")
    db.add(other)
    db.flush()
    _bd_claim(db, "program", programme.id, bangladesh.BANGLADESH_QUALIFICATION_RESTRICTED)
    db.commit()
    try:
        assert bangladesh.eligibility(db, university_id=other.id)["verified"] is False
    finally:
        db.query(DataVerification).filter(DataVerification.entity_id == other.id).delete()
        db.delete(other)
        db.commit()


def test_the_assistant_abstains_without_a_bangladesh_statement(bd_fixture):
    db, uni, _ = bd_fixture
    result = assistant_engine.ask(
        db, f"Can I apply to {uni.name} with HSC from Bangladesh?")
    answer = result["answer"].lower()
    assert "bangladesh-specific eligibility statement" in answer
    assert "won't infer it from the general international admissions page" in answer
    assert result["sources"] == [], "an abstention must not cite a page as if it proved something"


def test_the_assistant_answers_from_a_verified_statement_and_cites_it(bd_fixture):
    db, uni, _ = bd_fixture
    _bd_claim(db, "university", uni.id, bangladesh.VERIFIED_BANGLADESH_ELIGIBLE,
              url="https://bd-fixture.example.edu/admissions/bangladesh")
    db.commit()
    result = assistant_engine.ask(db, f"Does {uni.name} accept HSC from Bangladesh?")
    assert "bangladeshi qualifications are accepted" in result["answer"].lower()
    urls = {s.get("url") for s in result["sources"]}
    assert "https://bd-fixture.example.edu/admissions/bangladesh" in urls


def test_bangladesh_eligibility_reaches_the_api_payload(bd_fixture, client, api):
    db, uni, _ = bd_fixture
    _bd_claim(db, "university", uni.id, bangladesh.VERIFIED_BANGLADESH_ELIGIBLE)
    db.commit()
    res = client.get(f"{api}/universities/{uni.slug}")
    assert res.status_code == 200, res.text
    payload = res.json()["university"]["bangladesh_eligibility"]
    assert payload["status"] == bangladesh.VERIFIED_BANGLADESH_ELIGIBLE
    assert payload["verified"] is True


# ------------------------------------------------------------------ destination-agnostic cycles
def test_a_comparison_is_only_a_cycle_question_when_it_compares_cycles():
    """Measured in the audit: "compare Glasgow and Coventry tuition" was routed to the cycle answer."""
    from app.services import assistant

    assert assistant.detect_intent("Compare the 2026 and 2027 guides for Kyoto University") == \
        "admissions_cycle"
    assert assistant.detect_intent("Compare the two cycles for Kyoto University") == "admissions_cycle"
    assert assistant.detect_intent("Which guide is newer, 2026 or 2027?") == "admissions_cycle"
    assert assistant.detect_intent("Compare Glasgow and Coventry tuition") == "tuition"
    assert assistant.detect_intent("Compare the tuition fees of Glasgow and Coventry") == "tuition"


def test_the_cycle_machinery_works_for_a_non_japanese_institution(db):
    """The same reader, the same lifecycle rules, no country branch anywhere."""
    de = db.query(Country).filter(Country.iso2 == "DE").one()
    uni = University(country_id=de.id, name="German Cycle Fixture", slug="german-cycle-fixture",
                     city="Berlin", website="https://de-fixture.example.edu",
                     source_url="https://de-fixture.example.edu", source_type=T,
                     confidence="VERIFIED", verified_at=datetime(2026, 11, 30),
                     verified_by="reviewer@scholara.test", is_published=True, faqs=[],
                     partner_status="PROSPECT", is_featured=False, priority=0, noindex=False,
                     overview="German fixture institution.")
    db.add(uni)
    db.flush()
    claim = DataVerification(entity_type="university", entity_id=uni.id,
                             field_name="admissions_page", field_value="https://de-fixture.example.edu/apply",
                             source_url="https://de-fixture.example.edu/apply", source_type=T,
                             retrieved_at=datetime(2026, 11, 30), verified_at=datetime(2026, 11, 30),
                             verified_by="reviewer@scholara.test", status="VERIFIED")
    db.add(claim)
    db.flush()
    cycle = AdmissionCycle(verification_id=claim.id, entity_type="university", entity_id=uni.id,
                           field_name="admissions_page", official_label="Wintersemester 2027",
                           normalized=None, cycle_format="UNRECOGNISED", lifecycle="UNDETERMINED",
                           status=META_VERIFIED, source_url=claim.source_url,
                           reviewed_at=datetime(2026, 11, 30), reviewed_by="reviewer@scholara.test")
    db.add(cycle)
    db.commit()
    try:
        links = admissions.admissions_links(db, uni.id)
        assert links and links[0]["cycle"]["label"] == "Wintersemester 2027"
        assert admissions.institution_cycles(db, uni.id)[0]["label"] == "Wintersemester 2027"
    finally:
        db.query(AdmissionCycle).filter(AdmissionCycle.entity_id == uni.id).delete()
        db.query(DataVerification).filter(DataVerification.entity_id == uni.id).delete()
        db.delete(uni)
        db.commit()


def test_research_evidence_is_never_silently_promoted(db):
    """A claim written by a process (no reviewer) is never VERIFIED, whatever it attests to."""
    machine = (db.query(DataVerification)
               .filter(DataVerification.verified_by.is_(None))
               .all())
    # NEEDS_REVIEW is the honest default; CONFLICTING records evidence that disagrees with itself
    # and is also not a verified fact. Anything under VERIFIED requires a named reviewer.
    offenders = [c for c in machine if c.status not in {"NEEDS_REVIEW", "CONFLICTING"}]
    assert not offenders, (
        "claims without a reviewer must stay unverified: "
        f"{[(c.field_name, c.status) for c in offenders[:5]]}")
    unverified_cycles = (db.query(AdmissionCycle)
                         .filter(AdmissionCycle.status == META_CANDIDATE,
                                 AdmissionCycle.reviewed_by.isnot(None)).all())
    assert not unverified_cycles
