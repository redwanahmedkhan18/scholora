"""Campaign 71 - the two ways a correction could have left the old figure in place.

C71-1 (duplicate claims). The entity state is derived from the *newest* row per field, which is what
lets a correction supersede the figure it replaced. The sharp edge: when a field carries two live
claims and a reviewer disputes only one, the other keeps the value on display. A reviewer can
therefore believe they have withheld a figure that is still being served. The fixture this campaign
inherited contains exactly that shape (two preparation runs wrote two rows per field), so the hazard
is real rather than theoretical. The audit now reports it; nothing auto-reconciles it.

C71-2 (parent passages). ``retrieval._chunk_for`` folds a requirement's figures into the *programme*
passage. Invalidating only the requirement's own chunks leaves the programme text quoting the
superseded number, so a requirement edit must invalidate its owner as well.
"""
from __future__ import annotations

from app.models.crm import DataVerification, KnowledgeChunk
from app.models.education import Country, Program, ProgramRequirement, University
from app.services import catalogue_integrity, catalogue_writes, review
from sqlalchemy import and_, or_, select

from task2_helpers import new_session


def _institution(db, slug: str):
    country = db.execute(select(Country).where(Country.iso2 == "US")).scalars().first()
    university = University(name=f"C71 {slug} Uni", slug=f"c71-{slug}-uni", country_id=country.id,
                            city="Testville", overview="Campaign 71 test institution.",
                            confidence="NEEDS_REVIEW")
    db.add(university)
    db.flush()
    return university


def _programme_with_requirement(db, slug: str):
    university = _institution(db, slug)
    programme = Program(university_id=university.id, name=f"C71 {slug} BSc",
                        slug=f"c71-{slug}-bsc", degree_level="BACHELOR", discipline="Computing",
                        duration_months=36, tuition_annual=26000.0, confidence="NEEDS_REVIEW")
    db.add(programme)
    db.flush()
    requirement = ProgramRequirement(program_id=programme.id, min_cgpa=2.5, cgpa_scale=4.0,
                                     ielts_overall=6.0, toefl_ibt=72.0, confidence="NEEDS_REVIEW")
    db.add(requirement)
    db.flush()
    return programme, requirement


def _chunk(db, entity_type: str, entity_id: int, content: str):
    row = KnowledgeChunk(entity_type=entity_type, entity_id=entity_id, title="Passage",
                         content=content, url_path="/x", source_url="https://x.example.edu/p",
                         source_type="TIER_1_OFFICIAL_UNIVERSITY", confidence="VERIFIED")
    db.add(row)
    db.flush()
    return row


def test_a_requirement_edit_invalidates_the_programme_passage():
    """The 6.0 the assistant would quote lives in the programme chunk, not the requirement's."""
    db = new_session()
    try:
        programme, requirement = _programme_with_requirement(db, "parent")
        _chunk(db, "program", programme.id, "BSc tuition 26000. IELTS overall 6.0.")
        _chunk(db, "program_requirement", requirement.id, "IELTS overall 6.0, TOEFL 72.")
        db.commit()

        summary = catalogue_writes.apply_direct_edit(
            db, model=ProgramRequirement, row=requirement,
            payload={"ielts_overall": 6.5, "source_url": "https://x.example.edu/english",
                     "source_type": "TIER_1_OFFICIAL_UNIVERSITY"},
            actor="data@c71.scholara.test", blocked=catalogue_writes.TRUST_FIELDS)
        db.commit()

        assert summary["stale_chunks_removed"] == 2
        assert f"program:{programme.id}" in summary["invalidated_chunk_owners"]
        # Scoped to this test's two records: the database is shared with the rest of the suite, and
        # other suites' passages are not this test's business.
        left = list(db.execute(select(KnowledgeChunk).where(
            or_(and_(KnowledgeChunk.entity_type == "program",
                     KnowledgeChunk.entity_id == programme.id),
                and_(KnowledgeChunk.entity_type == "program_requirement",
                     KnowledgeChunk.entity_id == requirement.id)))).scalars())
        assert left == [], "a passage quoting the superseded requirement survived the correction"
    finally:
        db.close()


def test_an_unrelated_programme_keeps_its_passage():
    """Invalidating the owner must not reach across institutions."""
    db = new_session()
    try:
        edited_programme, requirement = _programme_with_requirement(db, "own")
        other_programme, _other_req = _programme_with_requirement(db, "other")
        _chunk(db, "program", edited_programme.id, "own programme passage")
        _chunk(db, "program", other_programme.id, "other programme passage")
        db.commit()

        catalogue_writes.apply_direct_edit(
            db, model=ProgramRequirement, row=requirement,
            payload={"ielts_overall": 7.0, "source_url": "https://x.example.edu/english",
                     "source_type": "TIER_1_OFFICIAL_UNIVERSITY"},
            actor="data@c71.scholara.test", blocked=catalogue_writes.TRUST_FIELDS)
        db.commit()

        kept = list(db.execute(select(KnowledgeChunk).where(
            KnowledgeChunk.entity_type == "program",
            KnowledgeChunk.entity_id == other_programme.id)).scalars())
        assert len(kept) == 1, "an unrelated institution's passage was discarded"
    finally:
        db.close()


def test_duplicate_live_claims_are_reported():
    """Two live claims on one field is a register defect a data manager must see."""
    db = new_session()
    try:
        _programme, requirement = _programme_with_requirement(db, "dup")
        for value, status in (("6.0", "NEEDS_REVIEW"), ("6.0", "VERIFIED")):
            db.add(DataVerification(entity_type="program_requirement", entity_id=requirement.id,
                                    field_name="ielts_overall", field_value=value, status=status,
                                    source_url="https://x.example.edu/e",
                                    source_type="TIER_1_OFFICIAL_UNIVERSITY"))
        db.commit()

        report = catalogue_integrity.audit(db)
        duplicates = [f for f in report["findings"] if f["category"] == "duplicate_claim"]
        assert duplicates, "a field with two live claims was not reported"
        assert any(f["entity_id"] == requirement.id for f in duplicates)
        assert report["counts"]["duplicate_claim"] >= 1
    finally:
        db.close()


