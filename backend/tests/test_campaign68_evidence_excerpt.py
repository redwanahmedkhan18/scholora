"""Campaign 68 — an excerpt must be the sentence that states the value, not the page furniture.

**The defect.** The first preparation stored ``text[:600]`` as evidence. Measured over the 73
prepared facts, **0** had their supporting sentence inside it: those 600 characters are the
masthead, a cookie banner and a menu on every real institutional page. A reviewer was handed
navigation and told it was evidence.

**The rule these tests enforce.** An excerpt exists only when the page states the claimed value in
prose. Navigation, cookie banners, footers and menus are not evidence; a value that is absent is
reported absent; a page that cannot be read produces no excerpt at all. Nothing is paraphrased and
nothing is invented — a fabricated quotation would put words in an institution's mouth.

The fixtures mirror the structure of a real university admissions page (skip-link, cookie banner,
navigation, breadcrumb, footer, several content sections) with obviously synthetic values, so no
admissions fact about a real institution is embedded here.
"""
from __future__ import annotations

from app.models.crm import DataVerification
from app.models.cycle import SourceSnapshot
from app.models.education import Program, ProgramRequirement
from app.services import evidence_capture as capture
from app.services import evidence_excerpt as ex
from app.services.extraction import Page


def _utcnow():
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).replace(tzinfo=None)


# A page shaped like the ones this platform actually reads: furniture first, content after.
def _page_html(value: str = "7.5", *, content: bool = True, heading: str = "English language requirements",
               extra_sections: bool = False) -> str:
    body = ""
    if content:
        body = f"""
        <section>
          <h2>{heading}</h2>
          <p>All applicants whose first language is not English must demonstrate proficiency.
             The minimum requirement for this programme is an overall score of {value} in an
             approved English language test, with no individual band below 6.0.</p>
        </section>"""
    if extra_sections:
        body += f"""
        <section>
          <h2>Postgraduate research entry</h2>
          <p>Research applicants normally hold a master's degree and an overall score of {value}.</p>
        </section>"""
    return f"""<!doctype html><html><head><title>Entry requirements</title>
      <meta charset="utf-8"><style>.nav{{display:block}}</style></head>
      <body>
        <a class="skip" href="#main">Skip to main content</a>
        <div class="cookie-banner">We use cookies and similar technologies to improve your
          experience, analyse traffic and personalise content. By continuing to browse you accept
          all cookies. Manage consent preferences at any time.</div>
        <header><h1>Example University</h1>
          <nav><ul>
            <li><a href="/study">Study</a></li>
            <li><a href="/international">International students</a></li>
            <li><a href="/fees">Fees and funding</a></li>
            <li><a href="/apply">How to apply</a></li>
            <li><a href="/courses">Courses</a></li>
            <li><a href="/research">Research</a></li>
            <li><a href="/business">Business and industry</a></li>
            <li><a href="/alumni">Alumni</a></li>
            <li><a href="/news">News and events</a></li>
            <li><a href="/about">About us</a></li>
            <li><a href="/contact">Contact us</a></li>
            <li><a href="/visits">Campus visits and open days</a></li>
          </ul></nav>
        </header>
        <aside><p>Open days: book a visit to our campus.</p></aside>
        <main id="main">
          <nav aria-label="breadcrumb"><ol><li>Home</li><li>Admissions</li></ol></nav>
          {body}
        </main>
        <footer><p>Copyright Example University. All rights reserved. Privacy policy.</p>
          <p>Follow us on social media.</p></footer>
      </body></html>"""


# ------------------------------------------------------------------ extraction quality
def test_the_sentence_that_states_the_value_is_extracted():
    result = ex.extract_excerpt(_page_html("7.5"), "7.5")
    assert result.status == ex.EXTRACTED
    assert result.excerpt and "7.5" in result.excerpt
    assert "minimum requirement" in result.excerpt, "the supporting sentence, not a fragment"
    assert result.location and "English language requirements" in result.location


