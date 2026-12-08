"""Authenticated external scheduling (Campaign 77).

**Why this exists.** Render's Free plan sleeps a web service after inactivity, so a scheduled
maintenance job that lives inside the web process may simply not run for hours. The dependable,
zero-cost answer is to let an *outside* caller (Google Apps Script, on a time-driven trigger) wake
the service and ask it to do the work it has due. That caller is another machine on the internet, so
it needs a real service-to-service authentication scheme - not a static token in a header, which is
replayable for ever once it leaks.

**The scheme.** Each request carries three headers and a JSON body:

* ``X-Scholara-Timestamp`` - Unix seconds, refused if more than ``automation_hmac_skew_seconds``
  from server time (a captured request is useless a few minutes later);
* ``X-Scholara-Request-Id``  - a caller-generated id, used both as the HMAC nonce and as the primary
  key of ``automation_runs`` so a retried delivery is idempotent rather than a second execution;
* ``X-Scholara-Signature``   - hex HMAC-SHA256 over ``f"{timestamp}.{request_id}.{raw_body}"``.

The comparison is constant-time. The secret is never logged, echoed or returned. The endpoint runs
only an explicit allowlist of maintenance jobs (``SAFE_TASKS``); it cannot run arbitrary code or SQL,
and - by construction - it never approves evidence or edits a human decision, because no job in the
allowlist can.

**What it does not promise.** It does not, and cannot, guarantee Supabase Free will never pause the
project. It drives genuine, useful work so that real database activity happens on a schedule; if the
project *is* paused, the endpoint fails and the caller alerts the owner rather than pretending.
"""
from __future__ import annotations

import hashlib
import hmac
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.crm import AutomationRun

SOURCE = "GOOGLE_APPS_SCRIPT"

#: The only jobs the external scheduler may run. Deliberately a subset of ``tasks.JOBS``: these are
#: the read-mostly maintenance passes that keep the catalogue honest and the project active. None of
#: them can promote a claim, approve evidence or overwrite a reviewer's decision - that is a property
#: of the jobs themselves (see ``app.services.tasks``), and selecting them here keeps the surface
#: small enough to audit at a glance.
SAFE_TASKS = (
    "check_source_links",
    "monitor_admissions_sources",
    "reindex_knowledge",
    "process_pending_deletions",
    "campaign_metrics",
    "data_quality_digest",
)

#: A run may not exceed this many seconds of wall work. Google Apps Script executions are themselves
#: time-limited, so the endpoint must return well inside that budget and let any remaining work wait
#: for the next scheduled pass rather than being cut off mid-write.
MAX_RUN_SECONDS = 240

#: Cap on tasks per request, so one call cannot be turned into a long batch.
MAX_TASKS_PER_CALL = 6


class AutomationError(Exception):
    """A refused or failed automation request. ``category`` is a short, groupable label."""

    def __init__(self, message: str, *, category: str, http_status: int = 403) -> None:
        super().__init__(message)
        self.category = category
        self.http_status = http_status


class _ReplayClock:
    """Kept only so tests can pin "now"; in production the wall clock is used."""

    now: Optional[float] = None


_clock = _ReplayClock()


def _now() -> float:
    return _clock.now if _clock.now is not None else time.time()


def sign(secret: str, timestamp: str, request_id: str, body: bytes) -> str:
    """The signature both sides compute. Exposed so the Apps Script doc and tests agree exactly."""
    message = f"{timestamp}.{request_id}.".encode("utf-8") + body
    return hmac.new(secret.encode("utf-8"), message, hashlib.sha256).hexdigest()


def verify_signature(*, secret: str, timestamp: str, request_id: str, body: bytes,
                     signature: str, skew_seconds: int = 300) -> None:
    """Raise `AutomationError` unless the request is authentic, fresh and well-formed.

    Order matters: an unset secret fails closed first (nothing is trusted when there is no key), then
    shape, then freshness, then the signature itself. Freshness is checked before the HMAC so a
    trivially malformed or ancient request is rejected without doing any HMAC work.
    """
    if not (secret or "").strip():
        # No secret configured: refuse rather than accept unsigned traffic. A missing key must never
        # be the same string as a missing signature.
        raise AutomationError("automation is not configured", category="SECRET_MISSING",
                              http_status=503)
    if not (timestamp or "").strip() or not (request_id or "").strip() or not (signature or "").strip():
        raise AutomationError("missing signature headers", category="MALFORMED")
    try:
        sent = int(timestamp)
    except (TypeError, ValueError):
        raise AutomationError("bad timestamp", category="MALFORMED") from None

    drift = abs(_now() - sent)
    if drift > max(1, int(skew_seconds)):
        raise AutomationError("timestamp outside the allowed window", category="STALE_TIMESTAMP")

    if len(request_id) < 8 or len(request_id) > 120:
        raise AutomationError("bad request id", category="MALFORMED")

    expected = sign(secret, timestamp, request_id, body)
    if not hmac.compare_digest(expected, signature.strip().lower()):
        raise AutomationError("bad signature", category="BAD_SIGNATURE")