def test_a_withdrawn_duplicate_is_not_an_active_claim():
    """Withdrawing the redundant row clears the finding: the workflow can resolve it."""
    db = new_session()
    try:
        _programme, requirement = _programme_with_requirement(db, "wd")
        for value, status in (("6.0", "NEEDS_REVIEW"), ("6.0", "VERIFIED")):
            db.add(DataVerification(entity_type="program_requirement", entity_id=requirement.id,
                                    field_name="ielts_overall", field_value=value, status=status,
                                    source_url="https://x.example.edu/e",
                                    source_type="TIER_1_OFFICIAL_UNIVERSITY"))
        db.commit()
        stale = db.execute(select(DataVerification).where(
            DataVerification.entity_type == "program_requirement",
            DataVerification.entity_id == requirement.id,
            DataVerification.status == "NEEDS_REVIEW")).scalars().first()
        review.withdraw_field(db, stale, actor_email="data@c71.scholara.test",
                              note="duplicate of a current claim")
        db.commit()

        report = catalogue_integrity.audit(db)
        remaining = [f for f in report["findings"]
                     if f["category"] == "duplicate_claim" and f["entity_id"] == requirement.id]
        assert remaining == [], "a withdrawn claim still counted as live"
    finally:
        db.close()


def test_an_approved_change_restores_the_entity_stamp():
    """C71-3: the correction can only be answerable if the decision leaves a verification date.

    The natural order is: the reviewer confirms the corrected field, then a data manager decides
    the change. In that order the promotion is withheld while the change is open, so without a
    re-derivation the record keeps a NULL stamp for ever and ``is_answerable`` refuses it - a
    workflow that can only withhold.
    """
    from app.core import verification_policy as policy
    from app.services import catalogue_changes

    db = new_session()
    try:
        _programme, requirement = _programme_with_requirement(db, "stamp")
        db.add(DataVerification(entity_type="program_requirement", entity_id=requirement.id,
                                field_name="ielts_overall", field_value="6.0",
                                status="NEEDS_REVIEW",
                                source_url="https://x.example.edu/english",
                                source_type="TIER_1_OFFICIAL_UNIVERSITY"))
        db.commit()

        catalogue_writes.apply_direct_edit(
            db, model=ProgramRequirement, row=requirement,
            payload={"ielts_overall": 6.5, "source_url": "https://x.example.edu/english",
                     "source_type": "TIER_1_OFFICIAL_UNIVERSITY"},
            actor="data@c71.scholara.test", blocked=catalogue_writes.TRUST_FIELDS)
        db.commit()

        pending = catalogue_changes.pending_for(db, "program_requirement", requirement.id)
        assert pending
        replacement = db.execute(select(DataVerification).where(
            DataVerification.entity_type == "program_requirement",
            DataVerification.entity_id == requirement.id,
            DataVerification.status == "NEEDS_REVIEW",
            DataVerification.field_value.in_(("6.5", "6.5.0")))).scalars().first()
        review.resolve_field(db, replacement, status="VERIFIED",
                             actor_email="reviewer@c71.scholara.test", note="matches the page")
        db.commit()

        # The reviewer's decision could not promote: the change was still open.
        db.refresh(requirement)
        assert requirement.verified_at is None, "promotion happened while a change was pending"
        assert policy.is_answerable(requirement) is False

        # Deciding the change is the other half, and it must re-derive.
        catalogue_changes.decide(db, pending[0], status="APPROVED", actor="data@c71.scholara.test")
        db.commit()
        state = review.reapply_entity_state(db, "program_requirement", requirement.id,
                                            actor_email="data@c71.scholara.test")
        db.commit()
        db.refresh(requirement)
        assert state == "VERIFIED"
        assert requirement.verified_at is not None, \
            "an approved correction left the record with no verification date"
        assert policy.is_answerable(requirement) is True
    finally:
        db.close()


def test_a_rejected_change_promotes_nothing():
    """The re-derivation is not a rubber stamp: a rejected change leaves the record withheld."""
    from app.core import verification_policy as policy
    from app.services import catalogue_changes

    db = new_session()
    try:
        _programme, requirement = _programme_with_requirement(db, "rej")
        db.add(DataVerification(entity_type="program_requirement", entity_id=requirement.id,
                                field_name="ielts_overall", field_value="6.0",
                                status="NEEDS_REVIEW",
                                source_url="https://x.example.edu/english",
                                source_type="TIER_1_OFFICIAL_UNIVERSITY"))
        db.commit()

        catalogue_writes.apply_direct_edit(
            db, model=ProgramRequirement, row=requirement,
            payload={"ielts_overall": 6.5, "source_url": "https://x.example.edu/english",
                     "source_type": "TIER_1_OFFICIAL_UNIVERSITY"},
            actor="data@c71.scholara.test", blocked=catalogue_writes.TRUST_FIELDS)
        db.commit()

        pending = catalogue_changes.pending_for(db, "program_requirement", requirement.id)
        catalogue_changes.decide(db, pending[0], status="REJECTED",
                                 actor="data@c71.scholara.test", note="page does not say this")
        db.commit()
        review.reapply_entity_state(db, "program_requirement", requirement.id,
                                    actor_email="data@c71.scholara.test")
        db.commit()
        db.refresh(requirement)
        assert policy.is_answerable(requirement) is False
    finally:
        db.close()
