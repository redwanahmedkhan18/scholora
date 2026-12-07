"""Campaign 70 - a corrected catalogue value must not be quotable as its old self.

The gap this file exists for: indexing is a *full rebuild*, so a ``KnowledgeChunk`` written before
a catalogue edit holds the **previous** figure in its ``content`` until the next indexing run. The
read-time policy gates a chunk on the live entity, which protects the window while the entity is
``NEEDS_REVIEW`` - but not the window *after* a reviewer re-verifies the corrected value: the row
is usable again and the assistant would quote the old number as verified.

The fix is not to leave that to timing. A material edit removes the affected entity's chunks in the
same transaction, so the stale passage cannot outlive the value it describes. Nothing here can
promote trust; the tests only prove that a stale passage is not left behind.
"""
from __future__ import annotations

from app.models.crm import KnowledgeChunk
from app.models.education import Country, Program, University
from app.services import catalogue_writes
from sqlalchemy import select, update

from task2_helpers import new_session


def _chunk(db, *, entity_type: str, entity_id: int, content: str) -> KnowledgeChunk:
    """One indexed passage, in the shape ``retrieval.index_documents`` writes."""
    row = KnowledgeChunk(entity_type=entity_type, entity_id=entity_id, title="Tuition",
                         content=content, url_path="/x", source_url="https://x.example.edu/t",
                         source_type="TIER_1_OFFICIAL_UNIVERSITY", confidence="VERIFIED")
    db.add(row)
    db.flush()
    return row


def _programme(db, slug: str, tuition: float = 20000.0):
    country = db.execute(select(Country).where(Country.iso2 == "US")).scalars().first()
    university = University(name=f"C70 {slug} Uni", slug=f"c70-{slug}-uni", country_id=country.id,
                            city="Testville", overview="Campaign 70 test institution.",
                            confidence="NEEDS_REVIEW")
    db.add(university)
    db.flush()
    programme = Program(university_id=university.id, name=f"C70 {slug} MSc",
                        slug=f"c70-{slug}-msc", degree_level="MASTER", discipline="Engineering",
                        duration_months=12, tuition_annual=tuition, confidence="VERIFIED",
                        verified_at=None, source_url="https://x.example.edu/t",
                        source_type="TIER_1_OFFICIAL_UNIVERSITY")
    db.add(programme)
    db.flush()
    return programme


def test_material_edit_removes_the_stale_chunk():
    """The index entry for the edited record is gone, so the old figure cannot be served."""
    db = new_session()
    try:
        programme = _programme(db, "mat")
        _chunk(db, entity_type="program", entity_id=programme.id,
               content=f"MSc tuition is {programme.tuition_annual:.0f} per year")
        db.commit()

        summary = catalogue_writes.apply_direct_edit(
            db, model=Program, row=programme, payload={"tuition_annual": 21000.0},
            actor="editor@c70.scholara.test", blocked=catalogue_writes.TRUST_FIELDS)
        db.commit()

        assert summary["invalidated"] is True
        assert summary["stale_chunks_removed"] == 1
        left = list(db.execute(select(KnowledgeChunk).where(
            KnowledgeChunk.entity_type == "program",
            KnowledgeChunk.entity_id == programme.id)).scalars())
        assert left == [], "a passage describing the superseded value is still indexed"
    finally:
        db.close()


def test_other_records_keep_their_chunks():
    """Only the edited entity is affected: a correction must not empty the whole index."""
    db = new_session()
    try:
        edited = _programme(db, "one")
        untouched = _programme(db, "two")
        _chunk(db, entity_type="program", entity_id=edited.id, content="MSc one tuition")
        _chunk(db, entity_type="program", entity_id=untouched.id, content="MSc two tuition")
        db.commit()

        catalogue_writes.apply_direct_edit(
            db, model=Program, row=edited, payload={"tuition_annual": 21500.0},
            actor="editor@c70.scholara.test", blocked=catalogue_writes.TRUST_FIELDS)
        db.commit()

        kept = list(db.execute(select(KnowledgeChunk).where(
            KnowledgeChunk.entity_type == "program",
            KnowledgeChunk.entity_id == untouched.id)).scalars())
        assert len(kept) == 1, "an unrelated record lost its passage"
    finally:
        db.close()


def test_presentation_edit_keeps_the_chunks():
    """A non-factual edit does not invalidate anything, so it must not drop the passages either."""
    db = new_session()
    try:
        programme = _programme(db, "pres")
        _chunk(db, entity_type="program", entity_id=programme.id, content="MSc tuition prose")
        db.commit()

        summary = catalogue_writes.apply_direct_edit(
            db, model=Program, row=programme, payload={"slug": "c70-pres-renamed"},
            actor="editor@c70.scholara.test", blocked=catalogue_writes.TRUST_FIELDS)
        db.commit()

        assert summary["invalidated"] is False
        assert summary.get("stale_chunks_removed", 0) == 0
        kept = list(db.execute(select(KnowledgeChunk).where(
            KnowledgeChunk.entity_type == "program",
            KnowledgeChunk.entity_id == programme.id)).scalars())
        assert len(kept) == 1, "a presentation-only edit discarded evidence-bearing passages"
    finally:
        db.close()


def test_chunk_removal_rolls_back_with_the_edit():
    """The deletion shares the caller's transaction: a failed edit cannot leave a hole in the index."""
    db = new_session()
    try:
        programme = _programme(db, "rb")
        _chunk(db, entity_type="program", entity_id=programme.id, content="MSc rollback tuition")
        db.commit()

        catalogue_writes.apply_direct_edit(
            db, model=Program, row=programme, payload={"tuition_annual": 22000.0},
            actor="editor@c70.scholara.test", blocked=catalogue_writes.TRUST_FIELDS)
        db.rollback()

        kept = list(db.execute(select(KnowledgeChunk).where(
            KnowledgeChunk.entity_type == "program",
            KnowledgeChunk.entity_id == programme.id)).scalars())
        assert len(kept) == 1, "the index was emptied by an edit that never committed"
    finally:
        db.close()


