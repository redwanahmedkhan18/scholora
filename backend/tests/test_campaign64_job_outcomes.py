"""Campaign 64 — a job that ran and did nothing must say so.

After the scheduler was activated, four of the eight jobs left no database trace: they ran, found
nothing to do, and returned. ``verification_sweep`` (no row was past its review date),
``process_pending_deletions`` (empty outbox), ``deadline_reminders`` (no cycles) and
``data_quality_digest`` (no new notification). Nothing recorded that they had executed, so "ran and
correctly did nothing" and "silently stopped running months ago" produced the same evidence: none.

The distinction is the whole point of monitoring a scheduler. These tests pin it:

* ``job_outcome`` classifies a result as ``completed`` or ``no_work`` - both mean *it ran*;
* ``run_job_logged`` emits exactly one line per execution carrying the outcome and duration, and
  a failure is recorded as ``outcome=failed`` without stopping the loop;
* nothing from a job result is echoed into the log beyond counts and short scalars.
"""
from __future__ import annotations

import logging

import pytest
from app.services import tasks


# ------------------------------------------------------------------- classification
@pytest.mark.parametrize("result,expected", [
    ({"job": "x", "updated": 3}, "completed"),
    ({"job": "x", "updated": 0}, "no_work"),
    ({"job": "x", "total": 0, "excluded": 0}, "no_work"),
    ({"job": "x", "conflicts": 1}, "completed"),
    ({"job": "x", "flipped": 2}, "completed"),
    ({"job": "x", "items": [1, 2]}, "completed"),
    ({"job": "x", "items": []}, "no_work"),
    ({"job": "x"}, "no_work"),
    ({"job": "x", "note": "nothing due"}, "no_work"),
    ({"job": "x", "ok": True}, "no_work"),          # a bool is not a work count
])
def test_outcomes_separate_work_from_no_work(result, expected):
    assert tasks.job_outcome(result) == expected


def test_a_non_dict_result_counts_as_completed():
    assert tasks.job_outcome(None) == "completed"
    assert tasks.job_outcome({"unexpected": "shape"}) == "no_work"


# ------------------------------------------------------------------- logging
def test_a_successful_noop_run_is_logged_as_evidence(monkeypatch, caplog):
    """The regression: a no-op left no trace at all."""
    monkeypatch.setitem(tasks.JOBS, "process_pending_deletions", lambda: {"job": "p", "drained": 0})
    with caplog.at_level(logging.INFO, logger=tasks.log.name):
        tasks.run_job_logged("process_pending_deletions")
    line = next(r.getMessage() for r in caplog.records if "scheduler job=" in r.getMessage())
    assert "job=process_pending_deletions" in line
    assert "outcome=no_work" in line
    assert "duration_ms=" in line


def test_a_run_that_did_work_is_logged_as_completed(monkeypatch, caplog):
    monkeypatch.setitem(tasks.JOBS, "campaign_metrics", lambda: {"job": "c", "updated": 4})
    with caplog.at_level(logging.INFO, logger=tasks.log.name):
        tasks.run_job_logged("campaign_metrics")
    line = next(r.getMessage() for r in caplog.records if "scheduler job=" in r.getMessage())
    assert "outcome=completed" in line and "updated=4" in line


def test_a_failing_job_is_recorded_and_does_not_escape(monkeypatch, caplog):
    def boom():
        raise RuntimeError("provider down")

    monkeypatch.setitem(tasks.JOBS, "reindex_knowledge", boom)
    with caplog.at_level(logging.ERROR, logger=tasks.log.name):
        tasks.run_job_logged("reindex_knowledge")      # must not raise into the scheduler loop
    line = next(r.getMessage() for r in caplog.records if "scheduler job=" in r.getMessage())
    assert "outcome=failed" in line


def test_the_log_line_does_not_echo_record_contents(monkeypatch, caplog):
    """A job may return record text; a log is not the place for it."""
    long_text = "x" * 5000
    monkeypatch.setitem(tasks.JOBS, "reindex_knowledge",
                        lambda: {"job": "r", "total": 2, "sample": long_text,
                                 "keys": ["a", "b"]})
    with caplog.at_level(logging.INFO, logger=tasks.log.name):
        tasks.run_job_logged("reindex_knowledge")
    line = next(r.getMessage() for r in caplog.records if "scheduler job=" in r.getMessage())
    assert long_text not in line
    assert "xxxx" not in line, "record text must never reach the log"
    assert len(line) < 400
    assert "sample[5000 chars]" in line and "keys[2]" in line


# ------------------------------------------------------------------- coverage
def test_every_scheduled_job_can_be_run_through_the_logged_path():
    """The scheduler calls run_job_logged for each name in SCHEDULE, so each must be a real job."""
    assert set(tasks.SCHEDULE) == set(tasks.JOBS)
    for name in tasks.SCHEDULE:
        assert callable(tasks.JOBS[name])
