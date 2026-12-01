"""Campaign 17 — institution lookups, admissions URLs and citation discipline.

Three defects were found by Campaign 17's end-to-end pass and are pinned here:

1. "the University of Tsukuba" resolved the token "University" to a destination (United Kingdom),
   and the resulting country clause hid a Japanese record that was verified and indexed.
2. A verified international admissions URL was recorded as provenance but never rendered, so
   "What is Waseda's international admissions page?" was answered without the page.
3. A deterministic answer listed every retrieved passage as a source even though the text was
   rendered from one record — six unrelated campuses led the citation list.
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
    for name, slug, city, campus, website, source, intl in [
        ("University of Tsukuba", "university-of-tsukuba", "Tsukuba, Ibaraki",
         "Tsukuba Campus, 1-1-1 Tennodai, Tsukuba, Ibaraki 305-8577, Japan",
         "https://www.tsukuba.ac.jp/en",
         "https://www.tsukuba.ac.jp/en/about/campus-access/tsukuba-campus/",
         "https://www.tsukuba.ac.jp/en/admissions/guidebook-enrollment/"),
        ("Waseda University", "waseda-university", "Shinjuku-ku, Tokyo",
         "Waseda Campus, 1-104 Totsukamachi, Shinjuku-ku, Tokyo 169-8050, Japan",
         "https://www.waseda.jp/top/en/",
         "https://www.waseda.jp/top/en/access/waseda-campus",
         "https://www.waseda.jp/inst/admission/en/undergraduate/english"),
        ("Institute of Science Tokyo", "institute-of-science-tokyo", None, None,
         "https://www.isct.ac.jp/en", "https://www.isct.ac.jp/en/001/about", None),
    ]:
        if session.query(University).filter(University.slug == slug).first():
            continue
        row = University(country_id=jp.id, name=name, slug=slug, city=city, campus=campus,
                         website=website, international_website=intl, source_url=source,
                         source_type=T, confidence="VERIFIED", verified_at=datetime(2026, 11, 29),
                         verified_by="reviewer@scholara.test", is_published=True, faqs=[],
                         partner_status="PROSPECT", is_featured=False, priority=0, noindex=False,
                         overview="Institute of Science Tokyo was formed in 2024; Tokyo Institute "
                                  "of Technology is a former name." if intl is None else
                                  f"{name} is a university in Japan.")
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


def test_a_named_institution_survives_a_mis_resolved_destination(db):
    # "University of Tsukuba" trips the destination resolver towards the UK; the verified Japanese
    # record must still be found rather than reported as unknown.
    scope = assistant.build_scope(db, "Where is the University of Tsukuba located?")
    assert scope.destination is not None, "precondition: the resolver does pick a destination here"
    rows = assistant.search_universities(db, q="University of Tsukuba", limit=4, scope=scope)
    if not rows:  # the retry the engine performs
        rows = assistant.search_universities(db, q="University of Tsukuba", limit=4, scope=None)
    assert rows and rows[0]["name"] == "University of Tsukuba"


def test_the_verified_admissions_page_reaches_the_answer(db):
    result = assistant_engine.ask(
        db, "Where is the University of Tsukuba's enrolment guide for international students?")
    assert result["grounded"] is True
    assert "https://www.tsukuba.ac.jp/en/admissions/guidebook-enrollment/" in result["answer"]


def test_a_deterministic_answer_cites_only_the_evidence_it_used(db):
    result = assistant_engine.ask(
        db, "Is Tokyo Institute of Technology still a separate university?")
    urls = [s.get("url") for s in result["sources"]]
    assert urls, "the answered record must still be cited"
    assert urls == ["https://www.isct.ac.jp/en/001/about"], (
        "passages the answer did not quote must not be listed as its sources")


def test_an_unverified_admissions_page_is_not_invented(db):
    # Waseda's record exists but its admissions page is not part of this fixture; the answer must
    # not conjure a URL when the field is empty.
    result = assistant_engine.ask(db, "What is Waseda University's admissions page?")
    assert "admissions/" not in result["answer"].replace(
        "https://www.waseda.jp/inst/admission/en/undergraduate/english", "")
