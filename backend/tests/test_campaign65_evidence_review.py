"""Campaign 65 — the review queue must be fillable, and only a human may fill it in.

**Finding.** The review workflow itself was already complete: an MFA-bound ``DATA_MANAGER`` role, a
queue, per-field decisions, withdrawal, retirement, audit and a read-time policy. What it lacked was
*evidence*. Production carried three rows in ``data_verifications`` for 23 institutions, 55
programmes, 55 requirement sets and 15 scholarships, and zero source snapshots — while every
catalogue row already stored a ``source_url`` that had never been fetched. There was nothing to
review because nothing ever turned a catalogue row into a claim with a source.

Two distinct faults were behind that:

1. **No preparation step.** Nothing walked from an institution's official site to the pages a human
   would actually open, so no claim ever acquired provenance.
2. **Constructed URLs.** The stored ``source_url`` values are assembled in the seed
   (``f"{website}/courses"``, ``f"{website}/entry-requirements"``), not discovered on the site. Some
   resolve by luck; some do not. A path built from a domain plus a guess is a citation that looks
   authoritative and may point at nothing.

The tests below pin the invariants that keep this honest:

    machine-proposed claims are always NEEDS_REVIEW - never VERIFIED
    a claim cites the page that was actually fetched, with a fingerprint of that page
    a page we could not read yields no claim
    Bangladesh eligibility is never proposed by a machine
    a claim keeps its own scope (programme stays programme)
    preparing is idempotent, and the default mode writes nothing at all
"""
from __future__ import annotations

import contextlib

import pytest
from app.models.crm import DataVerification, SourceCheck
from app.models.cycle import SourceSnapshot
from app.models.education import Program, ProgramRequirement, University
from app.services import evidence_review as er
from app.services.extraction import Page


# --------------------------------------------------------------------------- helpers
def _page(url: str, text: str = "Tuition for international students is 20,000 USD per year.",
          title: str = "Fees", status: str = "OK") -> Page:
    return Page(url=url, status=status, title=title, text=text,
                html=f"<html><head><title>{title}</title></head><body><p>{text}</p></body></html>")


def _university(db) -> University:
    """A seeded institution that actually has programmes and requirement rows."""
    return (db.query(University)
            .join(Program, Program.university_id == University.id)
            .filter(University.is_published.is_(True))
            .order_by(University.id).first())


def _requirements(db, university) -> list[ProgramRequirement]:
    return (db.query(ProgramRequirement)
            .join(Program, ProgramRequirement.program_id == Program.id)
            .filter(Program.university_id == university.id).all())


def _max_claim_id(db) -> int:
    """The seed ships demonstration claims (one is already ``OUTDATED``), so a test must look only
    at the rows its own run created."""
    from sqlalchemy import func
    return db.query(func.max(DataVerification.id)).scalar() or 0


def _claims_since(db, after_id: int, **filters) -> list[DataVerification]:
    query = db.query(DataVerification).filter(DataVerification.id > after_id)
    for key, value in filters.items():
        query = query.filter(getattr(DataVerification, key) == value)
    return query.all()


# ------------------------------------------------------------------------ addressing
def test_official_start_uses_the_catalogue_site_and_never_builds_a_path():
    university = University(name="Example", slug="example", website="https://www.example.edu/admissions")
    assert er.official_start(university) == "https://www.example.edu"

    # No scheme, or a host that is not a real domain: refuse rather than guess.
    assert er.official_start(University(name="X", slug="x", website="example.edu")) is None
    assert er.official_start(University(name="X", slug="x", website="")) is None


def test_classify_recognises_the_pages_a_reviewer_opens():
    assert er.classify("https://x.edu/entry-requirements") == "entry_requirements"
    assert er.classify("https://x.edu/tuition-and-fees") == "tuition"
    assert er.classify("https://x.edu/scholarships") == "scholarships"
    assert er.classify("https://x.edu/admissions/deadlines") == "deadlines"
    assert er.classify("https://x.edu/courses") == "programmes"
    assert er.classify("https://x.edu/about/our-history") is None
    # A plain admissions page is where requirements live (measured: asu.edu/admission was dropped).
    assert er.classify("https://www.asu.edu/admission") == "entry_requirements"


