"""Grounding must describe the answer, not the candidate set.

Campaign 15 left one Medium finding: a chunk could match while nothing quotable existed, so
``grounded`` reported ``true`` beside the text "Verified information is currently unavailable"
(with a citation attached). The evidence existed; the answer used none of it. A grounding flag
is a promise about what the student is reading, so it is now taken from the claim validator's
record — claims checked and not rejected — and citations are dropped when nothing was supported.

These tests use the real engine with the retrieval/tool layers stubbed, so they exercise the
actual grading and source assembly rather than a copy of it.
"""
from __future__ import annotations

import pytest
from app.core.database import SessionLocal
from app.services import assistant_engine, retrieval

UNAVAILABLE = ("Verified information is currently unavailable. "
               "Please confirm this requirement with the university or a counselor before applying.")


@pytest.fixture()
def db():
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()


def _hit(**overrides):
    hit = {
        "entity_type": "university", "slug": "institute-of-science-tokyo",
        "title": "Institute of Science Tokyo", "content": "Institute of Science Tokyo is in Japan.",
        "source_url": "https://www.isct.ac.jp/en/001/about",
        "url_path": "/universities/japan/institute-of-science-tokyo",
        "source_type": "TIER_1_OFFICIAL_UNIVERSITY", "confidence": "VERIFIED",
        "verified_at": "2026-11-29T00:00:00", "score": 0.9,
    }
    hit.update(overrides)
    return hit


def _run(db, monkeypatch, *, hits, answer, data=None):
    monkeypatch.setattr(retrieval, "search", lambda *a, **k: hits)
    monkeypatch.setattr(assistant_engine.tools_mod, "answer",
                        lambda *a, **k: {"intent": "tuition", "answer": answer,
                                         "data": data if data is not None else {}, "citations": []})
    return assistant_engine.ask(db, "What is the annual tuition at Institute of Science Tokyo?")


def test_a_matched_chunk_with_nothing_quotable_is_not_grounded(db, monkeypatch):
    """The Campaign 15 finding: evidence retrieved, answer asserts nothing, flag must be false."""
    result = _run(db, monkeypatch, hits=[_hit()], answer=UNAVAILABLE)
    assert result["grounded"] is False, "a retrieval match alone is not grounding"
    assert result["sources"] == [], "a source must not be cited beside text it did not support"


def test_an_empty_candidate_set_is_not_grounded(db, monkeypatch):
    result = _run(db, monkeypatch, hits=[], answer=UNAVAILABLE)
    assert result["grounded"] is False
    assert result["sources"] == []


def test_a_row_without_any_quotable_field_is_not_grounded(db, monkeypatch):
    """A database row is not evidence either: `{"programs": []}` style containers prove nothing."""
    result = _run(db, monkeypatch, hits=[], answer=UNAVAILABLE, data={"programs": []})
    assert result["grounded"] is False


def test_a_supported_factual_answer_is_grounded_and_cites_its_source(db, monkeypatch):
    # The sentence must be supported by the passage text itself; the validator is strict on
    # purpose and rejects a detail the evidence does not contain.
    answer = "Institute of Science Tokyo is in Japan."
    result = _run(db, monkeypatch, hits=[_hit()], answer=answer)
    assert result["grounded"] is True, "an answer whose sentence is supported must be grounded"
    assert result["sources"], "a grounded answer must carry the evidence behind it"
    assert result["sources"][0]["url"] == "https://www.isct.ac.jp/en/001/about"
