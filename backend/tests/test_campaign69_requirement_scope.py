"""Campaign 69 — reading a requirement without misreading it.

Four ways a plausible extraction produces a *wrong* admissions fact, each measured during source
recovery for the first review batch:

1. **Overall score vs band floor.** "IELTS 6.5, with no band below 6.0" states two requirements. The
   catalogue holds 6.0 for Trent — the band floor — and preparing it as the overall score would tell
   students they qualify with a score the university refuses.
2. **One sentence, several tests.** UTA's page names TOEFL, IELTS and Duolingo in a row; reading it
   as one statement attached TOEFL's 79 to IELTS.
3. **Two scales for one test.** TOEFL "4 on the 6 point scale or a 79 on the 120 point scale" is one
   requirement, and 4.5 on the 2026 six-point scale is not comparable with 79 out of 120.
4. **A country row is not a general rule.** Coventry's page carries 117 country sections. A value
   under *Slovenia* is about Slovenian applicants; read as a general requirement it would become a
   rule the university never stated — and nothing would be more damaging than reading such a row as
   Bangladesh eligibility.
"""
from __future__ import annotations

from app.services import evidence_excerpt as ex
from app.services import requirement_parse as rp

# Measured wording from the institutions' own pages (values quoted, structure preserved).
UTA_ENGLISH = (
    "If your native language is not English, you must demonstrate a sufficient level of skill with "
    "the English language to ensure success in your studies. For TOEFL, we require a 4 on the 6 "
    "point scale or a 79 on the 120 point scale. For IELTS, we require a minimum score of 6.5. For "
    "Duolingo, we require a minimum score of 100 for all non-engineering majors and 105 for "
    "engineering majors.")


# ------------------------------------------------------------ overall score vs band floor
def test_overall_score_and_band_floor_stay_separate():
    requirement = rp.parse_test_statement("IELTS 6.5, with no band below 6.0", test="IELTS")
    assert requirement.overall == 6.5, "the overall requirement is 6.5, not the band floor"
    assert requirement.min_band == 6.0
    assert requirement.overall != requirement.min_band


def test_a_band_floor_is_never_returned_as_an_overall_score():
    """The catalogue holds 6.0 for Trent. It is the band floor, so it must not read as an overall."""
    requirement = rp.parse_test_statement("IELTS 6.5, with no band below 6.0", test="IELTS")
    assert requirement.overall != 6.0


def test_overall_before_and_after_the_word_overall():
    before = rp.parse_test_statement("IELTS 6.0 overall (minimum component score 5.5)", test="IELTS")
    after = rp.parse_test_statement("an overall score of 7.5 with no individual band below 6.0",
                                    test="IELTS")
    assert (before.overall, before.min_band) == (6.0, 5.5)
    assert (after.overall, after.min_band) == (7.5, 6.0)


# ------------------------------------------------------------ one sentence, several tests
def test_one_sentence_naming_three_tests_yields_three_distinct_facts():
    statements = {s.test: s for s in rp.parse_test_statements(UTA_ENGLISH)}
    assert set(statements) >= {"TOEFL", "IELTS", "Duolingo"}
    assert statements["IELTS"].overall == 6.5
    assert statements["Duolingo"].overall == 100.0
    assert statements["TOEFL"].overall == 79.0


def test_a_toefl_number_is_never_attached_to_ielts():
    statements = rp.parse_test_statements(UTA_ENGLISH)
    for statement in statements:
        if statement.test == "IELTS":
            assert statement.overall != 79.0
            assert statement.scale is None


# ------------------------------------------------------------ two scales, one requirement
def test_toefl_dual_scale_is_one_requirement_with_both_variants():
    statement = {s.test: s for s in rp.parse_test_statements(UTA_ENGLISH)}["TOEFL"]
    assert statement.overall == 79.0
    assert statement.scale == "120-point"
    assert any("4/6" in v for v in statement.variants)
    assert any("79/120" in v for v in statement.variants)


def test_the_2026_six_point_scale_is_recorded_as_its_own_requirement():
    requirement = rp.parse_test_statement(
        "TOEFL 2026 Onwards: a score of 4.5 or higher with a minimum of 4.0 in writing", test="TOEFL")
    assert requirement.overall == 4.5
    assert requirement.min_band == 4.0
    assert requirement.effective == "2026 Onwards"
    # 4.5 on a six-point scale is not comparable with 79 out of 120, and the comparison must know.
    assert requirement.overall < 50


def test_a_previous_intake_requirement_is_kept_with_its_era():
    requirement = rp.parse_test_statement("Pre 2026: 86 IBT with a minimum writing score of 20.",
                                          test="TOEFL")
    assert requirement.overall == 86.0
    assert requirement.min_band == 20.0
    assert requirement.effective == "Pre 2026"


def test_a_year_is_not_a_score():
    """'CAEL ... (starting July 2020)' once parsed as CAEL 2020."""
    assert rp.parse_test_statement("CAEL On-line (starting July 2020)", test="CAEL") is None


# ------------------------------------------------------------ GPA keeps its scope
def test_gpa_keeps_its_qualification_scope_and_scale():
    requirement = rp.parse_gpa("Have at least a 2.25 GPA on all transfer work")
    assert requirement.value == 2.25
    assert requirement.scale is None
    scaled = rp.parse_gpa("A minimum GPA of 3.0 on a 4.0 scale is required")
    assert (scaled.value, scaled.scale) == (3.0, 4.0)


