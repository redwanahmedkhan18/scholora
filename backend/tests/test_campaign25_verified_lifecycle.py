"""Campaign 25 — the complete evidence lifecycle, proved on a non-Japanese institution.

What is *not* here: a claim that any real institution has been approved. The fixtures are obviously
synthetic (``Lifecycle Fixture University`` in Germany, reviewed by ``fixture-reviewer@example.test``)
and exist to prove that the machinery downstream of a legitimate review actually works, so that when
a real DATA_MANAGER does approve a real German, British or Hungarian claim, nothing further has to be
built.

Two things are under test:

1. **The register → entity → student chain.** Evidence registered as ``NEEDS_REVIEW`` is invisible;
   the same evidence, approved field by field through ``review.resolve_field`` by a named reviewer,
   makes the entity usable, puts it in the index, and makes Ask Scholara answer with a citation.
2. **Retirement versus withdrawal.** A research batch that writes "we found no Bangladesh statement"
   records an observation, not a claim. It can never be verified, and at ``NEEDS_REVIEW`` it blocks
   its institution for ever. ``retire_field`` removes it from the derivation while keeping it on
   record; ``withdraw_field`` keeps it withholding, because a retracted claim *is* a live doubt.

Reconstructed during Campaign 26 after the file was truncated by a faulty restore command; the test
names and assertions are the ones the campaigns shipped (recovered from the compiled bytecode),
re-verified against the current services.
"""
from __future__ import annotations

from datetime import datetime

import pytest
from app.core import verification_policy as policy
from app.core.database import SessionLocal
from app.models.crm import AuditLog, DataVerification, KnowledgeChunk
from app.models.education import Country, University, UniversityAlias
from app.services import assistant_engine, retrieval, review

T = "TIER_1_OFFICIAL_UNIVERSITY"
REVIEWER = "fixture-reviewer@example.test"


@pytest.fixture()
def db():
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()


def _university(db, *, slug: str, name: str, country_iso: str = "DE", published: bool = True):
    country = db.query(Country).filter(Country.iso2 == country_iso).first()
    if country is None:
        pytest.skip(f"{country_iso} is not seeded in this database")
    row = University(
        country_id=country.id, name=name, slug=slug, city="Teststadt",
        campus="Teststadt campus", website=f"https://{slug}.example.edu",
        source_url=f"https://{slug}.example.edu", source_type=T, confidence="NEEDS_REVIEW",
        verified_at=None, verified_by="Sample dataset - replace with a verified source extract",
        review_due_at=datetime(2030, 1, 1), is_published=published, faqs=[],
        partner_status="PROSPECT", is_featured=False, priority=0, noindex=False,
        institution_type="PUBLIC", overview=f"{name} is a fixture used to prove the lifecycle.",
        international_website=f"https://{slug}.example.edu/international")
    db.add(row)
    db.flush()
    return row


def _claim(db, uni, field, value, url=None, status="NEEDS_REVIEW"):
    row = DataVerification(entity_type="university", entity_id=uni.id, field_name=field,
                           field_value=value, source_url=url or f"https://{uni.slug}.example.edu/{field}",
                           source_type=T, retrieved_at=datetime(2026, 12, 1), status=status)
    db.add(row)
    db.flush()
    return row


def _approve(db, claim, note=None):
    return review.resolve_field(db, claim, status="VERIFIED", actor_email=REVIEWER, note=note)


def _cleanup(db, *unis):
    for uni in unis:
        db.query(KnowledgeChunk).filter(KnowledgeChunk.entity_id == uni.id,
                                        KnowledgeChunk.entity_type == "university").delete()
        db.query(DataVerification).filter(DataVerification.entity_id == uni.id).delete()
        # An alias left behind would keep resolving a name to a deleted institution and change
        # destination resolution for later tests in the same session.
        db.query(UniversityAlias).filter(UniversityAlias.university_id == uni.id).delete()
        db.delete(uni)
    db.commit()


