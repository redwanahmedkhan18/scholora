"""Campaign 16 — Japanese institutions must be answerable from verified records.

Before this campaign the structured layer only searched *programmes*, so a university with a
verified identity, official domain and campus address but no programme rows was invisible: the
student asked "Where is the University of Tokyo?" and was told the information was unavailable
while the verified record sat in the catalogue and in the index.

Pinned here: an institution is answerable in its own right, a former name reaches the record that
documents the change, and a question about eligibility is never answered with an address.

The suite recreates the schema on every run, so these tests build the two records they need with
the same provenance shape the campaign importer writes.
"""
from __future__ import annotations

from datetime import datetime

import pytest
from app.core.database import SessionLocal
from app.models.education import Country, University
from app.services import assistant, assistant_engine

T = "TIER_1_OFFICIAL_UNIVERSITY"


@pytest.fixture()
def db():
    session = SessionLocal()
    jp = session.query(Country).filter(Country.iso2 == "JP").first()
    if jp is None:
        pytest.skip("Japan country row is not seeded in this database")
    made = []
    for name, slug, city, campus, website, source, overview in [
        ("The University of Tokyo", "the-university-of-tokyo", "Bunkyo-ku, Tokyo",
         "Hongo Campus, 7-3-1 Hongo, Bunkyo-ku, Tokyo 113-0033, Japan",
         "https://www.u-tokyo.ac.jp/en",
         "https://www.lib.u-tokyo.ac.jp/en/library/general/access",
         "The University of Tokyo is a national university in Japan."),
        ("Kyoto University", "kyoto-university", "Sakyo-ku, Kyoto",
         "Yoshida Campus, Yoshida-Honmachi, Sakyo-ku, Kyoto 606-8501, Japan",
         "https://www.kyoto-u.ac.jp/en", "https://www.kyoto-u.ac.jp/en/about/profile/campuses",
         "Kyoto University is a national university in Japan."),
        ("Institute of Science Tokyo", "institute-of-science-tokyo", None, None,
         "https://www.isct.ac.jp/en", "https://www.isct.ac.jp/en/001/about",
         "Institute of Science Tokyo was established on 1 October 2024 through the merger of "
         "Tokyo Institute of Technology and Tokyo Medical and Dental University. Tokyo Institute "
         "of Technology is a former name."),
    ]:
        if session.query(University).filter(University.slug == slug).first():
            continue
        row = University(country_id=jp.id, name=name, slug=slug, city=city, campus=campus,
                         website=website, source_url=source, source_type=T,
                         confidence="VERIFIED", verified_at=datetime(2026, 11, 29),
                         verified_by="reviewer@scholara.test", is_published=True, faqs=[],
                         partner_status="PROSPECT", is_featured=False, priority=0, noindex=False,
                         overview=overview)
        session.add(row)
        made.append(row)
    session.commit()
    try:
        yield session
    finally:
        for row in made:
            session.delete(row)
        session.commit()
        session.close()


@pytest.mark.parametrize("question,fragment", [
    ("Where is the University of Tokyo?", "Hongo"),
    ("What is the official website of Kyoto University?", "Yoshida"),
])
def test_a_verified_institution_is_answerable_with_its_source(db, question, fragment):
    result = assistant_engine.ask(db, question)
    assert result["grounded"] is True, f"{question!r} should be answerable from a verified record"
    assert fragment in result["answer"], "the verified campus address must reach the answer"
    assert result["sources"], "an institutional answer must cite its official source"
    assert result["sources"][0]["url"].startswith("https://")


def test_a_former_name_reaches_the_record_that_documents_the_merger(db):
    rows = assistant.search_universities(db, q="Tokyo Institute of Technology")
    assert rows, "the former name must resolve to the institution that absorbed it"
    assert rows[0]["name"] == "Institute of Science Tokyo"


def test_an_eligibility_question_is_not_answered_with_an_address(db):
    result = assistant_engine.ask(
        db, "Can a Bangladeshi student apply to the University of Tokyo after HSC?")
    assert result["intent"] == "check_eligibility"
    assert "Hongo" not in result["answer"], "an address is not an answer to an eligibility question"
    assert result["grounded"] is False


def test_a_question_about_an_unverified_institution_still_refuses(db):
    result = assistant_engine.ask(db, "Where is Waseda University located?")
    assert result["grounded"] is False
    assert result["sources"] == []
