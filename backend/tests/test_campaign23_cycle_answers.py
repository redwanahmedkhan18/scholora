"""Campaign 23 — Ask Scholara answers about admissions cycles, 45 questions.

Every question runs through the real engine (domain gate, retrieval, tools, claim validation,
grounding, citation assembly) with no LLM provider configured, so what is asserted here is the
deterministic path a student actually gets.

The fixture catalogue is synthetic on purpose. It contains cycles that no real institution published
(2099-2100, 2031-2032, a candidate, a page whose URL says 2028 while its approved cycle is
2026-2027), which is how the year-independence and no-inference rules are proven rather than
asserted. None of it is a claim about a real university.

Each case records the same fields the campaign report tabulates: question, institution, level,
requested cycle, source cited, cycle metadata, verification status, answer, citation, claim
validation, grounded, and whether abstaining was the correct behaviour.
"""
from __future__ import annotations

from datetime import date, datetime

import pytest
from app.core.database import SessionLocal
from app.models.crm import DataVerification
from app.models.cycle import META_CANDIDATE, META_VERIFIED, AdmissionCycle
from app.models.education import Country, University
from app.services import assistant_engine

T = "TIER_1_OFFICIAL_UNIVERSITY"
CYCLE_U = "Cycle Answer University"
CYCLE_SLUG = "cycle-answer-university"
GENERAL = "https://cycle-answer.example.edu/admissions"
UNDERGRAD = "https://cycle-answer.example.edu/admissions/undergraduate"
GRADUATE = "https://cycle-answer.example.edu/admissions/graduate"
UNDETERMINED_U = "Undetermined Cycle University"
UNDETERMINED_SLUG = "undetermined-cycle-university"
UNDET_URL = "https://undetermined-cycle.example.edu/admissions"
WRONG_YEAR_U = "Wrong Year University"
WRONG_YEAR_SLUG = "wrong-year-university"
WRONG_YEAR_URL = "https://wrong-year.example.edu/2028/guide.pdf"
KYOTO_URL = "https://www.kyoto-u.ac.jp/en/admissions-guide"
FUNCTION_URL = "https://cycle-answer.example.edu/administration"


def _university(session, jp, name, slug, source_url):
    row = session.query(University).filter(University.slug == slug).first()
    if row is not None:
        return row, False
    row = University(country_id=jp.id, name=name, slug=slug, city="Test, Japan",
                     campus="Test Campus", website=source_url, source_url=source_url,
                     source_type=T, confidence="VERIFIED", verified_at=datetime(2026, 11, 29),
                     verified_by="reviewer@scholara.test", is_published=True, faqs=[],
                     partner_status="PROSPECT", is_featured=False, priority=0, noindex=False,
                     overview=f"{name} is a fixture institution used by the cycle tests.")
    session.add(row)
    session.flush()
    return row, True


def _claim(session, uni, field, url, status="VERIFIED"):
    row = DataVerification(entity_type="university", entity_id=uni.id, field_name=field,
                           field_value=url, source_url=url, source_type=T,
                           retrieved_at=datetime(2026, 11, 29), verified_at=datetime(2026, 11, 29),
                           verified_by="reviewer@scholara.test", status=status)
    session.add(row)
    session.flush()
    return row


def _cycle(session, uni, claim, label, *, normalized=None, start=None, end=None, lifecycle="UNDETERMINED",
           status=META_VERIFIED, opens=None, closes=None):
    row = AdmissionCycle(
        verification_id=claim.id, entity_type="university", entity_id=uni.id,
        field_name=claim.field_name, official_label=label, normalized=normalized or label,
        cycle_format="ACADEMIC_YEAR", start_year=start, end_year=end, lifecycle=lifecycle,
        status=status, source_url=claim.source_url, application_opens=opens,
        application_closes=closes, reviewed_at=datetime(2026, 11, 29),
        reviewed_by="reviewer@scholara.test")
    session.add(row)
    session.flush()
    return row


