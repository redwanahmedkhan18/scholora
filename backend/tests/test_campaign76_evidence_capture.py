"""Campaign 76 — evidence capture, scope and honesty (brief §10 items 1-12).

These tests exercise the *existing* capture pipeline (`services.evidence_capture` +
`services.evidence_excerpt`) with pages shaped like the two real sources this campaign found:

* a university's own country table with a **Bangladesh** section;
* an affiliate's country table with a Bangladesh section, for a delivery outside Scholara's scopes.

No network is used: the pages are inline fixtures, so the assertions stay deterministic and the
campaign never re-fetches a live page to make a test pass.
"""
from __future__ import annotations

import pytest
from app.core import verification_policy as policy
from app.core.database import SessionLocal
from app.models.crm import DataVerification
from app.services import eligibility_assessment as engine
from app.services import evidence_capture
from app.services import evidence_excerpt as ex

from c75_helpers import (
    APPLICANT_BANGLADESH,
    CORE_REQUIREMENT,
    REVIEWER,
    cleanup,
    make_program,
    make_requirement,
    make_university,
    utc,
)

#: Coventry's own page, reduced to the shape that matters: a Bangladesh section among others.
COVENTRY_PAGE = """<html><head><title>International entry requirements | Coventry University</title></head>
<body><h1>Entry requirements</h1>
<div class="js-r-sa js-c-albania"><h2>Albania</h2>
  <h3>Undergraduate</h3><ul><li>Successful completion of Dëftesë Pjekurie with an average grade of 9.</li>
  <li>IELTS 6.0</li></ul></div>
<div class="js-r-sa js-c-bangladesh"><h2>Bangladesh</h2><p>Recruitment is currently paused.</p></div>
<div class="js-r-sa js-c-slovenia"><h2>Slovenia</h2><ul><li>IELTS 5.5</li></ul></div>
</body></html>"""

#: IBA's page, reduced to the Bangladesh section that states the three-year bachelor's rule.
IBA_PAGE = """<html><head><title>International Qualifications - A Guideline</title></head>
<body><h1>International Qualifications</h1><h2>Bangladesh</h2>
<h3>Undergraduate Degrees</h3>
<p>Students who have passed the Higher Secondary Certificate with a minimum GPA of 3.5 or the
equivalent of 65% of the total GPA.</p>
<h3>Post Graduate Degrees</h3>
<p>Students must have a three-year bachelor\u2019s and obtained at least a Second Class/2.25 CGPA
(on a 4.0 scale) or better.</p>
<h2>Brazil</h2><h3>Post Graduate Degrees</h3>
<p>Students must have a Bacharel/Licenciado (4 years) and obtained at least a 6.5/65.</p>
</body></html>"""

#: The same sentence on a page with no country sections at all: it is not a Bangladesh statement.
UNSCOPED_PAGE = """<html><body><h1>Entry requirements</h1>
<p>Students must have a three-year bachelor\u2019s and obtained at least a Second Class/2.25 CGPA
(on a 4.0 scale) or better.</p></body></html>"""

IBA_VALUE = ("a three-year bachelor\u2019s and obtained at least a Second Class/2.25 CGPA")
PAUSED_VALUE = "Recruitment is currently paused"


@pytest.fixture()
def db():
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()


def _page(html: str, url: str = "https://c76.example.edu/entry-requirements/"):
    from app.services import extraction

    return extraction.Page(url, "OK", extraction.page_title(html), extraction.strip_html(html), html)


def _claim(db, **overrides) -> DataVerification:
    values = {"entity_type": "university", "entity_id": 0,
              "field_name": "bangladesh_eligibility", "field_value": PAUSED_VALUE,
              "source_url": "https://c76.example.edu/entry-requirements/",
              "source_type": "TIER_1_OFFICIAL_UNIVERSITY", "retrieved_at": utc(-1),
              "status": "NEEDS_REVIEW"}
    values.update(overrides)
    row = DataVerification(**values)
    db.add(row)
    db.flush()
    return row


def _capture(db, claim, html):
    page = _page(html, url=claim.source_url or "https://c76.example.edu/entry-requirements/")
    return evidence_capture.capture_claims(db, [claim], persist=True,
                                           fetch_fn=lambda url: page)


def test_1_the_existing_pipeline_captures_the_candidate_source(db):
    claim = _claim(db, field_value=IBA_VALUE)
    db.commit()
    try:
        report = _capture(db, claim, IBA_PAGE)
        db.refresh(claim)
        assert report.results[0].status == ex.EXTRACTED
        assert claim.evidence_status == ex.EXTRACTED
        assert claim.evidence_excerpt
    finally:
        db.rollback()
        db.delete(claim)
        db.commit()


