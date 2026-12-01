"""Ask Scholara must not claim evidence it does not have, and must route the question to the
tool that can actually answer it.

Two defects were reproduced against the production-shaped catalogue (23 universities and 55
programmes, all ``confidence=NEEDS_REVIEW``, ``knowledge_chunks`` empty):

1. **A false grounding claim.** ``grounded = bool(hits or data)`` and, in the tool layer,
   ``bool(data)``. ``{"programs": []}`` is a truthy dict holding no record, so every
   no-evidence turn came back with ``grounded: true`` next to "Verified information is
   currently unavailable". The student was told the answer had evidence, and the claim
   validator counted the turn as evidence-backed.

2. **The wrong tool ran.** ``detect_intent`` scanned a flat keyword list in declaration order,
   so "What IELTS score do I need … at X University" matched ``find_university`` (or nothing,
   for the word "general") and the English-requirement branch never executed. A student asking
   about IELTS got a programme list, and a student asking about tuition got a department list.

The tests below pin both, plus the honest states that must survive: no evidence means
``grounded`` false, and a real verified row means the tool payload carries it.
"""
from __future__ import annotations

import pytest
from app.core.database import SessionLocal
from app.services import assistant


@pytest.fixture()
def db():
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()


# ---------------------------------------------------------------- intent routing (defect 2)

@pytest.mark.parametrize("question, expected", [
    ("What IELTS score do I need for a master in Computer Science in Germany?",
     "english_requirements"),
    ("Do I need TOEFL or PTE for admission?", "english_requirements"),
    ("Is there an English language requirement for this course?", "english_requirements"),
    ("What is the tuition fee for MSc Business Analytics at Arizona State University?",
     "tuition"),
    ("How much does it cost to study in Canada per year?", "tuition"),
    ("Which scholarships are open to Bangladeshi PhD applicants in Japan?", "find_scholarship"),
    ("Tell me about University of Glasgow", "find_university"),
    ("Do I need supervisor approval for a PhD in Canada?", "find_faculty"),
])
def test_a_question_is_routed_to_the_tool_that_can_answer_it(question, expected):
    assert assistant.detect_intent(question) == expected


def test_a_specific_intent_beats_the_word_university_in_the_same_question():
    """The regression: "university" used to win because it was listed first."""
    assert assistant.detect_intent("university IELTS requirement") == "english_requirements"
    assert assistant.detect_intent("university tuition fees") == "tuition"


# ------------------------------------------------------- true evidence (defect 1, tool layer)

def test_the_tool_layer_reports_no_grounding_when_it_found_nothing(db, monkeypatch):
    monkeypatch.setattr(assistant, "search_programs", lambda *a, **k: [])
    result = assistant.answer(db, "What is the tuition fee for MSc Computer Science in Germany?")
    assert result["data"] == {"programs": []}
    assert result["grounded"] is False, "an empty list is not evidence"
    assert result["disclaimer"], "a no-evidence answer must carry the unavailable notice"


# ---------------------------------------------- the engine's own flag (defect 1, engine layer)

def test_the_engine_does_not_certify_an_empty_payload_as_grounded():
    """`_has_evidence` is the single place that decides; `{"programs": []}` must fail it."""
    from app.services import assistant_engine

    assert assistant_engine._has_evidence({"programs": []}) is False
    assert assistant_engine._has_evidence({"programs": [], "academic_year": None}) is False
    assert assistant_engine._has_evidence({"academic_year": {"year": 2027}}) is True
    assert assistant_engine._has_evidence({"programs": [{"name": "MSc"}]}) is True
    assert assistant_engine._has_evidence({"note": "text"}) is True
    assert assistant_engine._has_evidence({}) is False


def test_a_turn_with_no_evidence_never_claims_to_be_grounded(client):
    """End to end over HTTP, against the same catalogue the students use."""
    res = client.post("/api/v1/assistant/ask",
                      json={"question": "What IELTS score do I need for a master in Computer "
                                        "Science in Germany?"})
    assert res.status_code == 200, res.text
    body = res.json()
    if body["grounded"]:
        # Only legitimate when the repository really holds verified evidence this turn.
        assert body["retrieved"] or any(body.get("data", {}).values()), body
    else:
        assert "don't have a verified record" in body["answer"].lower()