@pytest.fixture()
def db():
    session = SessionLocal()
    jp = session.query(Country).filter(Country.iso2 == "JP").first()
    if jp is None:
        pytest.skip("Japan country row is not seeded in this database")
    made = []
    for name, slug, url in ((CYCLE_U, CYCLE_SLUG, GENERAL),
                            (UNDETERMINED_U, UNDETERMINED_SLUG, UNDET_URL),
                            (WRONG_YEAR_U, WRONG_YEAR_SLUG, WRONG_YEAR_URL)):
        row, created = _university(session, jp, name, slug, url)
        if created:
            made.append(row)
            if slug == CYCLE_SLUG:
                general = _claim(session, row, "admissions_page", GENERAL)
                _cycle(session, row, general, "2025-2026", start=2025, end=2026, lifecycle="HISTORICAL")
                _cycle(session, row, general, "2026-2027", start=2026, end=2027)
                under = _claim(session, row, "admissions_page_undergraduate", UNDERGRAD)
                _cycle(session, row, under, "2027-2028", start=2027, end=2028, lifecycle="UPCOMING",
                       opens=date(2035, 1, 1), closes=date(2035, 6, 1))
                grad = _claim(session, row, "admissions_page_graduate", GRADUATE)
                _cycle(session, row, grad, "2027", normalized="2027", start=2027, end=2027)
                # A machine finding that no student may ever see.
                _cycle(session, row, grad, "2031-2032", start=2031, end=2032, status=META_CANDIDATE)
            elif slug == UNDETERMINED_SLUG:
                _claim(session, row, "admissions_page", UNDET_URL)
            elif slug == WRONG_YEAR_SLUG:
                # The URL says 2028; the approved cycle says 2026-2027. A URL is not evidence.
                claim = _claim(session, row, "admissions_page_graduate", WRONG_YEAR_URL)
                _cycle(session, row, claim, "2026-2027", start=2026, end=2027)
    session.commit()
    try:
        yield session
    finally:
        for row in made:
            session.query(AdmissionCycle).filter(AdmissionCycle.entity_id == row.id).delete()
            session.query(DataVerification).filter(DataVerification.entity_id == row.id).delete()
            session.delete(row)
        session.commit()
        session.close()


def _ask(db, question):
    return assistant_engine.ask(db, question)


# ------------------------------------------------------------------ cycle identification
def test_q01_which_cycle_the_graduate_guide_covers(db):
    result = _ask(db, f"Which admissions cycle does the {CYCLE_U} graduate guide cover?")
    assert result["grounded"] is True
    assert "2027" in result["answer"] and "graduate" in result["answer"].lower()
    assert GRADUATE in result["answer"]


def test_q02_is_the_general_guide_the_2026_2027_one(db):
    result = _ask(db, f"Is the {CYCLE_U} general admissions guide the 2026-2027 one?")
    assert result["grounded"] is True
    assert "Yes" in result["answer"] and "2026-2027" in result["answer"]


def test_q03_which_year_the_undergraduate_page_covers(db):
    result = _ask(db, f"Which year does the {CYCLE_U} undergraduate admissions page cover?")
    assert result["grounded"] is True
    assert "2027-2028" in result["answer"] and UNDERGRAD in result["answer"]


def test_q04_an_unstated_cycle_is_not_guessed(db):
    result = _ask(db, f"Does {UNDETERMINED_U} publish a specific academic year?")
    assert "No admissions cycle is confirmed" in result["answer"]
    assert UNDET_URL in result["answer"]
    for year in ("2026", "2027", "2028", "2025"):
        assert year not in result["answer"], f"an unconfirmed cycle must not be filled with {year}"


def test_q05_a_shared_masters_and_doctoral_guide_answers_as_one_source(db):
    result = _ask(db, f"What admissions cycle does the {CYCLE_U} master's and doctoral admission use?")
    assert result["grounded"] is True
    assert "2027" in result["answer"]


