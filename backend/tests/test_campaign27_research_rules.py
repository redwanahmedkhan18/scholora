"""Campaign 27 — the rules that decide what counts as an admissions page, tested on their own.

The research batch is a crawler, and a crawler's mistakes become queue entries that a reviewer has to
clean up. Three rules carried the weight in this campaign, and each of them was written after a measured
mistake:

* **the page's own heading decides the level** — Coventry's "Undergraduate study" landing page mentions
  postgraduate courses further down and was filed as both; RMIT's page for recruitment agents was filed
  as a master's page because its words matched;
* **a catalogue is not a route** — a programme list is not the place a student applies;
* **a claim is never written as verified** — the batch queues, a person decides.
"""
from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "campaign27_global_research.py"


@pytest.fixture(scope="module")
def research():
    spec = importlib.util.spec_from_file_location("campaign27_global_research", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _page(title: str, heading: str = "", body: str = "How to apply for a place.") -> str:
    return (f"<html><head><title>{title}</title></head><body><h1>{heading}</h1>"
            f"<p>{body}</p></body></html>")


def test_the_heading_decides_the_level_not_the_body(research):
    """A page that mentions another level in its body is not that level's page."""
    coventry = _page("Undergraduate Study | Coventry University", "Undergraduate study",
                     body="Undergraduate courses. See also our postgraduate study and master's routes.")
    assert research._declared_level(coventry, "https://www.coventry.ac.uk/u/") == "undergraduate"

    glasgow = _page("University of Glasgow - Undergraduate study", "Undergraduate study")
    assert research._declared_level(glasgow, "https://www.gla.ac.uk/undergraduate/") == "undergraduate"


def test_a_page_declaring_two_levels_is_only_general(research):
    both = _page("Undergraduate and postgraduate study - Apply", "Undergraduate and postgraduate study")
    assert research._declared_level(both, "https://example.edu/study/") == "general"


def test_doctoral_pages_are_their_own_level(research):
    phd = _page("PhD admissions - Example University", "Doctoral admissions")
    assert research._declared_level(phd, "https://example.edu/phd/apply") == "doctoral"
    masters = _page("Master's admissions - Example University", "Postgraduate admissions")
    assert research._declared_level(masters, "https://example.edu/masters/apply") == "graduate"


def test_a_page_with_no_scope_declares_nothing(research):
    vague = _page("Example University", "Welcome", body="How to apply is explained elsewhere.")
    assert research._declared_level(vague, "https://example.edu/") is None


def test_a_recruitment_agent_page_is_never_an_admissions_route(research):
    """Measured: RMIT's `/partner/recruit-students-and-graduates` was filed as a master's page."""
    score = research._score_candidate(
        "https://www.rmit.edu.au/partner/recruit-students-and-graduates",
        "Recruit students and graduates", "graduate")
    assert score < 0, score
    real = research._score_candidate(
        "https://www.rmit.edu.au/study-with-us/applying-to-rmit", "Applying to RMIT", "graduate")
    assert real > score


def test_a_programme_catalogue_is_ranked_out(research):
    catalogue = research._score_candidate(
        "https://www.example.edu/academics/programs/masters?level=mas&program=x", "Masters", "graduate")
    route = research._score_candidate(
        "https://www.example.edu/admissions/graduate", "Graduate admissions", "graduate")
    assert route > catalogue


def test_an_online_arm_ranks_below_the_front_door(research):
    """An official online-delivery arm is a real route, but it is not the institution's main page."""
    front = research._score_candidate("https://example.edu/admissions", "Admissions", "general")
    online = research._score_candidate("https://asuonline.example.edu/admission/graduate/",
                                       "Graduate admission", "graduate")
    assert front > online
    # A dedicated admissions subdomain (admission.example.edu) *is* the front door at many
    # institutions, so it is not penalised the way an online arm is.
    dedicated = research._score_candidate("https://admission.example.edu/apply", "Apply", "general")
    assert dedicated > online


def test_a_deeper_sub_page_ranks_below_the_route_itself(research):
    shallow = research._score_candidate("https://example.edu/admissions/graduate",
                                        "Graduate admissions", "graduate")
    deep = research._score_candidate(
        "https://example.edu/admissions/graduate/choosing-your-degree/part-time-and-online",
        "Graduate admissions", "graduate")
    assert shallow > deep


def test_tracking_parameters_are_stripped_from_the_recorded_url(research):
    cleaned = research._clean_url("https://admission.asu.edu/apply?utm_source=x&utm_medium=y")
    assert cleaned == "https://admission.asu.edu/apply"


def test_a_claim_is_never_registered_verified(research, db):
    """The batch queues; it does not certify. This is the one rule Campaign 26 depends on."""
    from app.models.crm import DataVerification
    from app.models.education import Country, University

    country = db.query(Country).filter(Country.iso2 == "US").first()
    if country is None:
        pytest.skip("US is not seeded in this database")
    uni = University(country_id=country.id, name="Research Rule University",
                     slug="research-rule-university", city="Test", website="https://rules.example.edu",
                     source_url="https://rules.example.edu", source_type=T,
                     confidence="NEEDS_REVIEW", is_published=True, faqs=[])
    db.add(uni)
    db.commit()
    try:
        found = {"url": "https://rules.example.edu/admissions", "level": "general",
                 "excerpt": "how to apply", "status": 200}
        assert research.register(db, uni, "admissions_page", found, dry_run=False) is True
        db.commit()
        claim = (db.query(DataVerification)
                 .filter(DataVerification.entity_id == uni.id,
                         DataVerification.field_name == "admissions_page").one())
        assert claim.status == "NEEDS_REVIEW"
        assert claim.verified_by is None and claim.verified_at is None
        # idempotent: a second run writes nothing
        assert research.register(db, uni, "admissions_page", found, dry_run=False) is False
    finally:
        from app.models.crm import DataVerification as Claim

        db.query(Claim).filter(Claim.entity_id == uni.id).delete()
        db.delete(uni)
        db.commit()


T = "TIER_1_OFFICIAL_UNIVERSITY"