def _recent_runs(db: Session, *, window_seconds: int = 60) -> int:
    since = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(seconds=window_seconds)
    return int(db.execute(
        select(func.count()).select_from(AutomationRun)
        .where(AutomationRun.created_at >= since)).scalar() or 0)


def validate_tasks(tasks: List[str]) -> List[str]:
    """The requested tasks, refusing anything outside the allowlist by name.

    An unknown name is refused rather than ignored: silently dropping "everything" would let a caller
    believe work ran that did not.
    """
    cleaned: List[str] = []
    for raw in tasks:
        name = str(raw or "").strip()
        if not name:
            continue
        if name not in SAFE_TASKS:
            raise AutomationError(f"task not permitted: {name}", category="TASK_NOT_ALLOWED",
                                  http_status=400)
        if name not in cleaned:
            cleaned.append(name)
    if not cleaned:
        raise AutomationError("no tasks requested", category="NO_TASKS", http_status=400)
    if len(cleaned) > MAX_TASKS_PER_CALL:
        raise AutomationError("too many tasks", category="TOO_MANY_TASKS", http_status=400)
    return cleaned


def existing_run(db: Session, execution_id: str) -> Optional[AutomationRun]:
    return db.execute(
        select(AutomationRun).where(AutomationRun.execution_id == execution_id)
    ).scalars().first()


def _result_of(row: AutomationRun) -> Dict[str, Any]:
    return {
        "execution_id": row.execution_id,
        "status": row.status,
        "tasks": [t for t in (row.tasks or "").split(",") if t],
        "duration_ms": row.duration_ms,
        "error_category": row.error_category,
        "diagnostic": row.diagnostic or {},
        "started_at": row.started_at.isoformat() + "Z" if row.started_at else None,
        "completed_at": row.completed_at.isoformat() + "Z" if row.completed_at else None,
        "idempotent": True,
    }


def run(db: Session, *, execution_id: str, tasks: List[str],
        jobs: Dict[str, Any], max_seconds: int = MAX_RUN_SECONDS) -> Dict[str, Any]:
    """Execute the allowlisted tasks once, recording the run. Idempotent on ``execution_id``.

    A retried delivery (same request id) returns the original run's result and does nothing. The row
    is inserted *before* the work begins, so a crash mid-run still leaves a visible FAILED record
    rather than an error that disappears.
    """
    approved = validate_tasks(tasks)

    prior = existing_run(db, execution_id)
    if prior is not None:
        return _result_of(prior)

    if _recent_runs(db) >= 12:
        # A crude but effective burst guard independent of any per-client limiter: even a caller that
        # holds the secret cannot turn the endpoint into a load generator.
        raise AutomationError("too many automation runs in the last minute", category="RATE_LIMITED",
                              http_status=429)

    row = AutomationRun(execution_id=execution_id, source=SOURCE, tasks=",".join(approved),
                        status="RUNNING", started_at=datetime.now(timezone.utc).replace(tzinfo=None))
    db.add(row)
    try:
        db.commit()
    except IntegrityError:
        # A concurrent request with the same id won the insert; return its result, run nothing.
        db.rollback()
        concurrent = existing_run(db, execution_id)
        if concurrent is not None:
            return _result_of(concurrent)
        raise

    started = _now()
    results: Dict[str, Any] = {}
    failures: List[str] = []
    for name in approved:
        if _now() - started > max_seconds:
            results[name] = {"status": "DEFERRED",
                             "note": "time budget exhausted; the next pass will do this"}
            continue
        try:
            results[name] = jobs[name]()
        except Exception as exc:                     # noqa: BLE001 - reported, never swallowed
            results[name] = {"status": "ERROR", "error": type(exc).__name__}
            failures.append(name)

    elapsed_ms = int((_now() - started) * 1000)
    if failures and len(failures) == len(approved):
        status, category = "FAILED", "JOB_FAILED"
    elif failures:
        status, category = "PARTIAL", "JOB_FAILED"
    else:
        status, category = "OK", None

    row.status = status
    row.error_category = category
    row.duration_ms = elapsed_ms
    row.completed_at = datetime.now(timezone.utc).replace(tzinfo=None)
    row.diagnostic = results
    db.commit()

    return {
        "execution_id": execution_id,
        "status": status,
        "tasks": approved,
        "duration_ms": elapsed_ms,
        "error_category": category,
        "diagnostic": results,
        "started_at": row.started_at.isoformat() + "Z" if row.started_at else None,
        "completed_at": row.completed_at.isoformat() + "Z" if row.completed_at else None,
        "idempotent": False,
    }


def last_success(db: Session) -> Optional[Dict[str, Any]]:
    """The most recent OK run, for the owner dashboard ("when did automation last work?")."""
    row = db.execute(
        select(AutomationRun).where(AutomationRun.status == "OK")
        .order_by(AutomationRun.completed_at.desc())).scalars().first()
    if row is None:
        return None
    return {"execution_id": row.execution_id, "completed_at":
            row.completed_at.isoformat() + "Z" if row.completed_at else None}


__all__ = ["SAFE_TASKS", "MAX_RUN_SECONDS", "MAX_TASKS_PER_CALL", "AutomationError", "sign",
           "verify_signature", "validate_tasks", "run", "existing_run", "last_success", "SOURCE",
           "_clock"]