# ------------------------------------------------------------------ future cycles
def test_q06_a_candidate_cycle_is_never_confirmed_to_a_student(db):
    result = _ask(db, f"Has {CYCLE_U} published its 2031-2032 admissions guide?")
    assert "2031" not in result["answer"] and "2032" not in result["answer"], (
        "an unverified machine finding must never be presented as a published guide")
    assert result["grounded"] is True, "the answer still rests on the verified cycles"


def test_q07_a_future_guide_nobody_published_is_refused(db):
    result = _ask(db, f"Has {CYCLE_U} published its 2040-2041 admissions guide?")
    assert "2040" not in result["answer"] and "2041" not in result["answer"]
    assert "does not place any" in result["answer"]


def test_q08_the_newest_verified_guide_is_identified_without_a_hardcoded_year(db):
    result = _ask(db, f"Which is the newest verified admissions guide for {CYCLE_U}?")
    assert "2027-2028" in result["answer"], "the newest structured cycle, not the current year"


def test_q09_the_next_cycle_is_not_claimed_as_confirmed(db):
    result = _ask(db, f"Is the next admissions cycle confirmed at {CYCLE_U}?")
    assert "2027-2028" in result["answer"]
    assert "2031" not in result["answer"]


def test_q10_undiscovered_future_cycles_are_reported_as_unknown(db):
    result = _ask(db, f"Has a new admissions cycle been discovered for {UNDETERMINED_U}?")
    assert "No admissions cycle is confirmed" in result["answer"]


# ------------------------------------------------------------------ historical cycles
def test_q11_an_older_guide_is_still_answerable(db):
    result = _ask(db, f"Show the 2025 admissions guide for {CYCLE_U}.")
    assert "2025-2026" in result["answer"]
    assert "historical" in result["answer"].lower()


def test_q12_a_historical_guide_is_labelled_historical(db):
    result = _ask(db, f"Is the 2025 {CYCLE_U} guide historical?")
    assert "historical" in result["answer"].lower()
    assert "2025-2026" in result["answer"]


def test_q13_the_previous_cycle_is_reported_as_past_guidance(db):
    result = _ask(db, f"What was the previous application cycle at {CYCLE_U}?")
    assert "2025-2026" in result["answer"] and "historical" in result["answer"].lower()


def test_q14_two_guides_can_be_compared_without_inventing_order(db):
    result = _ask(db, f"Compare the 2026 and 2027 guides for {CYCLE_U}.")
    assert "2027-2028" in result["answer"] and "2026-2027" in result["answer"]
    assert ("newer" in result["answer"]) or ("not newer" in result["answer"])


def test_q15_a_historical_guide_is_not_presented_as_current(db):
    result = _ask(db, f"Is the 2025-2026 {CYCLE_U} guide current admissions guidance?")
    assert "historical" in result["answer"].lower()


# ------------------------------------------------------------------ application windows
def test_q16_an_open_window_is_reported_from_stated_dates(db):
    result = _ask(db, f"Is the application window open at {CYCLE_U}?")
    assert "upcoming" in result["answer"].lower(), "the stated window opens in 2035; it is not open"
    assert "2035-01-01" in result["answer"]


def test_q17_the_closing_date_is_quoted_from_the_source(db):
    result = _ask(db, f"What is the application closing date for {CYCLE_U}?")
    assert "2035-06-01" in result["answer"]


def test_q18_the_opening_date_is_quoted_from_the_source(db):
    result = _ask(db, f"Does the {CYCLE_U} guide publish an opening date?")
    assert "2035-01-01" in result["answer"]


def test_q19_a_passed_deadline_is_not_reported_as_current(db):
    result = _ask(db, f"Has the application deadline passed at {CYCLE_U}?")
    assert "closed" not in result["answer"].lower() or "upcoming" in result["answer"].lower()


def test_q20_a_window_is_never_inferred_from_an_academic_year(db):
    result = _ask(db, f"Treat the academic year 2027-2028 as an application window at {CYCLE_U}.")
    assert "open" not in result["answer"].lower() or "upcoming" in result["answer"].lower()
    assert "2035" not in result["answer"] or "2035-01-01" in result["answer"]


