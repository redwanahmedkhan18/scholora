"""Campaign 65 — the conflict register is read once per transaction, not once per record.

Measured defect (production, this campaign): ``GET /api/v1/programs?page_size=12`` took **31.5 s**
and issued **156 queries**.

    $ python /tmp/prof.py     # read-only, against the live database
    fetch 55 programs: 0.69s,  queries so far=4
    serialize 12 programs: 9.42s, queries=156  -> 13.00 queries/item

Cause: ``serializers.provenance()`` calls ``policy.evaluate_record()`` for *every* record in a
list response, and that call re-read the whole conflict register each time. ``conflicts_in()``
already documented the intended behaviour - "one query per retrieval or page request, not one per
record" - and ``evaluate_record`` already accepts a precomputed ``conflicts`` set; the fast path
was simply never taken.

Fix: memoise the register on the session (``Session.info``) and drop it on commit or rollback.
That is correctness by transaction semantics rather than by a TTL: the register cannot change
inside a transaction, and any operation that could change it ends the transaction.

Same measurement after the fix:

    serialize 12 programs: 0.68s, queries=6  -> 0.50 queries/item

These tests lock in both halves - the speed (query count, not wall time, so they are not flaky)
and the correctness (a conflict registered in the same session must be visible immediately after
the commit, and a resolved one must stop withholding).
"""
from __future__ import annotations

from datetime import datetime, timezone

import pytest
from app.core import verification_policy as policy
from app.models.crm import DataVerification
from app.models.education import Program
from sqlalchemy import event


# ---------------------------------------------------------------- query counting
class _Counter:
    def __init__(self):
        self.n = 0

    def __call__(self, conn, cursor, statement, parameters, context, executemany):
        self.n += 1


@pytest.fixture
def count_queries(db):
    counter = _Counter()
    engine = db.get_bind()
    event.listen(engine, "before_cursor_execute", counter)
    try:
        yield counter
    finally:
        event.remove(engine, "before_cursor_execute", counter)


# ------------------------------------------------------------------ performance
def test_the_conflict_register_is_read_once_per_transaction(db, count_queries):
    """Twenty policy calls in one transaction must not mean twenty register reads."""
    db.rollback()                      # start from a clean transaction
    policy.conflicts_in(db)
    baseline = count_queries.n
    for _ in range(20):
        policy.conflicts_in(db)
    assert count_queries.n == baseline, (
        "conflicts_in re-read the register; the per-transaction cache is not in effect"
    )


def test_serialising_a_page_does_not_scale_queries_with_page_size(db, count_queries):
    """The regression that made /programs take 31 s: 13 queries per programme.

    Asserting the *query count* rather than the wall clock keeps the test deterministic. Before
    the fix a 12-programme page needed 156 queries; the budget here is deliberately loose (it is
    a guard against the per-record pattern, not a benchmark) but far below that.
    """
    from app.api import serializers as S
    from app.models.education import University
    from sqlalchemy import select
    from sqlalchemy.orm import selectinload

    db.rollback()
    rows = list(db.execute(
        select(Program).where(Program.is_published.is_(True)).limit(12)
        .options(selectinload(Program.university).selectinload(University.country),
                 selectinload(Program.intakes), selectinload(Program.requirement))
    ).scalars().unique())
    assert rows, "the fixture database needs at least one published programme"

    policy.conflicts_in(db)            # the page request always reads it once
    before = count_queries.n
    for program in rows:
        S.program(program)
    per_item = (count_queries.n - before) / len(rows)
    assert per_item < 2, f"{per_item:.2f} queries per programme - the per-record pattern is back"


# ------------------------------------------------------------------ correctness
def _make_conflict(db, entity_type: str, entity_id: int) -> DataVerification:
    row = DataVerification(
        entity_type=entity_type, entity_id=entity_id, field_name="tuition_annual",
        field_value="rst-c65-conflict", source_url="https://example.edu/tuition",
        source_type="TIER_1_OFFICIAL_UNIVERSITY",
        retrieved_at=datetime.now(timezone.utc).replace(tzinfo=None),
        status="CONFLICTING",
    )
    db.add(row)
    return row


def test_a_conflict_committed_in_the_same_session_is_seen_immediately(db):
    """The cache must die with the transaction, not with the process.

    A reviewer settling a conflict, or an importer raising one, commits; the very next read in
    the same session has to reflect it. This is the failure a TTL would have produced.
    """
    db.rollback()
    target = _conflict_free_program(db)
    if target is None:
        pytest.skip("no conflict-free programme in the fixture database")

    assert ("program", int(target)) not in policy.conflicts_in(db)
    row = _make_conflict(db, "program", int(target))
    try:
        db.commit()                    # <-- invalidates the cached register
        assert ("program", int(target)) in policy.conflicts_in(db), (
            "a conflict raised in this session was invisible after its own commit"
        )
    finally:
        db.rollback()
        db.delete(row)
        db.commit()
    assert ("program", int(target)) not in policy.conflicts_in(db), (
        "a resolved conflict must stop withholding the record"
    )


def test_a_withheld_programme_is_still_withheld_for_the_serialiser(db):
    """End-to-end: the cache must not turn into a way for provenance to say 'verified'."""
    from app.api import serializers as S
    from app.models.education import University
    from sqlalchemy import select
    from sqlalchemy.orm import selectinload

    db.rollback()
    known = policy.conflicts_in(db)
    program = next(
        (p for p in db.execute(
            select(Program).where(Program.is_published.is_(True)).limit(40)
            .options(selectinload(Program.university).selectinload(University.country),
                     selectinload(Program.intakes), selectinload(Program.requirement))
        ).scalars().unique()
         if ("program", p.id) not in known),
        None)
    if program is None:
        pytest.skip("every programme in the fixture database already has a conflict")

    clean = S.program(program)["provenance"]
    row = _make_conflict(db, "program", program.id)
    try:
        db.commit()
        marked = S.program(program)["provenance"]
        assert marked != clean, "provenance ignored a conflict raised in the same session"
        assert marked.get("usable") is False or marked.get("verified") is False, marked
    finally:
        db.rollback()
        db.delete(row)
        db.commit()


def _conflict_free_program(db):
    """A published programme the conflict register does not already mention.

    The fixture database is seeded with conflicts, so a test that assumes a clean register is
    testing the fixture rather than the cache.
    """
    from sqlalchemy import select

    known = policy.conflicts_in(db)
    for pid in db.execute(
            select(Program.id).where(Program.is_published.is_(True)).limit(200)).scalars():
        if ("program", int(pid)) not in known:
            return int(pid)
    return None
