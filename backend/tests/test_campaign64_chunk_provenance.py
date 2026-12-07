"""Campaign 64 — an indexed chunk must not claim a verification it cannot support.

**Finding.** Production reported 121 chunks with 18 labelled ``VERIFIED`` and **0** quotable
(``chunks_verified = 0``, ``corpus_ready = false``). Root cause, read from the live database:
every one of those 18 was a *country* chunk carrying

    source_url = NULL   source_type = NULL   verified_at = NULL   confidence = 'VERIFIED'

``retrieval._chunk_for``'s country branch hard-coded ``"confidence": "VERIFIED"`` while setting
every provenance field to ``None``, because ``countries`` has no provenance columns at all (it
does not use ``VerificationMixin``). So the corpus contained 18 passages that looked verified to
anything reading the label, and were refused only by the read-time policy — two different opinions
about the same row held in two places.

That is the "INDEXED therefore VERIFIED" error this platform exists to prevent, and it is
invisible in tests that only assert counts. The tests below assert the *invariant* instead:

    a passage may be labelled VERIFIED only if it also carries a source and a verification date.

It would have failed on the old code for all 18 country chunks, and it is the check that makes the
label trustworthy rather than merely present.
"""
from __future__ import annotations

import pytest
from app.core import verification_policy as policy
from app.services import retrieval
from sqlalchemy import func, select


# ------------------------------------------------------------------ the invariant
def assert_label_is_earned(chunks, where: str) -> None:
    """Every chunk claiming VERIFIED must carry the provenance that claim depends on."""
    offenders = [
        (getattr(c, "entity_type", "?"), getattr(c, "entity_id", "?"), getattr(c, "slug", "?"))
        for c in chunks
        if str(getattr(c, "confidence", "") or "").upper() == "VERIFIED"
        and (not getattr(c, "source_url", None) or not getattr(c, "verified_at", None))
    ]
    assert not offenders, (
        f"{len(offenders)} chunk(s) claim VERIFIED without provenance in {where}: {offenders[:5]}"
    )


def test_a_country_passage_never_claims_verification(db):
    """The exact defect: ``countries`` cannot carry provenance, so its passage cannot claim it."""
    from app.models.education import Country

    country = db.execute(select(Country).limit(1)).scalars().first()
    if country is None:
        pytest.skip("no countries in the fixture database")

    payload = retrieval._chunk_for("country", country)
    assert payload is not None
    assert payload["confidence"] != "VERIFIED", (
        "a country summary has no source_url/source_type/verified_at columns to justify VERIFIED"
    )
    assert payload["source_url"] is None and payload["verified_at"] is None
    # It is still indexed: an operator must be able to see that the record exists.
    assert payload["content"].strip()


def test_every_built_passage_earns_its_label(db):
    """Same invariant, applied to every entity type the indexer knows about."""
    for entity_type, model in retrieval.SOURCES:
        for obj in db.execute(select(model).limit(5)).scalars():
            payload = retrieval._chunk_for(entity_type, obj)
            if not payload:
                continue
            if str(payload.get("confidence", "")).upper() == "VERIFIED":
                assert payload.get("source_url") and payload.get("verified_at"), (
                    f"{entity_type}#{getattr(obj, 'id', '?')} claims VERIFIED with no provenance"
                )


def test_the_rebuilt_index_contains_no_unearned_verified_label(db):
    """The end-to-end guarantee, over the whole corpus a rebuild actually writes."""
    retrieval.rebuild_index(db, embed=False)
    chunks = list(db.execute(select(retrieval.KnowledgeChunk)).scalars())
    assert chunks, "the rebuild produced no chunks at all"
    assert_label_is_earned(chunks, "the rebuilt corpus")


def test_corpus_status_counts_only_what_the_policy_accepts(db):
    """``chunks_verified`` is a policy decision, not a count of the VERIFIED label.

    This is what made the production number readable-but-misleading: 18 chunks said VERIFIED and
    none was quotable. The two numbers must agree by construction once labels are earned.
    """
    from app.core import diagnostics

    retrieval.rebuild_index(db, embed=False)
    status = diagnostics.corpus_status(db)
    labelled = int(status["by_confidence"].get("VERIFIED", 0))
    accepted = [c for c in db.execute(
        select(retrieval.KnowledgeChunk)
        .where(func.upper(retrieval.KnowledgeChunk.confidence) == "VERIFIED")
    ).scalars()
        if policy.evaluate_record(db, c, entity_type=c.entity_type).usable]
    assert status["chunks_verified"] == len(accepted)
    assert status["chunks_verified"] <= labelled, "more quotable chunks than verified labels"
    if status["chunks_verified"] == 0:
        assert status["corpus_ready"] is False
        assert status["reason"] == "no_verified_records"


def test_an_indexed_unverified_passage_is_not_retrievable_as_official(db):
    """INDEXED is not VERIFIED: the read-time gate must still refuse unsourced passages.

    Locally the fixture data is demo/unverified, so this is the realistic path: the corpus exists
    and may be searched, but nothing in it may be quoted as an official figure.
    """
    retrieval.rebuild_index(db, embed=False)
    unverified = list(db.execute(
        select(retrieval.KnowledgeChunk)
        .where(func.upper(retrieval.KnowledgeChunk.confidence) != "VERIFIED")
    ).scalars())
    assert unverified, "expected unverified chunks in the fixture corpus"
    for chunk in unverified[:20]:
        decision = policy.evaluate_record(db, chunk, entity_type=chunk.entity_type)
        assert decision.usable is False
        assert decision.reason in (
            policy.REASON_NOT_VERIFIED, policy.REASON_NO_VERIFICATION_DATE, policy.REASON_DEMO,
            policy.REASON_NO_SOURCE, policy.REASON_SECONDARY_ONLY, policy.REASON_CONFLICTING,
            policy.REASON_REVIEW_OVERDUE, policy.REASON_STALE,
        )
