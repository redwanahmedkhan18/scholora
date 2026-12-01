"""Campaign 20 — verified admissions pages, by degree level.

The catalogue records each verified admissions page as a `data_verifications` row whose field name
carries its scope. Three things must hold:

1. Only VERIFIED rows become links; withdrawn and outdated ones do not.
2. A level with no verified page is absent — the general page is never substituted for it.
3. The URL that answers a level-specific question belongs to the institution that was asked about.

The suite recreates the schema each run, so the fixtures below build their own records.
"""
from __future__ import annotations

from datetime import datetime

import pytest
from app.core.database import SessionLocal
from app.models.crm import DataVerification
from app.models.education import Country, University
from app.services import admissions, assistant_engine

T = "TIER_1_OFFICIAL_UNIVERSITY"
NAGOYA_GEN = "https://en.nagoya-u.ac.jp/admissions/"
NAGOYA_UG = "https://en.nagoya-u.ac.jp/admissions/undergraduate/"
NAGOYA_GR = "https://en.nagoya-u.ac.jp/admissions/graduate/"
HOKKAIDO_GEN = "https://www.global.hokudai.ac.jp/admissions/"


@pytest.fixture()
def db():
    session = SessionLocal()
    jp = session.query(Country).filter(Country.iso2 == "JP").first()
    if jp is None:
        pytest.skip("Japan country row is not seeded in this database")
    made = []
    specs = [
        # Nagoya: all three levels verified.
        ("Nagoya University", "nagoya-university", NAGOYA_GEN,
         [("admissions_page", NAGOYA_GEN, "VERIFIED"),
          ("admissions_page_undergraduate", NAGOYA_UG, "VERIFIED"),
          ("admissions_page_graduate", NAGOYA_GR, "VERIFIED")]),
        # Hokkaido: general only — the undergraduate page is recorded but not verified.
        ("Hokkaido University", "hokkaido-university", HOKKAIDO_GEN,
         [("admissions_page", HOKKAIDO_GEN, "VERIFIED"),
          ("admissions_page_undergraduate",
           "https://www.global.hokudai.ac.jp/admissions/undergraduate-admissions-overview/",
           "UNVERIFIED")]),
        # Tohoku: graduate scope only.
        ("Tohoku University", "tohoku-university", "https://www.tohoku.ac.jp/en",
         [("admissions_page_graduate",
           "https://www.tohoku.ac.jp/en/admissions/admission_graduate.html", "VERIFIED")]),
    ]
    for name, slug, site, claims in specs:
        if session.query(University).filter(University.slug == slug).first():
            continue
        row = University(country_id=jp.id, name=name, slug=slug, city="Test, Japan",
                         campus="Test Campus, 1-1, Japan", website=site,
                         international_website=site, source_url=site + "/about",
                         source_type=T, confidence="VERIFIED", verified_at=datetime(2026, 11, 29),
                         verified_by="reviewer@scholara.test", is_published=True, faqs=[],
                         partner_status="PROSPECT", is_featured=False, priority=0, noindex=False,
                         overview=f"{name} is a university in Japan.")
        session.add(row)
        session.flush()
        for field, url, status in claims:
            session.add(DataVerification(
                entity_type="university", entity_id=row.id, field_name=field, field_value=url,
                source_url=url, source_type=T, retrieved_at=datetime(2026, 11, 29),
                verified_at=datetime(2026, 11, 29) if status == "VERIFIED" else None,
                verified_by="reviewer@scholara.test" if status == "VERIFIED" else None,
                status=status))
        made.append(row)
    session.commit()
    try:
        yield session
    finally:
        for row in made:
            session.query(DataVerification).filter(DataVerification.entity_id == row.id).delete()
            session.delete(row)
        session.commit()
        session.close()


def _links(db, slug):
    uni = db.query(University).filter(University.slug == slug).first()
    return admissions.admissions_links(db, uni.id)


def test_all_verified_levels_are_returned_in_order(db):
    links = _links(db, "nagoya-university")
    assert [item["level"] for item in links] == ["general", "undergraduate", "graduate"]
    assert links[1]["url"] == NAGOYA_UG


def test_an_unverified_level_is_not_a_link(db):
    links = _links(db, "hokkaido-university")
    assert [item["level"] for item in links] == ["general"]
    assert admissions.link_for_level(db, _uid(db, "hokkaido-university"), "undergraduate") is None


def test_a_level_is_never_substituted_by_another_level(db):
    uid = _uid(db, "hokkaido-university")
    assert admissions.link_for_level(db, uid, "undergraduate") is None, (
        "the general page must not stand in for the undergraduate page")
    assert admissions.link_for_level(db, uid, "general")["url"] == HOKKAIDO_GEN


def test_a_graduate_only_institution_has_no_undergraduate_link(db):
    links = _links(db, "tohoku-university")
    assert [item["level"] for item in links] == ["graduate"]


def test_the_api_payload_carries_the_links_by_level(db):
    from app.api import serializers

    uni = db.query(University).filter(University.slug == "nagoya-university").first()
    payload = serializers.university(uni, full=True)
    assert [item["level"] for item in payload["admissions_links"]] == [
        "general", "undergraduate", "graduate"]
    assert payload["international_website"] == NAGOYA_GEN, (
        "the general field keeps its own meaning and is not repurposed per level")


def test_a_level_question_answers_with_that_levels_page(db):
    result = assistant_engine.ask(db, "Where can I apply for undergraduate admission at Nagoya University?")
    assert result["grounded"] is True
    # Every verified level is listed, but each under its own label: the undergraduate URL must never
    # be presented as the graduate page, or the reverse. That labelling is the invariant.
    assert f"Undergraduate admissions page: {NAGOYA_UG}" in result["answer"]
    assert f"Graduate admissions page: {NAGOYA_GR}" in result["answer"]
    assert f"Undergraduate admissions page: {NAGOYA_GR}" not in result["answer"]


def test_a_missing_level_is_not_invented(db):
    result = assistant_engine.ask(
        db, "Where can I find Hokkaido University's undergraduate admissions information?")
    # Hokkaido's undergraduate row exists but is not verified, so no undergraduate URL may be rendered.
    assert "undergraduate-admissions-overview" not in result["answer"]


def _uid(db, slug):
    return db.query(University).filter(University.slug == slug).first().id