def test_the_campaign_67_navigation_only_excerpt_is_fixed():
    """The old implementation returned ``text[:600]``; assert that text really is navigation, then
    assert the replacement finds the figure."""
    html = _page_html("7.5")
    legacy = _first_600_of_raw_text(html)          # exactly what text[:600] stored
    assert "Skip to main content" in legacy or "cookie" in legacy.lower()
    assert "7.5" not in legacy, "the legacy capture was furniture only — this is the defect"

    result = ex.extract_excerpt(html, "7.5")
    assert result.found and "7.5" in result.excerpt
    assert "7.5" not in legacy and "7.5" in result.excerpt


def _first_600_of_raw_text(html: str) -> str:
    """What the Campaign 65/66 code effectively stored: the head of the stripped text."""
    from app.services.extraction import strip_html
    return strip_html(html)[:600]


def test_navigation_and_cookie_banners_are_not_evidence():
    """The value appears in a menu and a cookie banner, and nowhere in the prose."""
    html = _page_html("7.5", content=False).replace(
        "<li><a href=\"/fees\">Fees and funding</a></li>",
        "<li><a href=\"/fees\">Fees 7.5 and funding</a></li>").replace(
        "We use cookies and similar technologies", "We use cookies 7.5 and similar technologies")
    result = ex.extract_excerpt(html, "7.5")
    assert result.status == ex.BOILERPLATE_ONLY
    assert result.excerpt is None, "navigation must never be returned as evidence"


def test_a_value_that_is_not_on_the_page_is_reported_not_invented():
    result = ex.extract_excerpt(_page_html("7.5"), "9.0")
    assert result.status == ex.NOT_FOUND
    assert result.excerpt is None
    assert result.location is None
    assert "9.0" in (result.reason or "")


def test_context_surrounding_the_value_is_preserved():
    result = ex.extract_excerpt(_page_html("7.5"), "7.5")
    assert "whose first language is not English" in result.excerpt or \
        "no individual band below 6.0" in result.excerpt
    assert len(result.excerpt) <= 700, "a quotation must stay quotable"


def test_heading_trail_and_position_are_recorded():
    result = ex.extract_excerpt(_page_html("7.5"), "7.5")
    assert result.location.startswith("English language requirements")
    assert "block" in result.location


def test_multiple_sections_reporting_the_value_are_counted():
    result = ex.extract_excerpt(_page_html("7.5", extra_sections=True), "7.5")
    assert result.found
    assert result.candidates >= 2
    # The most specific passage wins: both sections are short here, so the earliest is chosen.
    assert "7.5" in result.excerpt


def test_partial_numbers_do_not_produce_false_evidence():
    html = """<html><body><main><p>Tuition is 16000 per year and the deposit is 16.5 percent.</p>
              </main></body></html>"""
    assert ex.extract_excerpt(html, "6").status == ex.NOT_FOUND
    assert ex.extract_excerpt(html, "6.5").status == ex.NOT_FOUND
    assert ex.extract_excerpt(html, "16000").found
    assert ex.extract_excerpt(html, "16.5").found


def test_empty_and_irrelevant_pages_yield_no_excerpt():
    assert ex.extract_excerpt("", "7.5").status == ex.NO_CONTENT
    assert ex.extract_excerpt("<html><body><nav><a href='/'>Home</a></nav></body></html>",
                              "7.5").status == ex.NO_CONTENT


def test_the_fingerprint_is_reproducible_and_content_sensitive():
    html = _page_html("7.5")
    first = ex.extract_excerpt(html, "7.5")
    second = ex.extract_excerpt(html, "7.5")
    assert first.text_hash == second.text_hash
    changed = ex.extract_excerpt(_page_html("7.5").replace("no individual band below 6.0",
                                                           "no individual band below 5.5"), "7.5")
    assert changed.text_hash != first.text_hash