# ------------------------------------------------------------------ the lifecycle itself
def test_pending_evidence_is_invisible_and_approved_evidence_answers(db):
    """Register → review → derive → index → retrieve → cite, on a non-Japanese institution."""
    uni = _university(db, slug="lifecycle-fixture-university", name="Lifecycle Fixture University")
    pending = [
        _claim(db, uni, "official_name", "Lifecycle Fixture University"),
        _claim(db, uni, "website", "https://lifecycle-fixture-university.example.edu"),
        _claim(db, uni, "admissions_page", "https://lifecycle-fixture-university.example.edu/apply"),
    ]
    db.commit()
    try:
        # 1. nothing approved yet: the policy withholds the record and the assistant cannot answer
        assert policy.evaluate_record(db, uni).usable is False
        before = assistant_engine.ask(db, "Where is Lifecycle Fixture University located?")
        assert before["grounded"] is False
        assert before["sources"] == []

        # 2. a named reviewer approves each field through the real service
        for claim in pending:
            _approve(db, claim)
        db.commit()
        db.refresh(uni)

        # 3. the entity's state is *derived* from the register, not asserted by the last decision
        assert review.recompute_entity_confidence(db, "university", uni.id) == "VERIFIED"
        assert uni.confidence == "VERIFIED"
        assert uni.verified_by == REVIEWER
        decision = policy.evaluate_record(db, uni)
        assert decision.usable is True, decision.reason

        # 4. indexing carries the record, and retrieval finds it
        retrieval.rebuild_index(db, embed=False)
        assert db.query(KnowledgeChunk).filter(
            KnowledgeChunk.entity_type == "university",
            KnowledgeChunk.entity_id == uni.id).count() >= 1
        hits = retrieval.search(db, "Lifecycle Fixture University admissions", limit=5)
        assert any(h.get("entity_id") == uni.id or h.get("slug") == uni.slug for h in hits), \
            [h.get("title") or h.get("slug") for h in hits]

        # 5. the student-facing answer cites the approved page
        after = assistant_engine.ask(db, "Where is Lifecycle Fixture University located?")
        assert after["grounded"] is True
        assert "Lifecycle Fixture University" in after["answer"]
        urls = {s.get("url") for s in after["sources"]}
        assert "https://lifecycle-fixture-university.example.edu/apply" in urls or \
               "https://lifecycle-fixture-university.example.edu" in urls
    finally:
        _cleanup(db, uni)


def test_one_unapproved_field_withholds_the_whole_institution(db):
    """Fail closed: a partially approved register is not a verified institution."""
    uni = _university(db, slug="partial-fixture-university", name="Partial Fixture University")
    good = _claim(db, uni, "official_name", "Partial Fixture University")
    _claim(db, uni, "admissions_page", "https://partial-fixture-university.example.edu/apply")
    db.commit()
    try:
        _approve(db, good)
        db.commit()
        db.refresh(uni)
        assert review.recompute_entity_confidence(db, "university", uni.id) == "NEEDS_REVIEW"
        assert uni.confidence == "NEEDS_REVIEW"
        assert policy.evaluate_record(db, uni).usable is False
        derivation = review.explain_entity_state(db, "university", uni.id)
        assert derivation["reason"] == "fields_not_verified"
        assert "admissions_page" in derivation["fields"]
    finally:
        _cleanup(db, uni)


def test_an_alias_finds_the_verified_institution(db):
    from app.services import institutions

    uni = _university(db, slug="alias-lifecycle-university", name="Alias Lifecycle University")
    claim = _claim(db, uni, "official_name", "Alias Lifecycle University")
    db.commit()
    try:
        _approve(db, claim)
        institutions.add_alias(db, university_id=uni.id, name="Alias Lifecycle Polytechnic",
                               kind="FORMER_NAME", source_url=uni.source_url)
        db.commit()
        retrieval.rebuild_index(db, embed=False)
        answer = assistant_engine.ask(db, "Where is Alias Lifecycle Polytechnic located?")
        assert "Alias Lifecycle University" in answer["answer"]
        assert answer["grounded"] is True
    finally:
        _cleanup(db, uni)


def test_an_unverified_institution_is_never_answered_with_another_one(db):
    """Institution isolation: a Glasgow question must never be answered from Tokyo.

    The candidate generator ends with generic fragments ("University of"), which match many
    institutions; the answer must nevertheless be about the institution the student named, and when
    that record is not presentable the honest response names the gap instead of exhibiting a
    different university.
    """
    verified = _university(db, slug="isolation-verified-university",
                           name="Isolation Verified University")
    unverified = _university(db, slug="isolation-unverified-university",
                             name="Isolation Unverified University")
    claim = _claim(db, verified, "official_name", "Isolation Verified University")
    _claim(db, unverified, "official_name", "Isolation Unverified University")
    db.commit()
    try:
        _approve(db, claim)
        db.commit()
        retrieval.rebuild_index(db, embed=False)

        answer = assistant_engine.ask(db, "Is Isolation Unverified University accepting students?")
        assert answer["grounded"] is False
        assert answer["sources"] == []
        assert "Isolation Unverified University" in answer["answer"]
        assert "Isolation Verified University" not in answer["answer"]

        good = assistant_engine.ask(db, "Where is Isolation Verified University located?")
        assert good["grounded"] is True
        assert "Isolation Verified University" in good["answer"]
    finally:
        _cleanup(db, verified, unverified)