def test_a_generic_word_never_drags_a_page_out_of_its_real_category():
    """Specific markers outrank container words: a fee page under /apply is still a fee page."""
    assert er.classify("https://x.edu/admissions/apply/fee-waivers") == "tuition"
    assert er.classify("https://x.edu/study/tuition-fees") == "tuition"
    assert er.classify("https://x.edu/how-to-apply") == "entry_requirements"


def test_non_english_sites_are_recognised_too():
    """17 destination scopes: a monolingual matcher finds nothing on a Hungarian or German site."""
    assert er.classify("https://unideb.hu/kepzesi-program") == "programmes"
    assert er.classify("https://uni.de/studium/zulassung") == "entry_requirements"
    assert er.classify("https://uni.es/admision/requisitos") == "entry_requirements"
    assert er.classify("https://uni.es/becas") == "scholarships"
    assert er.classify("https://uni.kr/iphak/") == "entry_requirements"


# --------------------------------------------------------------------------- dry run
def test_dry_run_writes_absolutely_nothing(db):
    """The audit mode must be safe to run against production data."""
    university = _university(db)
    before = (db.query(DataVerification).count(),
              db.query(SourceCheck).count(),
              db.query(SourceSnapshot).count())

    result = er.prepare(db, university, persist=False,
                        discover_fn=lambda start, intents, max_pages: [
                            _page(f"{start}/tuition", title="Tuition and fees")])

    after = (db.query(DataVerification).count(),
             db.query(SourceCheck).count(),
             db.query(SourceSnapshot).count())
    assert before == after, "a dry run must not write evidence or claims"
    assert result["persisted"] is False
    assert result["pages"] and result["claims"] > 0


# ------------------------------------------------------------------- candidate claims
def test_every_proposed_claim_awaits_a_human_and_cites_the_page_it_came_from(db):
    university = _university(db)
    start = er.official_start(university)
    url = f"{start}/tuition"
    baseline = _max_claim_id(db)

    er.prepare(db, university, persist=True,
               discover_fn=lambda s, intents, max_pages: [_page(url, title="Tuition and fees")])
    db.commit()

    claims = _claims_since(db, baseline, source_url=url)
    assert claims, "a fetched tuition page must yield candidate claims"

    for claim in claims:
        assert claim.status == "NEEDS_REVIEW"
        assert claim.status != "VERIFIED"
        assert claim.source_url == url
        assert claim.source_type == "TIER_1_OFFICIAL_UNIVERSITY"
        assert claim.retrieved_at is not None
        assert claim.verified_at is None, "nothing a machine writes is verified"

    snapshot = db.query(SourceSnapshot).filter(SourceSnapshot.source_url == url).one()
    assert snapshot.entity_type == "university"
    assert snapshot.entity_id == university.id
    assert snapshot.content_hash and snapshot.text_hash
    assert snapshot.byte_size and snapshot.byte_size > 0
    assert snapshot.fetched_at is not None

    check = db.query(SourceCheck).filter(SourceCheck.url == url).one()
    assert check.state == "OK"
    assert check.http_status == 200


def test_a_page_we_could_not_read_yields_no_claim_but_still_records_the_failure(db):
    university = _university(db)
    start = er.official_start(university)
    url = f"{start}/entry-requirements"
    baseline = _max_claim_id(db)

    result = er.prepare(db, university, persist=True,
                        discover_fn=lambda s, intents, max_pages: [
                            _page(url, title="Entry requirements", status="HTTP_403")])
    db.commit()

    assert result["claims"] == 0
    assert _claims_since(db, baseline, source_url=url) == []

    check = db.query(SourceCheck).filter(SourceCheck.url == url).one()
    assert check.state == "BLOCKED"
    assert check.http_status == 403

    snapshot = db.query(SourceSnapshot).filter(SourceSnapshot.source_url == url).one()
    assert snapshot.content_hash is None, "an unreadable page has no content fingerprint"


def test_robots_refusal_is_our_decision_not_the_networks_failure(db):
    university = _university(db)
    url = f"{er.official_start(university)}/courses"
    result = er.prepare(db, university, persist=True,
                        discover_fn=lambda s, intents, max_pages: [
                            _page(url, title="Courses", status="BLOCKED_BY_ROBOTS")])
    db.commit()

    assert result["claims"] == 0
    check = db.query(SourceCheck).filter(SourceCheck.url == url).one()
    # A reviewer must not read this as "the site is down".
    assert check.state == "BLOCKED"
    assert "POLICY_BLOCKED" in check.note