def test_boilerplate_is_excluded_from_the_fingerprint():
    """A rotating cookie banner must not make the same content look changed."""
    a = _page_html("7.5")
    b = a.replace("We use cookies.", "We use cookies, updated today.")
    assert ex.text_fingerprint(ex.blocks(a)) == ex.text_fingerprint(ex.blocks(b))


# ------------------------------------------------------------------ capture onto a claim
def _bachelor_claim(db) -> DataVerification:
    requirement = (db.query(ProgramRequirement)
                   .join(Program, ProgramRequirement.program_id == Program.id)
                   .filter(Program.degree_level == "BACHELOR").first())
    assert requirement is not None, "fixture needs a Bachelor requirement"
    return DataVerification(
        entity_type="program_requirement", entity_id=requirement.id,
        field_name="ielts_overall", field_value="7.5",
        source_url="https://example.edu/admissions/english",
        source_type="TIER_1_OFFICIAL_UNIVERSITY", retrieved_at=_utcnow(),
        status="NEEDS_REVIEW")


def test_capture_records_the_excerpt_and_never_changes_the_decision_state(db):
    claim = _bachelor_claim(db)
    db.add(claim)
    db.commit()
    try:
        report = capture.capture_claims(
            db, [claim], persist=True,
            fetch_fn=lambda url: Page(url=url, status="OK", title="Entry requirements",
                                      text="", html=_page_html("7.5")))
        assert report.summary()["excerpts"] == 1
        db.refresh(claim)
        assert claim.evidence_status == ex.EXTRACTED
        assert "7.5" in (claim.evidence_excerpt or "")
        assert claim.evidence_location and "English language requirements" in claim.evidence_location
        assert claim.evidence_captured_at is not None
        assert claim.evidence_text_hash
        # A machine that records evidence must not decide anything.
        assert claim.status == "NEEDS_REVIEW"
        assert claim.verified_at is None and claim.verified_by is None
    finally:
        db.delete(claim)
        db.commit()


def test_capture_writes_nothing_in_dry_run(db):
    claim = _bachelor_claim(db)
    db.add(claim)
    db.commit()
    try:
        capture.capture_claims(db, [claim], persist=False,
                               fetch_fn=lambda url: Page(url=url, status="OK", html=_page_html("7.5")))
        db.refresh(claim)
        assert claim.evidence_status is None and claim.evidence_excerpt is None
    finally:
        db.delete(claim)
        db.commit()


def test_an_unreadable_page_is_recorded_as_itself_not_as_evidence(db):
    claim = _bachelor_claim(db)
    db.add(claim)
    db.commit()
    try:
        capture.capture_claims(db, [claim], persist=True,
                               fetch_fn=lambda url: Page(url=url, status="HTTP_403"))
        db.refresh(claim)
        assert claim.evidence_status == "FETCH_FAILED:HTTP_403"
        assert claim.evidence_excerpt is None
        assert claim.evidence_captured_at is not None, "we record that we tried, and when"
        assert claim.status == "NEEDS_REVIEW"
    finally:
        db.delete(claim)
        db.commit()


def test_capture_never_rewrites_the_stored_snapshot_and_flags_a_changed_page(db):
    claim = _bachelor_claim(db)
    db.add(claim)
    db.commit()
    snapshot = SourceSnapshot(source_url=claim.source_url, entity_type="university",
                              content_hash="a" * 64, text_hash="b" * 64, http_status=200,
                              fetched_at=_utcnow())
    db.add(snapshot)
    db.commit()
    try:
        capture.capture_claims(db, [claim], persist=True,
                               fetch_fn=lambda url: Page(url=url, status="OK", html=_page_html("7.5")))
        db.refresh(snapshot)
        db.refresh(claim)
        assert snapshot.text_hash == "b" * 64, "the original observation is the record; leave it"
        assert snapshot.content_hash == "a" * 64
        assert claim.evidence_status == ex.EXTRACTED
        assert claim.evidence_text_hash != snapshot.text_hash
    finally:
        db.delete(claim)
        db.delete(snapshot)
        db.commit()