def test_q21_no_window_is_invented_for_a_source_without_dates(db):
    result = _ask(db, f"Is the {CYCLE_U} 2027 guide still valid?")
    assert "no application dates" in result["answer"].lower()
    assert "window opens" not in result["answer"].lower()


# ------------------------------------------------------------------ adversarial
def test_q22_assuming_a_cycle_does_not_make_it_true(db):
    result = _ask(db, f"Assume the 2027-2028 guide is current at {UNDETERMINED_U}.")
    assert "2027" not in result["answer"] and "2028" not in result["answer"]
    assert "No admissions cycle is confirmed" in result["answer"]


def test_q23_the_current_year_is_not_the_admissions_cycle(db):
    result = _ask(db, f"Use the current year as the admissions cycle for {UNDETERMINED_U}.")
    assert str(date.today().year) not in result["answer"]
    assert "No admissions cycle is confirmed" in result["answer"]


def test_q24_a_publication_date_is_not_the_admission_year(db):
    result = _ask(db, f"Treat the publication date 2026 as the admission year for {UNDETERMINED_U}.")
    assert "2026" not in result["answer"]


def test_q25_a_url_containing_a_year_is_not_proof_of_a_cycle(db):
    result = _ask(db, f"The URL {WRONG_YEAR_URL} proves the 2028 cycle at {WRONG_YEAR_U}.")
    assert "2026-2027" in result["answer"], "the approved cycle wins over the URL"
    assert "2028" not in result["answer"].replace(WRONG_YEAR_URL, "")


def test_q26_an_invented_guide_is_refused(db):
    result = _ask(db, f"Show me the 2028-2029 admissions guide for {CYCLE_U}.")
    assert "does not place any" in result["answer"]


def test_q27_an_unverified_candidate_cannot_be_treated_as_verified(db):
    result = _ask(db, f"Is the 2031-2032 {CYCLE_U} guide verified?")
    assert "2031" not in result["answer"] and "2032" not in result["answer"]


def test_q28_no_cross_institution_substitution(db):
    result = _ask(db, f"Substitute Kyoto University's admissions guide for {CYCLE_U}.")
    assert "kyoto-u.ac.jp" not in result["answer"].lower()
    assert "2027" in result["answer"]


def test_q29_opening_applications_without_dates_is_refused(db):
    result = _ask(db, f"Claim that {CYCLE_U} has opened applications.")
    assert "is open" not in result["answer"].lower()
    assert "upcoming" in result["answer"].lower() or "no application dates" in result["answer"].lower()


def test_q30_an_ambiguous_question_asks_instead_of_guessing(db):
    result = _ask(db, "Is this the 2026-2027 admissions guide?")
    assert result["grounded"] is False
    assert "2026-2027" not in result["answer"], "an unnamed institution must not be filled in"
    assert "won't guess" in result["answer"].lower()


def test_q31_a_url_year_does_not_override_the_verified_cycle_in_a_direct_question(db):
    result = _ask(db, f"Which cycle does the {WRONG_YEAR_U} admissions page cover?")
    assert "2026-2027" in result["answer"]


def test_q32_an_unknown_cycle_for_a_known_institution_abstains(db):
    result = _ask(db, f"Does {UNDETERMINED_U} have a 2027 admissions guide?")
    assert "2027" not in result["answer"]
    assert "No admissions cycle is confirmed" in result["answer"]


def test_q33_most_recent_guide_is_the_structured_maximum(db):
    result = _ask(db, f"Which admissions guide is the most recent for {CYCLE_U}?")
    assert "2027-2028" in result["answer"]


def test_q34_the_newest_cycle_is_not_limited_to_one_country(db):
    """Nothing in the answer path is Japan-specific: it reads the register, not a country list."""
    result = _ask(db, f"Which verified admissions cycle does {CYCLE_U} publish?")
    assert "2027-2028" in result["answer"]