def test_bangladesh_eligibility_is_never_proposed_by_a_machine(db):
    """A general international page is not an institutional statement about Bangladeshi applicants."""
    university = _university(db)
    url = f"{er.official_start(university)}/entry-requirements"
    text = ("International students from Bangladesh must hold a Bachelor degree with a minimum "
            "CGPA of 2.5 and IELTS 6.0.")
    baseline = _max_claim_id(db)

    er.prepare(db, university, persist=True,
               discover_fn=lambda s, intents, max_pages: [
                   _page(url, text=text, title="Entry requirements")])
    db.commit()

    proposed = _claims_since(db, baseline)
    assert proposed, "the run should have proposed requirement claims to inspect"
    for claim in proposed:
        assert "bangladesh" not in claim.field_name.lower()
        assert "bangladesh" not in (claim.field_value or "").lower()
    assert "bangladesh_eligibility" in er.NEVER_AUTO
    assert er.claims_for(db, university, "bangladesh_eligibility") == []


def test_a_claim_keeps_its_own_scope_and_programme(db):
    university = _university(db)
    own = {r.id for r in _requirements(db, university)}
    assert own, "seed should give this institution requirement rows"
    other = (db.query(ProgramRequirement)
             .filter(ProgramRequirement.id.notin_(own)).first())
    url = f"{er.official_start(university)}/entry-requirements"

    er.prepare(db, university, persist=True,
               discover_fn=lambda s, intents, max_pages: [
                   _page(url, title="Entry requirements")])
    db.commit()

    # Claims are idempotent, so an earlier test may already have created these rows; the scope
    # invariant is what is under test, not who created them.
    claims = _claims_since(db, 0, source_url=url)
    assert claims
    for claim in claims:
        assert claim.entity_type == "program_requirement"
        assert int(claim.entity_id) in own, "a university page may not certify another institution"
        if other:
            assert int(claim.entity_id) != other.id


def test_preparing_twice_does_not_duplicate_claims(db):
    university = _university(db)
    url = f"{er.official_start(university)}/tuition"
    fake = lambda s, intents, max_pages: [_page(url, title="Tuition and fees")]  # noqa: E731

    er.prepare(db, university, persist=True, discover_fn=fake)
    db.commit()
    first = len(_claims_since(db, 0, source_url=url))

    er.prepare(db, university, persist=True, discover_fn=fake)
    db.commit()
    second = len(_claims_since(db, 0, source_url=url))
    assert first == second > 0


def test_an_institution_without_a_website_is_reported_not_guessed(db):
    university = _university(db)
    original = university.website
    university.website = ""
    try:
        result = er.prepare(db, university, persist=False,
                            discover_fn=lambda s, intents, max_pages: pytest.fail("must not fetch"))
        assert result["outcome"] == "NO_OFFICIAL_START"
        assert result["pages"] == []
    finally:
        # The session is shared across this module; leaving it blank would silently disable every
        # test that runs after this one.
        university.website = original
        db.rollback()


# ------------------------------------------------------------------------ the plan
def test_plan_reports_missing_evidence_instead_of_leaving_a_reviewer_to_guess(db):
    plan = er.plan(db)
    assert plan["count"] == db.query(University).filter(
        University.is_published.is_(True)).count()
    row = plan["universities"][0]
    for key in ("university_id", "university", "official_start", "captured_sources",
                "categories_with_evidence", "missing_categories", "claims_pending",
                "claims_verified", "bangladesh_eligibility"):
        assert key in row
    assert set(row["missing_categories"]) <= set(er.PAGE_CATEGORIES)
    # Unknown is reported as unknown; it is never defaulted to a value.
    assert row["bangladesh_eligibility"].startswith("UNKNOWN")


# ------------------------------------------------------------------ authorization
def test_only_a_reviewer_may_read_the_plan_or_prepare_evidence(client, auth, reviewer_auth,
                                                               student_token):
    assert client.get("/api/v1/admin/verification/prepare/plan").status_code in (401, 403)
    assert client.get("/api/v1/admin/verification/prepare/plan",
                      headers={"Authorization": f"Bearer {student_token}"}).status_code in (401, 403)

    university_id = 1
    assert client.post(f"/api/v1/admin/verification/prepare/{university_id}",
                       json={"persist": False}).status_code in (401, 403)