def test_a_partial_word_does_not_name_an_institution():
    """Measured defect: "South Korea" matched "**South**ern Illinois University Carbondale"."""
    from app.services import assistant

    assert assistant._plausibly_names("Southern", "Southern Illinois University Carbondale")
    assert assistant._plausibly_names("University of Glasgow", "University of Glasgow")
    assert not assistant._plausibly_names("South Korea", "Southern Illinois University Carbondale")
    assert not assistant._plausibly_names("universities in South Korea", "Hanyang University")
    assert not assistant._plausibly_names("University of", "University of Glasgow")


def test_a_question_that_names_an_institution_needs_no_routing_word(db):
    """Measured defect: "Is Tokyo Institute of Technology accepting students?" ran no tool at all."""
    uni = _university(db, slug="routing-fixture-university", name="Routing Fixture University")
    claim = _claim(db, uni, "official_name", "Routing Fixture University")
    db.commit()
    try:
        _approve(db, claim)
        db.commit()
        retrieval.rebuild_index(db, embed=False)
        answer = assistant_engine.ask(
            db, "Is Routing Fixture University accepting international students?")
        assert answer["intent"] == "find_university"
        assert answer["grounded"] is True
        assert "Routing Fixture University" in answer["answer"]
    finally:
        _cleanup(db, uni)


# ------------------------------------------------------------------ retirement vs withdrawal
def test_a_retired_observation_does_not_block_the_institution(db):
    """The Campaign 24 defect: a recorded *absence* kept a perfectly good record withheld.

    Campaign 27 moved the second half of this rule into the derivation itself: a cohort condition is
    derived on its own axis (`supplementary`), so it no longer withholds identity or admissions at
    all - retiring it is housekeeping, not an unblocking step. Both halves are asserted here, because
    the thing that must not change is that an undecided *eligibility* row never certifies anybody.
    """
    uni = _university(db, slug="retire-fixture-university", name="Retire Fixture University")
    name_claim = _claim(db, uni, "official_name", "Retire Fixture University")
    site_claim = _claim(db, uni, "website", "https://retire-fixture-university.example.edu")
    absence = _claim(db, uni, "bangladesh_eligibility",
                     "INTERNATIONAL_ADMISSIONS_OPEN_BANGLADESH_UNCONFIRMED")
    db.commit()
    try:
        _approve(db, name_claim)
        _approve(db, site_claim)
        db.commit()
        # The institution is describable from its core fields, and the undecided cohort row is
        # reported beside that state rather than withholding it.
        derivation = review.explain_entity_state(db, "university", uni.id)
        assert derivation["state"] == "VERIFIED", derivation
        assert derivation["supplementary"] == {"bangladesh_eligibility": "NEEDS_REVIEW"}
        # ... and the eligibility itself is still *not* asserted, which is the promise that matters.
        assert uni.id not in policy.verified_field_values(db, "bangladesh_eligibility")

        result = review.retire_field(db, absence, actor_email=REVIEWER,
                                     note="records an absence observed by a research batch, not a "
                                          "claim about the institution")
        db.commit()
        assert result["field_status"] == "RETIRED"
        assert result["previous_field_status"] == "NEEDS_REVIEW"
        # Retirement changes nothing about the institution's state, so nothing was promoted by it.
        assert result["entity_status"] == "VERIFIED"
        assert result["promoted_by_absence"] is False
        assert review.recompute_entity_confidence(db, "university", uni.id) == "VERIFIED"

        db.refresh(absence)
        assert absence.status == "RETIRED"
        assert absence.field_value == "INTERNATIONAL_ADMISSIONS_OPEN_BANGLADESH_UNCONFIRMED"
        assert absence.source_url
        assert uni.id not in policy.verified_field_values(db, "bangladesh_eligibility")
    finally:
        _cleanup(db, uni)


