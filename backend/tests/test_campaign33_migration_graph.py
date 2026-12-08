"""Campaign 33 — the release's migration graph is linear with exactly one head.

A release that ships two heads, a cyclic chain, or a head other than the one the readiness check expects
would either fail to upgrade or silently leave the schema behind the code. This test reads the version
files themselves (no database needed) and pins the property.
"""
from __future__ import annotations

import re
from pathlib import Path

VERSIONS = Path(__file__).resolve().parent.parent / "alembic" / "versions"
HEAD = "b5c6d7e8f9a0"


def _revisions() -> dict[str, str | None]:
    graph: dict[str, str | None] = {}
    for path in VERSIONS.glob("*.py"):
        text = path.read_text(encoding="utf-8", errors="ignore")
        # Two forms exist in this repo: ``revision = "x"`` and ``revision: str = "x"``.
        rev = re.search(r"^revision\b[^=\n]*=\s*['\"]([0-9a-z_]+)['\"]", text, re.M)
        down = re.search(r"^down_revision\b[^=\n]*=\s*(.+)$", text, re.M)
        if not rev:
            continue
        value = None
        if down:
            value = re.search(r"['\"]([0-9a-z_]+)['\"]", down.group(1))
            value = value.group(1) if value else None
        graph[rev.group(1)] = value
    return graph


def test_the_graph_has_exactly_one_head():
    graph = _revisions()
    parents = {down for down in graph.values() if down}
    heads = [rev for rev in graph if rev not in parents]
    assert len(heads) == 1, heads
    assert heads[0] == HEAD


def test_every_down_revision_exists_and_there_is_no_cycle():
    graph = _revisions()
    for rev, down in graph.items():
        if down is not None:
            assert down in graph, f"{rev} points at unknown {down}"
    # Walk from the head; the chain must terminate at a root without revisiting a revision.
    seen = set()
    current = HEAD
    while current is not None:
        assert current not in seen, f"cycle at {current}"
        seen.add(current)
        current = graph.get(current)
    assert len(seen) == len(graph), (len(seen), len(graph))


def test_the_campaign_68_addition_is_chained_onto_the_previous_head():
    """Adding a migration moves the head by exactly one step; anything else is a mistake."""
    graph = _revisions()
    assert graph.get("a1b2c3d4e5f7") == "f1a2b3c4d5e6"


def test_the_campaign_75_addition_is_chained_onto_the_previous_head():
    """Campaign 75 (eligibility assessments) moves the head by exactly one step."""
    graph = _revisions()
    assert graph.get("c3d4e5f6a7b8") == "a1b2c3d4e5f7"


def test_the_campaign_77_addition_is_chained_onto_the_previous_head():
    """Campaign 77 (reviewed-evidence binding) moves the head by exactly one step."""
    graph = _revisions()
    assert graph.get("a4b5c6d7e8f9") == "c3d4e5f6a7b8"


def test_the_campaign_77_automation_addition_is_chained_onto_the_reviewed_hash_head():
    """Campaign 77 (external-scheduler run record) moves the head by exactly one more step."""
    graph = _revisions()
    assert graph.get("b5c6d7e8f9a0") == "a4b5c6d7e8f9"


def test_the_campaign_27_additions_are_chained_in_order():
    graph = _revisions()
    assert graph.get("c5d6e7f8a9b0") == "b4c5d6e7f8a9"
    assert graph.get("d6e7f8a9b0c1") == "c5d6e7f8a9b0"
    assert graph.get("e7f8a9b0c1d2") == "d6e7f8a9b0c1"
    # Campaign 40: verified email-change columns on top of the Campaign 27 head.
    assert graph.get("f1a2b3c4d5e6") == "e7f8a9b0c1d2"