def test_a_reviewer_dry_run_returns_provenance_and_writes_nothing(client, reviewer_auth, db):
    university = _university(db)
    before = db.query(DataVerification).count()

    response = client.post(f"/api/v1/admin/verification/prepare/{university.id}",
                           json={"persist": False, "max_pages": 1},
                           headers=reviewer_auth)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["persisted"] is False
    assert db.query(DataVerification).count() == before

    plan = client.get("/api/v1/admin/verification/prepare/plan", headers=reviewer_auth)
    assert plan.status_code == 200
    assert plan.json()["count"] >= 1


# ------------------------------------------------------- spending the crawl budget
def test_a_targeted_pass_finds_the_page_the_first_crawl_missed(db):
    """Measured on the live sites: one two-level crawl reaches courses and fees but no requirement
    page, so the crawl must be able to ask for that page specifically."""
    university = _university(db)
    start = er.official_start(university)
    calls = []

    def discover(url, intents, max_pages):
        calls.append(tuple(intents))
        if intents == ("entry_requirements",):
            return [_page(f"{start}/admissions/entry-requirements", "IELTS 6.0 overall",
                          title="Entry requirements")]
        return [_page(f"{start}/courses", title="Courses")]

    result = er.prepare(db, university, persist=False, discover_fn=discover)

    categories = {p["category"] for p in result["pages"]}
    assert "programmes" in categories
    assert "entry_requirements" in categories, "the focused pass must supply the missing category"
    assert ("entry_requirements",) in calls
    # Readable, so the requirements values became candidate claims.
    assert any(p["category"] == "entry_requirements" and p["claims"] > 0 for p in result["pages"])


def test_no_targeted_pass_is_spent_on_a_category_already_found(db):
    university = _university(db)
    start = er.official_start(university)
    calls = []

    def discover(url, intents, max_pages):
        calls.append(tuple(intents))
        return [_page(f"{start}/{intents[0].replace('_', '-')}", title=intents[0])]

    er.prepare(db, university, persist=False, discover_fn=discover, focused=True)
    assert len(calls) > 1, "missing categories should still be searched for"
    # Each focused category is asked for at most once.
    assert len(calls) == len(set(calls))


# ------------------------------------------------- plan: claims belong to their own institution
def test_a_programme_claim_is_attributed_to_the_institution_that_owns_it(db):
    """Found against the prepared queue: 123 claims appeared spread over 23 institutions (three of
    which did not exist) because the plan matched ``entity_id`` to ``university.id`` without
    looking at ``entity_type``. A reviewer opening 'Glasgow: 3 pending' found nothing there.

    The test builds the collision on purpose: a programme whose own id is also some institution's id,
    so attributing by bare ``entity_id`` sends the claim to the wrong institution.
    """
    program = (db.query(Program)
               .filter(Program.id != Program.university_id).first())
    assert program is not None, "fixture needs a programme whose id differs from its university id"
    owner = program.university_id
    collision = program.id            # this id is also a university id, in the seeded catalogue

    def pending() -> dict:
        return {row["university_id"]: row["claims_pending"] for row in er.plan(db)["universities"]}

    before = pending()
    inserted = DataVerification(
        entity_type="program", entity_id=program.id, field_name="tuition_annual",
        field_value="12345", source_url=f"{er.official_start(db.get(University, owner))}/plan-test",
        source_type="TIER_1_OFFICIAL_UNIVERSITY", retrieved_at=_utcnow(), status="NEEDS_REVIEW")
    db.add(inserted)
    db.commit()
    try:
        after = pending()
        assert after[owner] == before.get(owner, 0) + 1, \
            "the claim must be counted for the institution that owns the programme"
        if collision != owner:
            assert after.get(collision, 0) == before.get(collision, 0), \
                "no institution may be credited with a claim that is not its own"
    finally:
        db.delete(inserted)
        db.commit()

    body = er.plan(db)
    pending_total = sum(r["claims_pending"] for r in body["universities"])
    pending_truth = sum(1 for c in db.query(DataVerification).all()
                        if (c.status or "").upper() != "VERIFIED")
    assert pending_total + body["claims_unattributed"] == pending_truth, \
        "every pending claim must be either attributed or explicitly counted as unattributed"


