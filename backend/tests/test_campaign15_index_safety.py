"""Unverified catalogue content must never reach a student, and a rebuild must never lose the index.

Campaign 14 left the knowledge index empty on purpose: nobody had verified anything, so indexing
would only have made unverified passages retrievable. Campaign 15 had to decide *where* that gate
lives. It lives in exactly one place — ``retrieval.search`` applies
``verification_policy.evaluate_record`` to every candidate before a ranking, a citation or the
model's context is built — and each chunk carries the record's confidence and DEMO provenance so
that gate can reject it.

These tests pin the properties an operator needs before rebuilding:

1. unverified/demo rows may exist in the corpus but are never returned;
2. a verified, non-demo record is returned, with its source URL intact;
3. conflicting and stale verifications are not returned;
4. rebuilding twice does not duplicate;
5. a failed rebuild leaves the previous index in place.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from app.core.database import SessionLocal
from app.models.crm import KnowledgeChunk
from app.models.education import University
from app.services import retrieval

QUERY = "Arizona State University"


@pytest.fixture()
def db():
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()


def _hits(db, query: str = QUERY) -> list[dict]:
    return retrieval.search(db, query, limit=6, entity_types=["university"])


def _make_verified(db, uni: University) -> None:
    """Non-demo and verified, exactly as the review workflow leaves a record.

    The seeded catalogue is demo data (``verified_by`` names the sample dataset), so the policy
    rejects it before it ever reads ``confidence`` — correctly.
    """
    uni.confidence = "VERIFIED"
    uni.verified_at = datetime.now(timezone.utc)
    uni.source_url = "https://www.example.ac.jp/admissions"
    uni.source_type = "TIER_1_OFFICIAL_UNIVERSITY"
    uni.verified_by = "reviewer@scholara.test"
    db.commit()


def _restore(db, uni: University) -> None:
    uni.confidence = "NEEDS_REVIEW"
    db.commit()
    retrieval.rebuild_index(db, embed=False)


def test_the_unverified_catalogue_is_indexed_but_never_retrieved(db):
    report = retrieval.rebuild_index(db, embed=False)
    assert report["university"] >= 1, "the operator must still see that records exist"
    assert db.query(KnowledgeChunk).count() >= 1

    assert _hits(db) == [], "an unverified (demo) record reached a student-visible hit"


def test_a_verified_record_is_retrieved_with_its_source(db):
    uni = db.query(University).filter(University.name == QUERY).one()
    _make_verified(db, uni)
    try:
        retrieval.rebuild_index(db, embed=False)
        hits = _hits(db)
        assert hits, "a verified record must be retrievable"
        assert hits[0]["slug"] == uni.slug
        assert hits[0]["source_url"] == "https://www.example.ac.jp/admissions"
        chunk = db.query(KnowledgeChunk).filter(
            KnowledgeChunk.entity_type == "university",
            KnowledgeChunk.entity_id == uni.id).one()
        assert chunk.confidence == "VERIFIED"
        assert chunk.verified_at is not None
    finally:
        _restore(db, uni)


def test_a_conflicting_record_is_not_retrieved(db):
    uni = db.query(University).filter(University.name == QUERY).one()
    _make_verified(db, uni)
    uni.confidence = "CONFLICTING"
    db.commit()
    try:
        retrieval.rebuild_index(db, embed=False)
        assert _hits(db) == [], "a disputed record must not be quoted"
    finally:
        _restore(db, uni)


def test_an_expired_verification_is_not_retrieved(db):
    uni = db.query(University).filter(University.name == QUERY).one()
    _make_verified(db, uni)
    uni.verified_at = datetime.now(timezone.utc) - timedelta(days=800)
    db.commit()
    try:
        retrieval.rebuild_index(db, embed=False)
        assert _hits(db) == [], "a stale verification must not be served as current"
    finally:
        _restore(db, uni)


def test_rebuilding_twice_is_idempotent(db):
    retrieval.rebuild_index(db, embed=False)
    first = db.query(KnowledgeChunk).count()
    retrieval.rebuild_index(db, embed=False)
    assert db.query(KnowledgeChunk).count() == first, "a rebuild must not duplicate chunks"


def test_a_failed_rebuild_preserves_the_previous_index(db, monkeypatch):
    retrieval.rebuild_index(db, embed=False)
    good = db.query(KnowledgeChunk).count()
    assert good >= 1

    def boom(*_a, **_k):
        raise RuntimeError("provider down")

    monkeypatch.setattr(retrieval, "_chunk_for", boom)
    with pytest.raises(RuntimeError):
        retrieval.rebuild_index(db, embed=False)
    monkeypatch.undo()
    db.rollback()
    assert db.query(KnowledgeChunk).count() == good, (
        "a failed rebuild replaced a valid index with nothing")


# ------------------------------------------------------- domain gate (Campaign 15 finding)

def test_an_institution_identity_question_is_not_refused_as_off_topic():
    """A real student question was refused by the domain gate.

    "Where is Institute of Science Tokyo and what is it?" contains no "university", no
    destination name and no study keyword, so the gate scored it as unrelated. Asking about a
    higher-education institution is exactly what this assistant is for; the institution-type
    nouns now clear the allow threshold, and genuinely off-topic questions still do not.
    """
    from app.services import domain_gate

    assert domain_gate.classify(
        "Where is Institute of Science Tokyo and what is it?").decision == domain_gate.ALLOW
    assert domain_gate.classify(
        "Is Tokyo Institute of Technology still a separate university?").decision == domain_gate.ALLOW

    # Widening must not open the gate: these stay refused or clarified, never answered.
    assert domain_gate.classify("who won the football world cup?").decision == domain_gate.REFUSE
    assert domain_gate.classify("what is the capital of Canada?").decision != domain_gate.ALLOW