def test_2_the_exact_excerpt_is_preserved_not_paraphrased(db):
    claim = _claim(db, field_value=IBA_VALUE)
    db.commit()
    try:
        _capture(db, claim, IBA_PAGE)
        db.refresh(claim)
        excerpt = " ".join((claim.evidence_excerpt or "").split())
        # The quotation contains the sentence as written, including the threshold and the duration.
        assert "three-year bachelor\u2019s" in excerpt
        assert "2.25 CGPA" in excerpt
        assert "(on a 4.0 scale)" in excerpt
        # Nothing wider is asserted: the excerpt never mentions another country's requirement.
        assert "Bacharel" not in excerpt
    finally:
        db.rollback()
        db.delete(claim)
        db.commit()


def test_3_the_heading_trail_is_preserved(db):
    claim = _claim(db, field_value=IBA_VALUE)
    db.commit()
    try:
        _capture(db, claim, IBA_PAGE)
        db.refresh(claim)
        location = claim.evidence_location or ""
        assert "Bangladesh" in location
        assert "Post Graduate" in location or "Postgraduate" in location
        assert "block" in location, "the position within the page is part of the trail"
    finally:
        db.rollback()
        db.delete(claim)
        db.commit()


def test_4_the_content_fingerprint_is_deterministic():
    first = ex.text_fingerprint(ex.blocks(IBA_PAGE))
    second = ex.text_fingerprint(ex.blocks(IBA_PAGE))
    other = ex.text_fingerprint(ex.blocks(COVENTRY_PAGE))
    assert first and first == second
    assert first != other
    assert len(first) == 64


def test_5_the_bangladesh_scope_is_retained(db):
    claim = _claim(db, field_value=IBA_VALUE)
    db.commit()
    try:
        _capture(db, claim, IBA_PAGE)
        db.refresh(claim)
        assert claim.evidence_scope == "Bangladesh"
    finally:
        db.rollback()
        db.delete(claim)
        db.commit()


def test_6_general_evidence_cannot_be_relabelled_as_bangladesh_specific(db):
    """The same sentence with no country section must not acquire a Bangladesh scope."""
    claim = _claim(db, field_value=IBA_VALUE)
    db.commit()
    try:
        _capture(db, claim, UNSCOPED_PAGE)
        db.refresh(claim)
        assert claim.evidence_excerpt, "the sentence is still found"
        assert claim.evidence_scope != "Bangladesh", \
            "an unscoped passage is not evidence about Bangladeshi applicants"
        # And the engine's Bangladesh reader is not fooled either: no claim of the recognised
        # outcome values exists, so the answer stays unverified regardless of this passage.
        from app.services import bangladesh

        assert bangladesh.eligibility(db, university_id=claim.entity_id)["verified"] is False
    finally:
        db.rollback()
        db.delete(claim)
        db.commit()


def test_7_an_affiliated_sources_authority_is_not_overstated(db):
    """The affiliate's statement is recorded at third-party tier: it can never be presented as a
    university's official rule, whatever a reviewer later decides."""
    claim = _claim(db, entity_type="external_institution", entity_id=0,
                   source_type="TIER_7_THIRD_PARTY", field_value=IBA_VALUE)
    db.commit()
    try:
        _capture(db, claim, IBA_PAGE)
        db.refresh(claim)
        decision = policy.evaluate_record(db, claim, entity_type="external_institution")
        # The claim is not approved, so it is unusable for a second reason as well; the tier is the
        # structural guarantee that survives an approval.
        assert decision.usable is False
        assert policy.evaluate({"confidence": "VERIFIED", "verified_at": utc(-1),
                                "verified_by": REVIEWER, "source_url": claim.source_url,
                                "source_type": "TIER_7_THIRD_PARTY",
                                "review_due_at": utc(30)}).usable is False
    finally:
        db.rollback()
        db.delete(claim)
        db.commit()


def test_8_capture_does_not_verify_the_claim(db):
    claim = _claim(db)
    db.commit()
    try:
        _capture(db, claim, COVENTRY_PAGE)
        db.refresh(claim)
        assert claim.status == "NEEDS_REVIEW"
        assert claim.verified_at is None
        assert claim.verified_by is None
        # The quotation is the sentence as published, punctuation included.
        assert claim.evidence_excerpt.strip() == PAUSED_VALUE + "."
    finally:
        db.rollback()
        db.delete(claim)
        db.commit()