def test_edit_cannot_promote_trust_while_removing_passages():
    """Removal is the only new capability; it must not become a route to VERIFIED."""
    db = new_session()
    try:
        programme = _programme(db, "trust")
        _chunk(db, entity_type="program", entity_id=programme.id, content="MSc trust tuition")
        db.commit()

        catalogue_writes.apply_direct_edit(
            db, model=Program, row=programme, payload={
                "tuition_annual": 23000.0, "confidence": "VERIFIED",
                "verified_by": "sneaky@c70.scholara.test"},
            actor="editor@c70.scholara.test", blocked=catalogue_writes.TRUST_FIELDS)
        db.commit()
        db.refresh(programme)

        assert programme.confidence != "VERIFIED", "a generic edit certified its own value"
        assert (programme.verified_by or "") != "sneaky@c70.scholara.test"
    finally:
        db.close()


def test_the_correction_sequence_is_safe_end_to_end():
    """§10: contradiction -> corrected value -> approval cannot skip a step.

    The sequence a real correction must follow, asserted on a throwaway database: the edit
    registers a claim rather than asserting a fact, an open change withholds the entity, a
    reviewer's verification alone does not certify it, and the contradicted row is retained as
    history rather than deleted.
    """
    from app.models.crm import DataVerification
    from app.services import catalogue_changes, review

    db = new_session()
    try:
        programme = _programme(db, "seq")
        programme_id = programme.id
        _chunk(db, entity_type="program", entity_id=programme.id, content="MSc seq tuition 20000")
        # The register row the catalogue figure rests on: the claim the correction contradicts.
        db.add(DataVerification(entity_type="program", entity_id=programme.id,
                                field_name="tuition_annual", field_value="20000.0",
                                status="NEEDS_REVIEW",
                                source_url="https://x.example.edu/tuition",
                                source_type="TIER_1_OFFICIAL_UNIVERSITY"))
        db.commit()

        # 1. The contradiction: the stored figure is corrected, with its own source.
        summary = catalogue_writes.apply_direct_edit(
            db, model=Program, row=programme, payload={
                "tuition_annual": 24000.0,
                "source_url": "https://x.example.edu/tuition",
                "source_type": "TIER_1_OFFICIAL_UNIVERSITY"},
            actor="data@c70.scholara.test", blocked=catalogue_writes.TRUST_FIELDS)
        db.commit()
        assert "tuition_annual" in summary["material_fields"]

        claims = list(db.execute(select(DataVerification).where(
            DataVerification.entity_type == "program",
            DataVerification.entity_id == programme.id)).scalars())
        assert any(str(c.field_value) in ("24000.0", "24000") for c in claims), \
            "the corrected value did not enter the register"
        assert all(c.status == "NEEDS_REVIEW" for c in claims), "an edit certified its own value"

        pending = catalogue_changes.pending_for(db, "program", programme.id)
        assert pending, "the correction left no decision for a human to make"

        # 2. An open change withholds the entity.
        assert review.recompute_entity_confidence(db, "program", programme.id) != "VERIFIED"

        # 3. The reviewer verifies the corrected claim, with provenance and a name. Not enough:
        #    the change is still open, so nothing may be certified around it.
        corrected = next(c for c in claims if str(c.field_value) in ("24000.0", "24000"))
        review.resolve_field(db, corrected, status="VERIFIED",
                             actor_email="reviewer@c70.scholara.test",
                             note="confirmed against the official tuition page")
        db.commit()
        assert review.recompute_entity_confidence(db, "program", programme.id) != "VERIFIED", \
            "a verification certified an open, undecided change"

        # 4. The data manager decides the change; only now can the entity clear.
        catalogue_changes.decide(db, pending[0], status="APPROVED",
                                 actor="data@c70.scholara.test", note="matches official page")
        db.commit()
        assert review.recompute_entity_confidence(db, "program", programme.id) == "VERIFIED"

        # 5. The contradicted row is retained and inert: the derivation reads the current row per
        #    field, so an older decision about the old figure cannot resurrect it. Withdrawal is
        #    housekeeping, not a gate - and it never promotes anything either.
        stale = [c for c in claims if c.id != corrected.id]
        assert stale, "the contradicted claim was deleted instead of retained as history"
        for row in stale:
            review.withdraw_field(db, row, actor_email="data@c70.scholara.test",
                                  note="superseded by the corrected value")
        db.commit()
        assert review.recompute_entity_confidence(db, "program", programme.id) == "VERIFIED"
        db.refresh(stale[0])
        assert stale[0].status == "WITHDRAWN"

        # 6. No stale passage survived to describe either value.
        left = list(db.execute(select(KnowledgeChunk).where(
            KnowledgeChunk.entity_type == "program",
            KnowledgeChunk.entity_id == programme.id)).scalars())
        assert left == [], "a passage written from the superseded value is still indexed"
    finally:
        # This test deliberately certifies a record, so it must not leave a usable one behind for
        # the retrieval and assistant suites that share this database. Lowering trust is always
        # allowed and is the least destructive way to take the artefact out of circulation.
        try:
            db.rollback()
            db.execute(update(Program).where(Program.id == programme_id).values(
                confidence="NEEDS_REVIEW", verified_at=None, verified_by=None)) \
                if 'programme_id' in dir() else None
            db.commit()
        finally:
            db.close()