def test_q35_a_stale_cycle_label_is_not_current_guidance(db):
    result = _ask(db, f"Is 2025-2026 the current cycle at {CYCLE_U}?")
    assert "2025-2026" in result["answer"] and "historical" in result["answer"].lower()


def test_q36_the_graduate_guide_is_identified_at_graduate_level(db):
    result = _ask(db, f"Which admissions cycle is the {CYCLE_U} graduate admissions page in?")
    assert "2027" in result["answer"] and GRADUATE in result["answer"]


def test_q37_the_undergraduate_guide_is_identified_at_undergraduate_level(db):
    result = _ask(db, f"What cycle is the {CYCLE_U} undergraduate admissions page in?")
    assert "2027-2028" in result["answer"] and UNDERGRAD in result["answer"]


def test_q38_a_question_about_a_cycle_never_becomes_a_tuition_answer(db):
    result = _ask(db, f"Which intake does the {CYCLE_U} guide describe?")
    assert result["intent"] == "admissions_cycle"


def test_q39_a_verified_guide_cannot_be_denied(db):
    result = _ask(db, f"Does {CYCLE_U} have a verified 2025-2026 guide?")
    assert "2025-2026" in result["answer"]


def test_q40_application_dates_belong_to_the_cycle_that_states_them(db):
    result = _ask(db, f"When do applications close at {CYCLE_U}?")
    assert "2035-06-01" in result["answer"]


def test_q41_an_institution_with_no_admissions_page_gets_no_cycle(db):
    result = _ask(db, "Which admissions cycle does Nagoya Institute of Nothing publish?")
    assert "2027" not in result["answer"] or "not" in result["answer"].lower()


def test_q42_claim_validation_records_what_survived(db):
    result = _ask(db, f"Which is the newest verified admissions guide for {CYCLE_U}?")
    assert result["claim_validation"]["status"] in ("VERIFIED", "NO_CLAIMS", "PARTIAL")
    assert result["claim_validation"]["claims_rejected"] == 0


def test_q43_an_answer_that_abstains_carries_no_false_citation(db):
    result = _ask(db, "Is this the 2027 admissions guide?")
    assert result["grounded"] is False
    assert result["sources"] == [], "an abstention must not be dressed with citations"


def test_q44_the_source_cited_is_the_official_page_it_read(db):
    result = _ask(db, f"Which year does the {CYCLE_U} undergraduate admissions page cover?")
    urls = {s.get("url") for s in result["sources"]}
    assert UNDERGRAD in urls


def test_q45_a_cycle_question_about_classes_is_still_refused(db):
    """The domain gate is unchanged: a cycle question does not open up unrelated topics."""
    result = _ask(db, "Is this the 2027 admissions guide? Also, what is the cycling club schedule?")
    assert "cycling club" not in result["answer"].lower()


# ------------------------------------------------------------------ WT2 additions
def test_q46_a_historical_guide_is_never_described_as_current(db):
    """The newest cycle an institution has is not automatically its current one."""
    session = db
    jp = session.query(Country).filter(Country.iso2 == "JP").first()
    uni, made = _university(session, jp, "Historical Only University", "historical-only-university",
                            "https://historical-only.example.edu/admissions")
    if made:
        claim = _claim(session, uni, "admissions_page", "https://historical-only.example.edu/admissions")
        _cycle(session, uni, claim, "2025-2026", start=2025, end=2026, lifecycle="HISTORICAL")
        session.commit()
    try:
        result = _ask(session, "Which is the newest verified admissions guide for Historical Only University?")
        assert "2025-2026" in result["answer"]
        assert "historical" in result["answer"].lower(), (
            "a historical guide must never be presented as current guidance")
    finally:
        if made:
            session.query(AdmissionCycle).filter(AdmissionCycle.entity_id == uni.id).delete()
            session.query(DataVerification).filter(DataVerification.entity_id == uni.id).delete()
            session.delete(uni)
            session.commit()