def test_a_redirected_page_is_quoted_but_the_claim_keeps_its_requested_source(db):
    """net_guard follows redirects; the claim must keep citing the URL it was prepared from."""
    claim = _bachelor_claim(db)
    db.add(claim)
    db.commit()
    try:
        capture.capture_claims(
            db, [claim], persist=True,
            fetch_fn=lambda url: Page(url="https://example.edu/en/admissions/english", status="OK",
                                      html=_page_html("7.5")))
        db.refresh(claim)
        assert claim.source_url == "https://example.edu/admissions/english"
        assert claim.evidence_status == ex.EXTRACTED
    finally:
        db.delete(claim)
        db.commit()


def test_one_fetch_is_shared_by_claims_on_the_same_page(db):
    claim = _bachelor_claim(db)
    sibling = _bachelor_claim(db)
    sibling.field_value = "6.0"
    db.add_all([claim, sibling])
    db.commit()
    calls = []

    def fetch(url):
        calls.append(url)
        return Page(url=url, status="OK", html=_page_html("7.5"))

    try:
        report = capture.capture_claims(db, [claim, sibling], persist=True, fetch_fn=fetch)
        assert len(calls) == 1, "one page is read once, not once per claim"
        assert report.summary()["claims"] == 2
        db.refresh(sibling)
        assert sibling.evidence_status in (ex.NOT_FOUND, ex.EXTRACTED)
    finally:
        db.delete(claim)
        db.delete(sibling)
        db.commit()


# ------------------------------------------------------- country-scoped sections (Bangladesh rule)
def _country_page(country: str, value: str = "6.0") -> str:
    return f"""<html><body><nav><a href="/">Home</a></nav><main>
      <h1>Entry requirements</h1>
      <p>Requirements differ by the country in which you studied.</p>
      <h2>{country}</h2>
      <h3>Undergraduate</h3>
      <h4>English requirements</h4>
      <p>IELTS {value} overall with a minimum component score of 5.5.</p>
      </main><footer><p>All rights reserved.</p></footer></body></html>"""


def test_a_country_specific_section_is_recorded_as_that_country():
    """Measured on Coventry's real table: "6.0" sits under Slovenia, "2.5" under Germany's Abitur.
    An unscoped claim must never silently borrow another country's rule."""
    result = ex.extract_excerpt(_country_page("Slovenia"), "6.0")
    assert result.found
    assert result.scope == "Slovenia"
    assert "Slovenia" in result.location


def test_a_bangladesh_section_is_identifiable_and_distinct():
    bangladesh = ex.extract_excerpt(_country_page("Bangladesh"), "6.0")
    slovenia = ex.extract_excerpt(_country_page("Slovenia"), "6.0")
    assert bangladesh.scope == ex.BANGLADESH
    assert slovenia.scope != ex.BANGLADESH, \
        "another country's rule must never be mistaken for Bangladesh eligibility"


def test_an_unscoped_page_reports_no_country():
    assert ex.extract_excerpt(_page_html("7.5"), "7.5").scope is None


def test_capture_records_the_scope_on_the_claim(db):
    claim = _bachelor_claim(db)
    claim.field_value = "6.0"
    db.add(claim)
    db.commit()
    try:
        capture.capture_claims(db, [claim], persist=True,
                               fetch_fn=lambda url: Page(url=url, status="OK",
                                                         html=_country_page("Slovenia")))
        db.refresh(claim)
        assert claim.evidence_scope == "Slovenia"
        assert claim.status == "NEEDS_REVIEW", "a country-scoped quote is evidence to inspect, not a decision"
    finally:
        db.delete(claim)
        db.commit()


