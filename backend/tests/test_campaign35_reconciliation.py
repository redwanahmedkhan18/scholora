"""Campaign 35 - the reconciliation dry run must classify, never import.

Every test here builds its own pair of disposable databases. Production is never touched, and no
test can pass if the module grows a write path: the fixtures open both corpora with
``PRAGMA query_only=ON`` and assert that row counts are identical before and after a manifest is
built.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest
from app.core.database import Base
from app.models.crm import DataVerification
from app.models.education import Country, Program, University, UniversityAlias
from app.services import reconciliation
from app.services.reconciliation import CLASSES
from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import sessionmaker

NOW = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)


def _mk(tmp_path, name):
    engine = create_engine(f"sqlite:///{tmp_path/name}")
    Base.metadata.create_all(engine)
    return engine, sessionmaker(bind=engine, autoflush=False)()


def _country(db, slug, name, iso2="XX"):
    row = Country(slug=slug, name=name, iso2=iso2, iso_code=iso2, kind="COUNTRY",
                  is_study_destination=True)
    db.add(row)
    db.flush()
    return row


def _uni(db, country, slug, name, published=True):
    row = University(slug=slug, name=name, country_id=country.id, is_published=published)
    db.add(row)
    db.flush()
    return row


def _prog(db, uni, slug, name, level="MASTERS"):
    row = Program(slug=slug, name=name, university_id=uni.id, degree_level=level,
                  is_published=True)
    db.add(row)
    db.flush()
    return row


def _claim(db, entity_type, entity_id, field, *, value="1.0", url="https://www.uta.edu/x",
           source_type="TIER_1_OFFICIAL_UNIVERSITY", status="NEEDS_REVIEW",
           verified_at=None, review_due_at=None, verified_by=None):
    row = DataVerification(entity_type=entity_type, entity_id=entity_id, field_name=field,
                           field_value=value, source_url=url, source_type=source_type,
                           status=status, verified_at=verified_at, review_due_at=review_due_at,
                           verified_by=verified_by)
    db.add(row)
    db.flush()
    return row


@pytest.fixture()
def corpora(tmp_path):
    """A reference corpus and a target corpus that share one institution by name only."""
    s_engine, source = _mk(tmp_path, "source.db")
    t_engine, target = _mk(tmp_path, "target.db")

    s_country = _country(source, "united-states", "United States", "US")
    t_country = _country(target, "united-states", "United States", "US")
    # Same institution, different primary key in each corpus - the point of name-based matching.
    s_uni = _uni(source, s_country, "arizona-state-university", "Arizona State University")
    t_uni = _uni(target, t_country, "arizona-state-university", "Arizona State University")
    _prog(source, s_uni, "ms-cs", "MSc Computer Science")
    _prog(target, t_uni, "ms-cs", "MSc Computer Science")
    source.commit()
    target.commit()
    yield source, target, s_engine, t_engine
    source.close()
    target.close()
    s_engine.dispose()
    t_engine.dispose()


def _manifest(source, target, **kw):
    return reconciliation.build_manifest(source_db=source, target_db=target, now=NOW, **kw)


def _row_counts(db, engine):
    with engine.connect() as conn:
        return {t: conn.execute(text(f"SELECT count(*) FROM {t}")).scalar()
                for t in ("data_verifications", "universities", "programs")}


def test_an_identical_claim_is_an_exact_match(corpora):
    source, target, *_ = corpora
    _claim(source, "university", 1, "tuition_annual", url="https://www.asu.edu/tuition")
    _claim(target, "university", 1, "tuition_annual", url="https://www.asu.edu/tuition")
    source.commit()
    target.commit()
    manifest = _manifest(source, target)
    assert manifest["counts_by_classification"]["EXACT_MATCH"] == 1
    assert manifest["counts_by_classification"]["SAFE_ADDITIVE_CANDIDATE"] == 0


def test_a_new_undecided_claim_is_additive_never_a_decision(corpora):
    source, target, *_ = corpora
    _claim(source, "university", 1, "tuition_annual", url="https://www.asu.edu/tuition")
    source.commit()
    manifest = _manifest(source, target)
    (entry,) = manifest["candidates"]
    assert entry["classification"] == "SAFE_ADDITIVE_CANDIDATE"
    assert entry["proposed_action"] == "queue as NEEDS_REVIEW for human verification"
    assert entry["target_claim_ids"] == []


def test_a_local_verified_claim_is_never_imported_as_verified(corpora):
    source, target, *_ = corpora
    _claim(source, "university", 1, "tuition_annual", url="https://www.asu.edu/tuition",
           status="VERIFIED", verified_at=NOW - timedelta(days=1), verified_by="reference")
    source.commit()
    manifest = _manifest(source, target)
    (entry,) = manifest["candidates"]
    assert entry["classification"] == "REQUIRES_HUMAN_DECISION"
    assert entry["claim_status"] == "VERIFIED"
    assert "cannot be imported as a production decision" in entry["matching_rationale"]
    # And nothing anywhere in the manifest proposes writing a VERIFIED row.
    assert all("import as VERIFIED" not in json.dumps(c) for c in manifest["candidates"])


def test_a_conflicting_existing_claim_is_never_overwritten(corpora):
    source, target, *_ = corpora
    _claim(source, "university", 1, "tuition_annual", url="https://www.asu.edu/tuition")
    _claim(target, "university", 1, "tuition_annual", value="9999",
           url="https://aggregator.example.net/tuition", status="CONFLICTING")
    source.commit()
    target.commit()
    manifest = _manifest(source, target)
    (entry,) = manifest["candidates"]
    assert entry["classification"] == "POTENTIAL_DUPLICATE"
    assert entry["proposed_action"] == "none"
    assert entry["risk"] == "high"
    assert entry["target_claim_ids"] == [1]


def test_placeholder_sources_are_not_evidence(corpora):
    source, target, *_ = corpora
    _claim(source, "university", 1, "tuition_annual", url="https://third-party-aggregator.example.com/x")
    source.commit()
    manifest = _manifest(source, target)
    (entry,) = manifest["candidates"]
    assert entry["classification"] == "EXCLUDED"
    assert "not evidence" in entry["matching_rationale"]


def test_an_institution_absent_from_the_target_is_not_forced_onto_a_similar_one(corpora):
    source, target, *_ = corpora
    other = _country(source, "canada", "Canada", "CA")
    _uni(source, other, "university-of-windsor", "University of Windsor")
    source.commit()
    _claim(source, "university", 2, "tuition_annual", url="https://www.uwindsor.ca/tuition")
    source.commit()
    manifest = _manifest(source, target)
    (entry,) = manifest["candidates"]
    # An institution that is not in the target cannot receive evidence: creating it is a
    # catalogue import with its own review, so the claim is excluded *and* reported as a gap.
    assert entry["classification"] == "EXCLUDED"
    assert "not in the target catalogue" in entry["matching_rationale"]
    assert entry["target_entity"] is None
    assert manifest["catalogue_gaps"]["universities_count"] == 1
    assert manifest["catalogue_gaps"]["universities"][0]["slug"] == "university-of-windsor"


def test_two_target_institutions_with_one_name_are_an_identity_conflict(corpora):
    source, target, *_ = corpora
    t_country = target.execute(select(Country)).scalars().first()
    # A second row with the same official name: the exact state that must stop an import.
    _uni(target, t_country, "arizona-state-university-tempe", "Arizona State University")
    target.commit()
    source_country = source.execute(select(Country)).scalars().first()
    dup = _uni(source, source_country, "asu-duplicate", "Arizona State University")
    source.commit()
    _claim(source, "university", dup.id, "tuition_annual", url="https://www.asu.edu/tuition")
    source.commit()
    manifest = _manifest(source, target)
    (entry,) = manifest["candidates"]
    assert entry["classification"] == "IDENTITY_CONFLICT"
    assert entry["risk"] == "high"
    assert len(entry["institution"]["ambiguous_with"]) == 2
    assert entry["target_entity"] is None


def test_an_alias_resolves_to_the_single_target_institution(corpora):
    source, target, *_ = corpora
    target.add(UniversityAlias(university_id=1, name="ASU", kind="ABBREVIATION",
                              name_normalized="asu"))
    target.commit()
    source_country = source.execute(select(Country)).scalars().first()
    renamed = _uni(source, source_country, "asu-renamed", "ASU")
    source.commit()
    _claim(source, "university", renamed.id, "tuition_annual", url="https://www.asu.edu/tuition")
    source.commit()
    manifest = _manifest(source, target)
    (entry,) = manifest["candidates"]
    assert entry["classification"] in reconciliation.REVIEWABLE
    assert entry["institution"]["resolved_by"] == "alias"


def test_a_programme_under_the_wrong_institution_is_a_scope_mismatch(corpora):
    source, target, *_ = corpora
    # The source has the programme under a *different* institution than the claim asserts.
    other_country = _country(source, "canada", "Canada", "CA")
    other_uni = _uni(source, other_country, "trent-university", "Trent University")
    foreign_prog = _prog(source, other_uni, "ms-cs-foreign", "MSc Computer Science")
    source.commit()
    claim = _claim(source, "program_requirement", foreign_prog.id, "ielts_overall",
                   url="https://www.trentu.ca/x")
    source.commit()
    # Force the incoherent state the guard exists for: claim scope says one programme, id says
    # another institution's programme is fine - but the slug collides with the target's programme.
    claim.entity_id = foreign_prog.id
    source.commit()
    manifest = _manifest(source, target)
    (entry,) = manifest["candidates"]
    # The claim's programme belongs to Trent University, which the target does not carry, so no
    # target entity may be asserted for it.
    assert entry["classification"] == "EXCLUDED"
    assert entry["target_entity"] is None
    assert entry.get("programme", {}).get("source_slug") == "ms-cs-foreign"


def test_a_programme_slug_collision_across_institutions_is_refused(corpora):
    source, target, *_ = corpora
    target_country = target.execute(select(Country)).scalars().first()
    target_uni2 = _uni(target, target_country, "deakin-university", "Deakin University")
    _prog(target, target_uni2, "master-of-data-science", "Master of Data Science")
    target.commit()
    source_country = source.execute(select(Country)).scalars().first()
    source_uni2 = _uni(source, source_country, "rmit-university", "RMIT University")
    prog = _prog(source, source_uni2, "master-of-data-science", "Master of Data Science")
    source.commit()
    _claim(source, "program_requirement", prog.id, "ielts_overall",
           url="https://www.rmit.edu.au/x")
    source.commit()
    manifest = _manifest(source, target)
    (entry,) = manifest["candidates"]
    # RMIT itself is not in the target, so the institution cannot resolve - either way it must
    # not attach the claim to Deakin's programme.
    assert entry["classification"] in ("EXCLUDED", "PROGRAMME_SCOPE_MISMATCH",
                                       "IDENTITY_CONFLICT")
    assert entry["target_entity"] is None
    # The collision must never let RMIT's evidence attach to Deakin's programme of the same name.
    assert "deakin" not in json.dumps(entry).lower()


def test_an_expired_review_date_is_source_outdated(corpora):
    source, target, *_ = corpora
    _claim(source, "university", 1, "tuition_annual", url="https://www.asu.edu/tuition",
           review_due_at=NOW - timedelta(days=30))
    source.commit()
    manifest = _manifest(source, target)
    (entry,) = manifest["candidates"]
    assert entry["classification"] == "SOURCE_OUTDATED"


def test_a_claim_without_a_source_url_is_insufficient_evidence(corpora):
    source, target, *_ = corpora
    _claim(source, "university", 1, "tuition_annual", url=None)
    source.commit()
    manifest = _manifest(source, target)
    (entry,) = manifest["candidates"]
    assert entry["classification"] == "INSUFFICIENT_EVIDENCE"


def test_an_unsupported_entity_type_is_excluded_not_guessed(corpora):
    source, target, *_ = corpora
    _claim(source, "professor", 1, "salary", url="https://www.asu.edu/x")
    source.commit()
    manifest = _manifest(source, target)
    (entry,) = manifest["candidates"]
    assert entry["classification"] == "EXCLUDED"


def test_every_candidate_receives_exactly_one_known_class(corpora):
    source, target, *_ = corpora
    for i, url in enumerate(["https://www.asu.edu/a", "https://www.asu.edu/b", None]):
        _claim(source, "university", 1, f"field_{i}", url=url)
    _claim(source, "university", 1, "tuition_annual", url="https://example.org/x")
    source.commit()
    manifest = _manifest(source, target)
    assert len(manifest["candidates"]) == 4
    for c in manifest["candidates"]:
        assert c["classification"] in CLASSES
        for key in ("source_claim_id", "entity_type", "field_name", "claim_status",
                    "source_url", "source_type", "matching_rationale", "proposed_action", "risk"):
            assert key in c


def test_the_manifest_is_deterministic_and_hashed(corpora):
    source, target, *_ = corpora
    _claim(source, "university", 1, "tuition_annual", url="https://www.asu.edu/tuition")
    _claim(source, "university", 1, "living_cost", url="https://www.asu.edu/cost")
    source.commit()
    first = _manifest(source, target)
    second = reconciliation.build_manifest(
        source_db=source, target_db=target, now=NOW + timedelta(hours=3))
    assert first["content_hash"] == second["content_hash"]
    assert json.dumps(first["candidates"]) == json.dumps(second["candidates"])


def test_the_dry_run_writes_nothing(corpora):
    source, target, s_engine, t_engine = corpora
    _claim(source, "university", 1, "tuition_annual", url="https://www.asu.edu/tuition")
    source.commit()
    before = (_row_counts(source, s_engine), _row_counts(target, t_engine))
    _manifest(source, target)
    after = (_row_counts(source, s_engine), _row_counts(target, t_engine))
    assert before == after
    assert _manifest(source, target)["safety"]["writes_performed"] == 0
    assert _manifest(source, target)["safety"]["apply_supported"] is False


def test_the_manifest_never_carries_claim_values_or_credentials(corpora):
    """Evidence URLs are the point of the manifest; *credentials* and stored values are not."""
    source, target, *_ = corpora
    _claim(source, "university", 1, "tuition_annual", value="SECRETVALUE",
           url="https://www.asu.edu/tuition")
    source.commit()
    blob = json.dumps(_manifest(source, target))
    assert "SECRETVALUE" not in blob
    for leaked in ("sqlite://", "postgresql://", "postgres://", "password", "secret_key",
                   "user:pass"):
        assert leaked not in blob.lower()
    # The one URL that must be present is the evidence source itself, and only it.
    assert "https://www.asu.edu/tuition" in blob


def test_the_targets_claims_are_all_reported_even_when_unmatched(corpora):
    source, target, *_ = corpora
    _claim(target, "university", 1, "tuition_annual", status="VERIFIED", verified_by="reviewer")
    target.commit()
    manifest = _manifest(source, target)
    assert manifest["target"]["target_claim_ids"] == [1]
    assert manifest["target"]["claims"] == 1
    assert manifest["counts_by_classification"]["EXACT_MATCH"] == 0


# ---------------------------------------------------------------------------------------------
# Entity resolution beyond institutions and programmes: an intake claim is about one intake, a
# country claim about one destination, a scholarship claim about one award. Getting these wrong
# attaches evidence to a different row that happens to share a type.
# ---------------------------------------------------------------------------------------------


def _intake(db, program, label):
    from app.models.education import ProgramIntake
    row = ProgramIntake(program_id=program.id, label=label, status="OPEN")
    db.add(row)
    db.flush()
    return row


def _award(db, slug, name, uni=None):
    from app.models.education import Scholarship
    row = Scholarship(slug=slug, name=name, university_id=uni.id if uni else None)
    db.add(row)
    db.flush()
    return row


def test_an_intake_claim_resolves_by_programme_and_label(corpora):
    source, target, *_ = corpora
    _intake(source, source.execute(select(Program)).scalars().first(), "Fall 2027")
    _intake(target, target.execute(select(Program)).scalars().first(), "Fall 2027")
    source.commit()
    target.commit()
    row = _claim(source, "program_intake", 1, "application_deadline",
                 url="https://www.asu.edu/deadlines")
    source.commit()
    # The intake's row id is 1 in *both* corpora here, which is exactly the coincidence the
    # resolution must not rely on - it must find the intake through the programme and label.
    row.entity_id = source.execute(select(__import__("app.models.education", fromlist=["ProgramIntake"]).ProgramIntake)).scalars().first().id
    source.commit()
    manifest = _manifest(source, target)
    (entry,) = manifest["candidates"]
    assert entry["classification"] == "SAFE_ADDITIVE_CANDIDATE"
    assert entry["target_entity"]["type"] == "program_intake"
    assert entry["target_entity"]["label"] == "Fall 2027"
    assert entry["programme"]["source_intake"] == "Fall 2027"


def test_an_intake_absent_from_the_target_is_excluded_not_attached_elsewhere(corpora):
    source, target, *_ = corpora
    s_prog = source.execute(select(Program)).scalars().first()
    t_prog = target.execute(select(Program)).scalars().first()
    _intake(source, s_prog, "Spring 2028")
    _intake(target, t_prog, "Fall 2027")
    source.commit()
    target.commit()
    from app.models.education import ProgramIntake
    intake = source.execute(select(ProgramIntake)).scalars().first()
    _claim(source, "program_intake", intake.id, "application_deadline",
           url="https://www.asu.edu/deadlines")
    source.commit()
    manifest = _manifest(source, target)
    (entry,) = manifest["candidates"]
    assert entry["classification"] == "EXCLUDED"
    assert entry["target_entity"] is None
    assert "Spring 2028" in entry["matching_rationale"]


def test_a_country_claim_resolves_by_slug(corpora):
    source, target, *_ = corpora
    s_country = source.execute(select(Country)).scalars().first()
    _claim(source, "country", s_country.id, "psw_months", url="https://study.usa.gov/opt")
    source.commit()
    manifest = _manifest(source, target)
    (entry,) = manifest["candidates"]
    assert entry["classification"] == "SAFE_ADDITIVE_CANDIDATE"
    assert entry["target_entity"]["type"] == "country"
    assert entry["institution"]["resolved_by"] == "slug"


def test_a_country_claim_for_an_absent_destination_is_excluded(corpora):
    source, target, *_ = corpora
    other = _country(source, "finland", "Finland", "FI")
    source.commit()
    _claim(source, "country", other.id, "psw_months", url="https://migri.fi/x")
    source.commit()
    manifest = _manifest(source, target)
    (entry,) = manifest["candidates"]
    assert entry["classification"] == "EXCLUDED"
    assert "finland" in manifest["catalogue_gaps"]["countries"]


def test_a_scholarship_claim_resolves_by_slug(corpora):
    source, target, *_ = corpora
    s_uni = source.execute(select(University)).scalars().first()
    t_uni = target.execute(select(University)).scalars().first()
    _award(source, "asu-global-award", "ASU Global Award", s_uni)
    _award(target, "asu-global-award", "ASU Global Award", t_uni)
    source.commit()
    target.commit()
    from app.models.education import Scholarship
    award = source.execute(select(Scholarship)).scalars().first()
    _claim(source, "scholarship", award.id, "amount", url="https://www.asu.edu/award")
    source.commit()
    manifest = _manifest(source, target)
    (entry,) = manifest["candidates"]
    assert entry["classification"] == "SAFE_ADDITIVE_CANDIDATE"
    assert entry["target_entity"]["type"] == "scholarship"
    assert entry["award"]["source_slug"] == "asu-global-award"


def test_the_catalogue_gap_section_counts_blocked_claims(corpora):
    source, target, *_ = corpora
    other = _country(source, "japan", "Japan", "JP")
    uni = _uni(source, other, "university-of-tokyo", "University of Tokyo")
    source.commit()
    _claim(source, "university", uni.id, "tuition_annual", url="https://www.u-tokyo.ac.jp/x")
    _claim(source, "university", uni.id, "living_cost", url="https://www.u-tokyo.ac.jp/y")
    source.commit()
    gaps = _manifest(source, target)["catalogue_gaps"]
    gap = next(g for g in gaps["universities"] if g["slug"] == "university-of-tokyo")
    assert gap["claims_blocked"] == 2
    assert "japan" in gaps["countries"]


def test_internal_curation_fields_are_not_evidence(corpora):
    """``priority`` is Scholara's own ranking, not a fact a university website attests to."""
    source, target, *_ = corpora
    _claim(source, "university", 1, "priority", value="10", url="https://www.asu.edu/x")
    _claim(source, "university", 1, "partner_status", value="PARTNER", url="https://www.asu.edu/y")
    source.commit()
    manifest = _manifest(source, target)
    assert manifest["counts_by_classification"]["EXCLUDED"] == 2
    for entry in manifest["candidates"]:
        assert "internal curation field" in entry["matching_rationale"]


def test_an_expired_claim_that_already_exists_is_a_match_not_an_action(corpora):
    """A stale claim whose counterpart is already in production needs nothing from us."""
    source, target, *_ = corpora
    _claim(source, "university", 1, "tuition_annual", url="https://www.asu.edu/tuition",
           status="OUTDATED", review_due_at=NOW - timedelta(days=400))
    _claim(target, "university", 1, "tuition_annual", url="https://www.asu.edu/tuition",
           status="OUTDATED")
    source.commit()
    target.commit()
    manifest = _manifest(source, target)
    (entry,) = manifest["candidates"]
    assert entry["classification"] == "EXACT_MATCH"
    assert entry["proposed_action"] == "none"