# ------------------------------------------------------------ country scope
def _country_page(label: str, value: str = "6.0") -> str:
    return (f"<html><body><main><h1>Entry requirements</h1>"
            f"<h2>{label}</h2><h3>Undergraduate</h3>"
            f"<p>IELTS {value} overall with a minimum component score of 5.5.</p></main></body></html>")


def test_an_unknown_country_label_on_a_country_table_is_still_scoped():
    """Coventry's 117-row table includes countries absent from any hand-written list; 319 such rows
    once escaped into "general requirement"."""
    from app.services.requirement_parse import parse_test_statements
    countries = ("Afghanistan", "Albania", "Algeria", "Andorra", "Angola", "Argentina", "Armenia",
                 "Aruba", "Australia", "Austria", "Azerbaijan", "Bahrain", "Bangladesh", "Barbados",
                 "Belarus", "Belgium", "Belize", "Benin", "Bhutan", "Bolivia", "Botswana", "Brazil",
                 "Brunei", "Bulgaria", "Burundi", "Cambodia", "Cameroon", "Canada", "Chad", "Chile")
    html = "<html><body><main><h1>Entry requirements</h1>" + "".join(
        f"<h2>{c}</h2><h3>Undergraduate</h3><p>IELTS 6.0 overall (minimum component score 5.5).</p>"
        for c in countries) + "</main></body></html>"
    blocks = ex.blocks(html)
    assert ex.page_is_sectioned(blocks) is True
    scopes = {ex.section_scope(b.headings, ex.DEFAULT_COUNTRIES, sectioned=True)
              for b in blocks if b.tag == "p"}
    assert any(s and s.startswith("SECTION:") for s in scopes), "unknown labels must stay scoped"
    assert None not in scopes, "no passage on a country table may look unscoped"
    assert parse_test_statements("IELTS 6.0 overall (minimum component score 5.5)")


def test_an_ordinary_admissions_page_is_not_treated_as_a_country_table():
    """Measured boundary: ordinary pages carry 3-15 short headings, Coventry's table carries 117. A
    low threshold hid UTA's real requirement by calling its sections 'scopes'."""
    headings = ["Admission Requirements", "Application Priority Dates", "Connect with Admissions",
                "Dates, Deadlines, Requirements", "Find your Admissions Counselor",
                "Individual Holistic Review", "International First-year Students",
                "Merit-Based Scholarship Deadlines", "Office of Admissions", "How To Apply",
                "Submit the Application", "English Language Test Scores", "Tuition and Fees",
                "Housing Options", "Contact Us"]
    body = "".join(f"<h2>{h}</h2><p>International applicants should review this section carefully "
                   f"before applying to the university.</p>" for h in headings)
    html = f"<html><body><main>{body}</main></body></html>"
    blocks = ex.blocks(html)
    assert ex.page_is_sectioned(blocks) is False
    assert ex.section_scope(["Admission Requirements"], ex.DEFAULT_COUNTRIES,
                            sectioned=False) is None


def test_a_bangladesh_section_is_identified_and_is_not_a_general_rule():
    bangladesh = ex.extract_excerpt(_country_page("Bangladesh"), "6.0")
    slovenia = ex.extract_excerpt(_country_page("Slovenia"), "6.0")
    assert bangladesh.scope == ex.BANGLADESH
    assert slovenia.scope == "Slovenia"
    assert slovenia.scope != ex.BANGLADESH


# ------------------------------------------------------------ institution identity
def test_trent_is_the_canadian_institution_and_not_nottingham_trent():
    """The brief named Nottingham Trent (UK); the catalogue holds Trent University (Canada). A
    source from one is not evidence for the other."""
    from app.core.database import SessionLocal
    from app.models.education import Country, University

    db = SessionLocal()
    try:
        trent = db.query(University).filter(University.name.like("%Trent%")).all()
        assert trent, "the catalogue should carry Trent University"
        names = {u.name for u in trent}
        assert not any("Nottingham" in name for name in names), \
            "Nottingham Trent must not be substituted for Trent University"
        canadian = [u for u in trent if db.get(Country, u.country_id).iso_code == "CA"]
        assert canadian, "Trent University is a Canadian institution"
    finally:
        db.close()


# ------------------------------------------------------------ nothing here decides
def test_parsing_never_produces_a_verification():
    """A parsed requirement is evidence to inspect. The parser has no status, no reviewer, no audit."""
    statement = rp.parse_test_statement("IELTS 6.5, with no band below 6.0", test="IELTS")
    payload = statement.as_dict()
    assert "status" not in payload or payload.get("status") is None
    assert "verified_by" not in payload
    assert "verified_at" not in payload


# ------------------------------------------------------------ scores that are not scores
def test_a_duration_is_never_a_score():
    """'within 28 days of your visa expiry' once parsed as PTE 28."""
    assert rp.plausible_score("PTE", 28.0, raw="as long as your new course starts within 28 days of "
                                                 "your visa expiry") is False
    assert rp.plausible_score("IELTS", 3.0) is False, "IELTS has no 3.0 overall"
    assert rp.plausible_score("IELTS", 6.5) is True


def test_toefl_ranges_depend_on_the_scale():
    assert rp.plausible_score("TOEFL", 4.5, scale=None) is True, "the 2026 six-point scale"
    assert rp.plausible_score("TOEFL", 79.0, scale="120-point") is True
    assert rp.plausible_score("TOEFL", 6.0, scale="120-point") is False, "6 is not a 120-point total"