def _utcnow():
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).replace(tzinfo=None)


# ------------------------------------------------------------------ attribution: id collisions


@contextlib.contextmanager
def _temporary_claim(db, *, entity_type: str, entity_id: int, field_name: str = "ielts_overall",
                     value: str = "6.0", source_suffix: str = "plan-attribution",
                     status: str = "NEEDS_REVIEW"):
    """Insert one claim for the duration of a block, then remove it.

    The session is shared across this module, so a test that leaves a row behind silently changes
    what the next test sees.
    """
    row = DataVerification(
        entity_type=entity_type, entity_id=entity_id, field_name=field_name, field_value=value,
        source_url=f"https://evidence.example.edu/{source_suffix}", source_type="TIER_1_OFFICIAL_UNIVERSITY",
        retrieved_at=_utcnow(), status=status)
    db.add(row)
    db.commit()
    try:
        yield row
    finally:
        db.delete(row)
        db.commit()


def _per_university(db, limit: int = 200) -> dict:
    body = er.plan(db, limit=limit)
    return {row["university_id"]: row for row in body["universities"]}


def _owner_of(db, entity_type: str, entity_id: int) -> int:
    """Resolved independently of the implementation, straight from the relationships."""
    if entity_type == "university":
        return entity_id
    if entity_type == "program":
        return db.get(Program, entity_id).university_id
    if entity_type == "program_requirement":
        requirement = db.get(ProgramRequirement, entity_id)
        return db.get(Program, requirement.program_id).university_id
    raise AssertionError(f"no owner for {entity_type}")


def test_glasgow_gets_no_phantom_claim_from_a_colliding_programme_id(db):
    """The seeded catalogue has Glasgow at id 5 and a programme at id 5 owned by another
    institution. Attributing by bare ``entity_id`` invented three Glasgow claims."""
    glasgow = db.query(University).filter(University.name == "University of Glasgow").one()
    colliding = db.get(Program, glasgow.id)
    assert colliding is not None, "fixture: a programme whose id equals Glasgow's institution id"
    owner = colliding.university_id
    assert owner != glasgow.id, "fixture: the programme must not belong to Glasgow"

    before = _per_university(db)
    with _temporary_claim(db, entity_type="program", entity_id=glasgow.id):
        after = _per_university(db)

    assert after[owner]["claims_pending"] == before[owner]["claims_pending"] + 1
    assert after[glasgow.id]["claims_pending"] == before[glasgow.id]["claims_pending"], \
        "Glasgow must not be credited with a claim about another institution's programme"


def test_two_entity_types_sharing_one_numeric_id_are_separated(db):
    """``program`` and ``program_requirement`` can hold the same number; the type decides the owner."""
    university = db.query(University).order_by(University.id).first()
    program = (db.query(Program).filter(Program.university_id == university.id)
               .order_by(Program.id).first())
    requirement = (db.query(ProgramRequirement).filter(ProgramRequirement.program_id == program.id)
                   .first())
    assert program and requirement

    owners = er._entity_owners(db)
    assert owners[("program", program.id)] == program.university_id
    assert owners[("program_requirement", requirement.id)] \
        == _owner_of(db, "program_requirement", requirement.id)

    before = _per_university(db)
    with _temporary_claim(db, entity_type="program", entity_id=program.id,
                          source_suffix="collision-program"):
        with _temporary_claim(db, entity_type="program_requirement", entity_id=requirement.id,
                              source_suffix="collision-requirement"):
            after = _per_university(db)

    gained = after[program.university_id]["claims_pending"] - \
        before[program.university_id]["claims_pending"]
    assert gained == 2, "both claims belong to this institution, under two different entity types"


def test_institution_level_and_programme_level_facts_are_kept_apart(db):
    glasgow = db.query(University).filter(University.name == "University of Glasgow").one()
    uta = db.query(University).filter(University.name == "University of Texas at Arlington").one()

    before = _per_university(db)
    with _temporary_claim(db, entity_type="university", entity_id=glasgow.id,
                          field_name="institution_type", value="PUBLIC"):
        after = _per_university(db)

    assert after[glasgow.id]["claims_pending"] == before[glasgow.id]["claims_pending"] + 1
    assert after[uta.id]["claims_pending"] == before[uta.id]["claims_pending"]