def test_retirement_never_promotes_an_institution(db):
    """Removing a row must not read as approval ("a missing row is not an approval").

    The row here is a *core* one - an admissions page nobody could approve - because that is the
    case the guard exists for. Dropping it would leave the register reading VERIFIED, so the guard
    withholds the promotion and says so.
    """
    uni = _university(db, slug="no-promote-fixture-university", name="No Promote Fixture University")
    name_claim = _claim(db, uni, "official_name", "No Promote Fixture University")
    site_claim = _claim(db, uni, "website", "https://no-promote-fixture-university.example.edu")
    unapprovable = _claim(db, uni, "admissions_page",
                          "https://no-promote-fixture-university.example.edu/apply")
    db.commit()
    try:
        _approve(db, name_claim)
        _approve(db, site_claim)
        db.commit()
        assert review.explain_entity_state(db, "university", uni.id)["state"] == "NEEDS_REVIEW"

        result = review.retire_field(db, unapprovable, actor_email=REVIEWER,
                                     note="this row never described an admissions page")
        db.commit()
        db.refresh(uni)
        assert result["promoted_by_absence"] is True
        assert result["entity_status"] == "NEEDS_REVIEW"
        assert uni.confidence == "NEEDS_REVIEW", (
            "dropping a row must not verify an institution nobody approved")
    finally:
        _cleanup(db, uni)


def test_a_withdrawn_claim_keeps_withholding_the_institution(db):
    """Withdrawal is not retirement: retracted evidence is a live doubt, and doubt withholds."""
    uni = _university(db, slug="withdraw-fixture-university", name="Withdraw Fixture University")
    name_claim = _claim(db, uni, "official_name", "Withdraw Fixture University")
    site_claim = _claim(db, uni, "website", "https://withdraw-fixture-university.example.edu")
    doubtful = _claim(db, uni, "ielts_overall", "6.5")
    db.commit()
    try:
        _approve(db, name_claim)
        _approve(db, site_claim)
        review.withdraw_field(db, doubtful, actor_email=REVIEWER,
                              note="the page no longer states this figure")
        db.commit()
        assert review.recompute_entity_confidence(db, "university", uni.id) == "NEEDS_REVIEW"
        assert review.explain_entity_state(db, "university", uni.id)["state"] == "NEEDS_REVIEW"
    finally:
        _cleanup(db, uni)


def test_retirement_needs_a_reason_and_cannot_erase_an_approval(db):
    uni = _university(db, slug="retire-guard-university", name="Retire Guard University")
    absence = _claim(db, uni, "bangladesh_eligibility", "BANGLADESH_ELIGIBILITY_NOT_VERIFIED")
    approved = _claim(db, uni, "official_name", "Retire Guard University")
    db.commit()
    try:
        with pytest.raises(review.ReviewError):
            review.retire_field(db, absence, actor_email=REVIEWER, note="   ")
        _approve(db, approved)
        db.commit()
        with pytest.raises(review.ReviewError):
            review.retire_field(db, approved, actor_email=REVIEWER, note="housekeeping")
        review.retire_field(db, absence, actor_email=REVIEWER, note="observation, not a claim")
        db.commit()
        with pytest.raises(review.ReviewError):
            review.retire_field(db, absence, actor_email=REVIEWER, note="again")
    finally:
        _cleanup(db, uni)


def test_retirement_is_audited_and_requires_a_staff_role(client, api, reviewer_auth, db):
    """The route is staff-gated, and the decision it records is attributable."""
    uni = _university(db, slug="retire-api-university", name="Retire API University")
    absence = _claim(db, uni, "bangladesh_eligibility", "BANGLADESH_ELIGIBILITY_NOT_VERIFIED")
    db.commit()
    try:
        # no staff token: the route must refuse
        res = client.post(f"{api}/admin/verification/{absence.id}/retire",
                          json={"reason": "observation, not a claim"})
        assert res.status_code in (401, 403), res.text
        db.refresh(absence)
        assert absence.status == "NEEDS_REVIEW", "an unauthorized call must change nothing"

        res = client.post(f"{api}/admin/verification/{absence.id}/retire",
                          json={"reason": "observation, not a claim"}, headers=reviewer_auth)
        assert res.status_code == 200, res.text
        assert res.json()["field_status"] == "RETIRED"
        # The service writes the entry itself, so it survives a caller that is not the HTTP route.
        audits = [row for row in db.query(AuditLog)
                  .filter(AuditLog.action == "RETIRE_VERIFICATION",
                          AuditLog.entity_type == "university",
                          AuditLog.entity_id == uni.id).all()]
        assert audits, "the decision must be attributable to this record"
        assert "observation" in str(audits[-1].detail)
        assert audits[-1].actor_email
    finally:
        _cleanup(db, uni)