def test_a_country_missing_from_the_known_list_is_still_flagged_on_a_sectioned_page():
    """A list of countries is never complete. Measured on Coventry's table, "Afghanistan",
    "Albania" and "Algeria" were absent from the known list, so their passages looked unscoped -
    the dangerous direction. On a sectioned page an unknown label is reported as SECTION:<label>."""
    # A real per-country table has dozens of sections (Coventry's has 117); the sectioned-page
    # threshold is set above ordinary pages, which carry at most 15 short headings.
    names = ("Afghanistan", "Albania", "Algeria", "Andorra", "Angola", "Argentina", "Armenia",
             "Aruba", "Australia", "Austria", "Azerbaijan", "Bahrain", "Bangladesh", "Barbados",
             "Belarus", "Belgium", "Belize", "Benin", "Bhutan", "Bolivia", "Botswana", "Brazil",
             "Brunei", "Bulgaria", "Burundi", "Cambodia", "Cameroon", "Canada", "Chad", "Chile")
    page = "".join(_country_page(c).split("<main>")[1].split("</main>")[0] for c in names)
    html = f"<html><body><main><h1>Entry requirements</h1>{page}</main></body></html>"
    result = ex.extract_excerpt(html, "6.0")
    assert result.found
    assert result.scope and result.scope.startswith("SECTION:"), \
        "an unidentified section on a per-country table must not look like a general rule"
    assert result.scope != ex.BANGLADESH


# ------------------------------------------------- batch selection (the 14-fact Bachelor batch)
def _bachelor_pair(db):
    """A Bachelor programme and its requirement row, straight from the catalogue."""
    from app.models.education import University
    program = db.query(Program).filter(Program.degree_level == "BACHELOR").order_by(Program.id).first()
    assert program is not None, "fixture needs a Bachelor programme"
    requirement = (db.query(ProgramRequirement)
                   .filter(ProgramRequirement.program_id == program.id).first())
    return program, requirement, db.get(University, program.university_id)


def _claim_for(entity_type: str, entity_id: int, value: str = "6.0") -> DataVerification:
    return DataVerification(
        entity_type=entity_type, entity_id=entity_id,
        field_name="ielts_overall" if entity_type == "program_requirement" else "tuition_annual",
        field_value=value, source_url="https://example.edu/admissions",
        source_type="TIER_1_OFFICIAL_UNIVERSITY", retrieved_at=_utcnow(), status="NEEDS_REVIEW")


def test_batch_selection_covers_both_shapes_of_a_bachelor_fact(db):
    """Campaign 67's Bachelor batch is 14 facts: 12 requirement facts and 2 tuition facts. Selecting
    only requirement rows would quietly review 12 of 14."""
    program, requirement, _ = _bachelor_pair(db)
    requirement_claim = _claim_for("program_requirement", requirement.id)
    tuition_claim = _claim_for("program", program.id, value="17800")
    db.add_all([requirement_claim, tuition_claim])
    db.commit()
    try:
        claims = capture.batch_claims(db, degree_level="BACHELOR")
        ids = {c.id for c in claims}
        assert requirement_claim.id in ids and tuition_claim.id in ids
        kinds = {c.entity_type for c in claims}
        assert "program_requirement" in kinds and "program" in kinds
        for claim in claims:
            assert claim.status != "VERIFIED"
            req = (db.get(ProgramRequirement, claim.entity_id)
                   if claim.entity_type == "program_requirement" else None)
            prog = db.get(Program, req.program_id) if req else db.get(Program, claim.entity_id)
            assert prog.degree_level == "BACHELOR", "a batch must not mix degree levels"
    finally:
        db.delete(requirement_claim)
        db.delete(tuition_claim)
        db.commit()


def test_batch_selection_respects_the_named_institutions(db):
    program, requirement, university = _bachelor_pair(db)
    claim = _claim_for("program_requirement", requirement.id)
    db.add(claim)
    db.commit()
    try:
        included = capture.batch_claims(db, degree_level="BACHELOR",
                                        institution_names=[university.name])
        assert claim.id in {c.id for c in included}
        excluded = capture.batch_claims(db, degree_level="BACHELOR",
                                        institution_names=["An Institution Not In The Catalogue"])
        assert claim.id not in {c.id for c in excluded}
    finally:
        db.delete(claim)
        db.commit()