def test_uta_attribution_matches_exactly_the_facts_it_owns(db):
    uta = db.query(University).filter(University.name == "University of Texas at Arlington").one()
    row = _per_university(db)[uta.id]

    truth_pending = truth_verified = 0
    for claim in db.query(DataVerification).all():
        try:
            owner = _owner_of(db, claim.entity_type, claim.entity_id)
        except AssertionError:
            continue
        if owner != uta.id:
            continue
        if (claim.status or "").upper() == "VERIFIED":
            truth_verified += 1
        else:
            truth_pending += 1

    assert (row["claims_pending"], row["claims_verified"]) == (truth_pending, truth_verified)


def test_aggregate_totals_match_the_underlying_records(db):
    body = er.plan(db)
    rows = body["universities"]
    truth_pending = truth_verified = 0
    unattributed = 0
    for claim in db.query(DataVerification).all():
        try:
            _owner_of(db, claim.entity_type, claim.entity_id)
            owned = True
        except AssertionError:
            owned = False
        if not owned:
            unattributed += 1
        elif (claim.status or "").upper() == "VERIFIED":
            truth_verified += 1
        else:
            truth_pending += 1

    assert sum(r["claims_pending"] for r in rows) == truth_pending
    assert body["claims_verified_total"] == truth_verified
    assert body["claims_unattributed"] == unattributed


def test_two_rows_for_one_fact_from_different_sources_are_both_counted(db):
    """Two sources for one catalogue figure are two evidence rows for one fact. The plan counts
    both; collapsing them is a review-time decision, not something to do silently."""
    program = db.query(Program).order_by(Program.id).first()
    before = _per_university(db)[program.university_id]["claims_pending"]
    with _temporary_claim(db, entity_type="program", entity_id=program.id,
                          source_suffix="same-fact-a"):
        with _temporary_claim(db, entity_type="program", entity_id=program.id,
                              source_suffix="same-fact-b"):
            after = _per_university(db)[program.university_id]["claims_pending"]
    assert after == before + 2


def test_pagination_does_not_change_what_a_page_reports(db):
    """A caller that adds up the rows it received must get the total it was given."""
    full = er.plan(db)
    assert full["institutions_total"] == len(full["universities"])
    assert full["truncated"] is False

    page = er.plan(db, limit=1)
    assert page["count"] == 1
    assert page["truncated"] is True
    assert page["institutions_total"] == full["institutions_total"]
    assert page["claims_pending_total"] == page["universities"][0]["claims_pending"], \
        "the page total must describe the page, not the whole register"
    assert page["claims_unattributed"] == full["claims_unattributed"], \
        "unattributed claims belong to no institution and cannot be paged away"

    # Whatever page an institution appears on, its own counts must be identical: a paging bug
    # would show the same institution with different numbers depending on the window.
    full_by_id = {r["university_id"]: r for r in full["universities"]}
    order = [r["university_id"] for r in full["universities"]]
    for limit in (1, 2, 5, 10, full["institutions_total"]):
        body = er.plan(db, limit=limit)
        assert body["count"] == min(limit, body["institutions_total"])
        assert [r["university_id"] for r in body["universities"]] == order[:limit], \
            "paging must be stable and ordered"
        assert body["claims_pending_total"] == sum(r["claims_pending"] for r in body["universities"])
        assert body["claims_verified_total"] == sum(r["claims_verified"] for r in body["universities"])
        for row in body["universities"]:
            assert row == full_by_id[row["university_id"]], \
                "an institution's counts must not depend on the page it is shown on"


def test_an_institution_with_no_claims_reports_zero_and_every_gap(db):
    """An empty corner of the queue is reported as empty, not omitted."""
    body = er.plan(db)
    empty = [r for r in body["universities"]
             if r["claims_pending"] == 0 and r["claims_verified"] == 0]
    assert empty, "the fixture has institutions with no claims"
    row = empty[0]
    assert row["claims_pending"] == 0 and row["claims_verified"] == 0
    assert row["captured_sources"] == 0
    assert row["checks"] == {}
    assert row["missing_categories"] == list(er.PAGE_CATEGORIES)
    assert row["bangladesh_eligibility"].startswith("UNKNOWN")