def test_9_capture_is_not_a_human_review_decision(db):
    """A captured claim still cannot reach a student: the read path requires an approved claim."""
    uni = make_university(db, slug="c76-capture-university", name="C76 Capture University")
    claim = _claim(db, entity_id=uni.id, source_type="TIER_1_OFFICIAL_UNIVERSITY")
    db.commit()
    try:
        _capture(db, claim, COVENTRY_PAGE)
        db.refresh(claim)
        assert claim.evidence_excerpt
        from app.services import review

        with pytest.raises(review.ReviewError):
            review.resolve_field(db, claim, status="VERIFIED", actor_email="", note="anonymous")
        db.rollback()
        decision = policy.evaluate_record(db, claim, entity_type="university")
        assert decision.usable is False and decision.reason == policy.REASON_NOT_VERIFIED
    finally:
        db.rollback()
        cleanup(db, None, uni)


def test_10_a_narrow_claim_cannot_be_applied_outside_its_scope(db):
    """The affiliate's rule is recorded against an external institution; it must not answer for a
    university in the catalogue."""
    uni = make_university(db, slug="c76-scope-university", name="C76 Scope University")
    program = make_program(db, uni, slug="c76-scope-program", name="MSc Scope Studies")
    make_requirement(db, program, **CORE_REQUIREMENT)
    # A *verified* claim, but for the external institution only.
    external = DataVerification(entity_type="external_institution", entity_id=0,
                                field_name="bangladesh_eligibility",
                                field_value="VERIFIED_BANGLADESH_ELIGIBLE",
                                source_url="https://c76.example.edu/iba",
                                source_type="TIER_1_OFFICIAL_UNIVERSITY",
                                status="VERIFIED", verified_at=utc(-1), verified_by=REVIEWER,
                                review_due_at=utc(60))
    db.add(external)
    db.commit()
    try:
        result = engine.assess(db, program, dict(APPLICANT_BANGLADESH))
        equivalency = next(d for d in result["dimensions"] if d["key"] == "academic_equivalency")
        assert equivalency["outcome"] == engine.OUTCOME_UNKNOWN
        assert result["verdict"] == engine.UNKNOWN
    finally:
        db.rollback()
        db.delete(external)
        cleanup(db, program, uni)


def test_11_outdated_captured_evidence_cannot_support_a_current_assessment(db):
    uni = make_university(db, slug="c76-outdated-university", name="C76 Outdated University")
    program = make_program(db, uni, slug="c76-outdated-program", name="MSc Outdated")
    make_requirement(db, program, **CORE_REQUIREMENT)
    claim = DataVerification(entity_type="university", entity_id=uni.id,
                             field_name="bangladesh_eligibility",
                             field_value="VERIFIED_BANGLADESH_ELIGIBLE",
                             source_url="https://c76.example.edu/iba",
                             source_type="TIER_1_OFFICIAL_UNIVERSITY",
                             status="VERIFIED", verified_at=utc(-400), verified_by=REVIEWER,
                             review_due_at=utc(60))
    db.add(claim)
    db.commit()
    try:
        result = engine.assess(db, program, dict(APPLICANT_BANGLADESH))
        equivalency = next(d for d in result["dimensions"] if d["key"] == "academic_equivalency")
        assert equivalency["evidence_status"] == engine.EVIDENCE_OUTDATED
        assert result["verdict"] == engine.UNKNOWN
    finally:
        db.rollback()
        db.delete(claim)
        cleanup(db, program, uni)


def test_12_conflicting_official_sources_block_an_unqualified_answer(db):
    """The real conflict this campaign found: the university's own page says recruitment is paused
    for Bangladesh. A second, friendlier claim must not silently win."""
    uni = make_university(db, slug="c76-conflict-university", name="C76 Conflict University")
    program = make_program(db, uni, slug="c76-conflict-program", name="MSc Conflict")
    make_requirement(db, program, **CORE_REQUIREMENT)
    good = DataVerification(entity_type="university", entity_id=uni.id,
                            field_name="bangladesh_eligibility",
                            field_value="VERIFIED_BANGLADESH_ELIGIBLE",
                            source_url="https://c76.example.edu/iba",
                            source_type="TIER_1_OFFICIAL_UNIVERSITY",
                            status="VERIFIED", verified_at=utc(-1), verified_by=REVIEWER,
                            review_due_at=utc(60))
    disputed = DataVerification(entity_type="university", entity_id=uni.id,
                                field_name="bangladesh_eligibility",
                                field_value="BANGLADESH_QUALIFICATION_RESTRICTED",
                                source_url="https://c76.example.edu/bangladesh-paused",
                                source_type="TIER_1_OFFICIAL_UNIVERSITY",
                                status="CONFLICTING", retrieved_at=utc(-1),
                                conflict_with="the university's own page states recruitment is paused")
    db.add_all([good, disputed])
    db.commit()
    try:
        result = engine.assess(db, program, dict(APPLICANT_BANGLADESH))
        assert result["verdict"] == engine.CONFLICTING_EVIDENCE
    finally:
        db.rollback()
        db.delete(good)
        db.delete(disputed)
        cleanup(db, program, uni)