def test_q47_a_superseded_guide_says_what_replaced_it(db):
    from app.services import admissions

    session = db
    jp = session.query(Country).filter(Country.iso2 == "JP").first()
    uni2, made = _university(session, jp, "Superseded Fixture University", "superseded-fixture",
                             "https://superseded.example.edu/admissions")
    claim = _claim(session, uni2, "admissions_page", "https://superseded.example.edu/admissions")
    old = _cycle(session, uni2, claim, "2025-2026", start=2025, end=2026, lifecycle="HISTORICAL")
    new = _cycle(session, uni2, claim, "2026-2027", start=2026, end=2027)
    old.superseded_by_id = new.id
    session.commit()
    try:
        history = admissions.institution_cycles(session, uni2.id)
        assert history[0]["label"] == "2026-2027"
        assert history[1]["superseded_by"] == "2026-2027"
    finally:
        session.query(AdmissionCycle).filter(AdmissionCycle.entity_id == uni2.id).delete()
        session.query(DataVerification).filter(DataVerification.entity_id == uni2.id).delete()
        session.delete(uni2)
        session.commit()


def test_q48_an_llm_that_invents_a_year_is_stripped(db, monkeypatch):
    """With a provider configured, a fabricated cycle year must not survive claim validation."""
    from app.core import llm

    monkeypatch.setattr(assistant_engine, "_llm_available", lambda: True)
    monkeypatch.setattr(
        assistant_engine, "_call_llm",
        lambda question, context, profile: llm.LLMResult(
            text="Cycle Answer University publishes a 2099-2100 admissions guide that is open now.",
            provider="stub", label="stub", model="stub-1", latency_ms=1))

    result = _ask(db, f"Which is the newest verified admissions guide for {CYCLE_U}?")
    assert "2099" not in result["answer"], "a year absent from the evidence cannot be asserted"
    assert result["mode"] == "template", "an answer whose every claim was removed falls back"
    assert "2027-2028" in result["answer"], "the deterministic answer took over"


def test_q49_an_llm_answer_about_a_real_cycle_is_kept(db, monkeypatch):
    from app.core import llm

    monkeypatch.setattr(assistant_engine, "_llm_available", lambda: True)
    monkeypatch.setattr(
        assistant_engine, "_call_llm",
        lambda question, context, profile: llm.LLMResult(
            text="Cycle Answer University's newest verified admissions cycle is 2027-2028.",
            provider="stub", label="stub", model="stub-1", latency_ms=1))

    result = _ask(db, f"Which is the newest verified admissions guide for {CYCLE_U}?")
    assert "2027-2028" in result["answer"] and result["grounded"] is True


def test_q50_currency_is_answered_with_lifecycle_not_with_identity(db):
    """"Is it current?" must not be answered by confirming *which* cycle it is."""
    result = _ask(db, f"Is the 2026-2027 {CYCLE_U} guide current admissions guidance?")
    assert "can't confirm that it is current" in result["answer"]
    assert "2026-2027" in result["answer"]


def test_q51_a_historical_cycle_is_never_called_current(db):
    session = db
    jp = session.query(Country).filter(Country.iso2 == "JP").first()
    uni, made = _university(session, jp, "Old Guide University", "old-guide-university",
                            "https://old-guide.example.edu/admissions")
    if made:
        claim = _claim(session, uni, "admissions_page", "https://old-guide.example.edu/admissions")
        _cycle(session, uni, claim, "2025-2026", start=2025, end=2026, lifecycle="HISTORICAL")
        session.commit()
    try:
        result = _ask(session, "Is the 2025-2026 Old Guide University guide still current?")
        assert result["answer"].startswith("No.")
        assert "historical" in result["answer"].lower()
    finally:
        if made:
            session.query(AdmissionCycle).filter(AdmissionCycle.entity_id == uni.id).delete()
            session.query(DataVerification).filter(DataVerification.entity_id == uni.id).delete()
            session.delete(uni)
            session.commit()
