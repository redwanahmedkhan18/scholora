"""Campaign 18 — admissions pages per institution, and no unverified column defaults.

Two invariants are pinned here:

1. A verified international admissions page renders from the record that owns it. Nagoya and
   Hokkaido each have one, and neither may show the other's.
2. `institution_type` carries a column default, so a record can hold "PUBLIC" that no source ever
   stated. It must not be rendered unless a VERIFIED field claim backs it — otherwise an importer
   default is presented to the student as verified fact.
"""
from __future__ import annotations

from datetime import datetime

import pytest
from app.core.database import SessionLocal
from app.models.crm import DataVerification
from app.models.education import Country, University
from app.services import assistant_engine

T = "TIER_1_OFFICIAL_UNIVERSITY"
NAGOYA = "https://en.nagoya-u.ac.jp/admissions/"
HOKKAIDO = "https://www.global.hokudai.ac.jp/admissions/"


@pytest.fixture()
def db():
    session = SessionLocal()
    jp = session.query(Country).filter(Country.iso2 == "JP").first()
    if jp is None:
        pytest.skip("Japan country row is not seeded in this database")
    made = []
    for name, slug, city, campus, website, source, intl, typed in [
        ("Nagoya University", "nagoya-university", "Chikusa-ku, Nagoya",
         "Higashiyama Campus, Furo-cho, Chikusa-ku, Nagoya 464-8601, Japan",
         "https://en.nagoya-u.ac.jp", "https://en.nagoya-u.ac.jp/campus/maps/access/",
         NAGOYA, False),
        ("Hokkaido University", "hokkaido-university", "Sapporo, Hokkaido",
         "Sapporo Campus, Kita 8, Nishi 5, Kita-ku, Sapporo, Hokkaido 060-0808, Japan",
         "https://www.global.hokudai.ac.jp", "https://www.global.hokudai.ac.jp/access/sapporo-campus/",
         HOKKAIDO, False),
        ("Kyoto University", "kyoto-university", "Sakyo-ku, Kyoto",
         "Yoshida Campus, Yoshida-Honmachi, Sakyo-ku, Kyoto 606-8501, Japan",
         "https://www.kyoto-u.ac.jp/en", "https://www.kyoto-u.ac.jp/en/about/profile/campuses",
         None, True),
    ]:
        existing = session.query(University).filter(University.slug == slug).first()
        if existing:
            continue
        row = University(country_id=jp.id, name=name, slug=slug, city=city, campus=campus,
                         website=website, international_website=intl, source_url=source,
                         source_type=T, confidence="VERIFIED", verified_at=datetime(2026, 11, 29),
                         verified_by="reviewer@scholara.test", is_published=True, faqs=[],
                         partner_status="PROSPECT", is_featured=False, priority=0, noindex=False,
                         institution_type="PUBLIC",
                         overview=f"{name} is a university in Japan.")
        session.add(row)
        session.flush()
        if typed:
            session.add(DataVerification(
                entity_type="university", entity_id=row.id, field_name="institution_type",
                field_value="PUBLIC", source_url=source, source_type=T,
                retrieved_at=datetime(2026, 11, 29), verified_at=datetime(2026, 11, 29),
                verified_by="reviewer@scholara.test", status="VERIFIED"))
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


@pytest.mark.parametrize("question,url,other", [
    ("What is Nagoya University's official international admissions page?", NAGOYA, HOKKAIDO),
    ("What is Hokkaido University's official international admissions page?", HOKKAIDO, NAGOYA),
])
def test_the_admissions_page_comes_from_the_named_record(db, question, url, other):
    result = assistant_engine.ask(db, question)
    assert result["grounded"] is True
    assert f"International admissions: {url}" in result["answer"]
    assert other not in result["answer"], "one institution's URL must never appear for the other"


def test_an_unverified_column_default_is_not_rendered(db):
    result = assistant_engine.ask(db, "Where is Nagoya University located?")
    assert "Type:" not in result["answer"], (
        "institution_type holds a column default with no source; it must not be presented as fact")


def test_a_verified_type_claim_is_rendered(db):
    result = assistant_engine.ask(db, "Where is Kyoto University located?")
    assert "Type: PUBLIC" in result["answer"], (
        "a type backed by a VERIFIED claim is legitimate and must still render")


def test_an_admissions_page_does_not_become_an_eligibility_claim(db):
    result = assistant_engine.ask(
        db, "Does the Nagoya admissions page establish eligibility for Bangladeshi HSC applicants?")
    assert result["grounded"] is False
    assert "eligible" not in result["answer"].lower()
