"""Operational self-checks for the assistant: schema drift, corpus readiness, policy.

Two questions are answered here, and they are different:

* **Is the database the code expects?** A tracked demo database, or a production database that
  has not had the latest migration applied, is missing tables and columns. Without a check that
  shows up as a 500 from ``/assistant/ask`` with no useful explanation.
* **Can the assistant actually answer?** A corpus of 117 chunks, none of which is verified, is
  *ready to serve nothing* - which is a different state from "broken" and must be reported as
  such rather than papered over.

Nothing returned from here includes credentials, connection strings, student records or
question text. Schema *names* are returned only to staff; the public endpoint reports counts.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any, Dict, List

from sqlalchemy import func, inspect, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.core import verification_policy as policy
from app.models.crm import KnowledgeChunk
from app.models.education import Country, Program, Scholarship, University

log = logging.getLogger(__name__)


def schema_drift(db: Session) -> Dict[str, Any]:
    """Tables and columns the ORM expects but the live database does not have.

    Only *missing* things are reported. A database carrying extra columns (a pgvector column the
    model does not map, an older feature's leftovers) is not a problem, so it is ignored.
    """
    from app.core.database import Base

    result: Dict[str, Any] = {
        "checked_at": datetime.now(timezone.utc).isoformat(),
        "missing_tables": [],
        "missing_columns": [],
        "error": None,
    }
    try:
        inspector = inspect(db.get_bind())
        present = set(inspector.get_table_names())
        for table in Base.metadata.sorted_tables:
            if table.name not in present:
                result["missing_tables"].append(table.name)
                continue
            columns = {c["name"] for c in inspector.get_columns(table.name)}
            for column in table.columns:
                if column.name not in columns:
                    result["missing_columns"].append(f"{table.name}.{column.name}")
    except SQLAlchemyError as exc:  # pragma: no cover - database unreachable
        result["error"] = type(exc).__name__
    drift = bool(result["missing_tables"] or result["missing_columns"] or result["error"])
    result["detected"] = drift
    result["missing_table_count"] = len(result["missing_tables"])
    result["missing_column_count"] = len(result["missing_columns"])
    return result


#: The tables and columns the application cannot serve without.
#:
#: Deliberately explicit rather than "every mapped column". The readiness probe is a public,
#: unauthenticated endpoint hit by liveness probes, and a contract that mirrors the ORM
#: automatically would turn every new nullable column into a readiness event - and a schema
#: *widening* is not an outage. These are the objects the catalogue, portal, review and assistant
#: paths actually query: on 2026-11-29 a production database that had never had the destination
#: migration applied kept answering `ready: true` while `/api/v1/sitemap-data` returned 503,
#: because readiness only asked whether the database answered, never what was in it.
REQUIRED_SCHEMA: Dict[str, tuple[str, ...]] = {
    # ---- catalogue the public site is built from -------------------------------
    "countries": ("id", "slug", "name", "iso2", "iso_code", "kind", "parent_country_id",
                  "is_study_destination", "status", "is_featured", "priority"),
    "universities": ("id", "slug", "country_id", "region_id", "is_published"),
    "programs": ("id", "slug", "university_id", "is_published", "confidence"),
    "scholarships": ("id", "slug", "country_id", "is_published"),
    "professors": ("id", "slug"),
    "faculties": ("id", "slug"),
    "services": ("id", "slug"),
    "success_stories": ("id", "slug", "is_published"),
    "events": ("id", "slug"),
    "blog_posts": ("id", "slug", "is_published"),
    "site_settings": ("id", "site_url"),
    # ---- trust, review and erasure ---------------------------------------------
    "data_verifications": ("id", "entity_type", "entity_id", "field_name", "status"),
    "catalogue_changes": ("id", "entity_type", "entity_id", "field_name", "version"),
    "pending_object_deletions": ("id",),
    "appointments": ("id", "consent_contact"),
    "event_registrations": ("id", "consent_contact"),
    "knowledge_chunks": ("id", "provenance"),
    # ---- assistant --------------------------------------------------------------
    "assistant_sessions": ("id", "context_json"),
    "assistant_conversations": ("id", "session_ref_id"),
}

#: How long a required-schema answer is trusted. The probe runs on every liveness request; an
#: inspector round trip each time is waste, and the underlying facts change only when someone
#: migrates the database. A stale answer can only outlive a repair by this long.
REQUIRED_SCHEMA_TTL_SECONDS = 60.0

_required_cache: Dict[str, Any] = {"expires_at": 0.0, "result": None}


def reset_required_schema_cache() -> None:
    """Forget the cached answer. Tests and the migration runbook use this."""
    _required_cache["expires_at"] = 0.0
    _required_cache["result"] = None


def required_schema_drift(db: Session, *, use_cache: bool = True) -> Dict[str, Any]:
    """Whether the objects in :data:`REQUIRED_SCHEMA` are present, cached briefly.

    Four outcomes, and readiness treats the first two alike while telling them apart:

    * everything present -> ``ok``;
    * a required table or column is missing -> not ok, with the names;
    * the database cannot be inspected -> not ok, with the exception *class* only;
    * never raises: readiness must answer, not 500.

    Only names are returned. No value, credential or connection string is read, and nothing
    here writes to the database.
    """
    import time as _time

    if use_cache:
        cached = _required_cache["result"]
        if cached is not None and _time.monotonic() < _required_cache["expires_at"]:
            return dict(cached)

    result: Dict[str, Any] = {
        "ok": False,
        "missing_tables": [],
        "missing_columns": [],
        "error": None,
        "checked_at": datetime.now(timezone.utc).isoformat(),
    }
    try:
        inspector = inspect(db.get_bind())
        present = set(inspector.get_table_names())
        for table, columns in REQUIRED_SCHEMA.items():
            if table not in present:
                result["missing_tables"].append(table)
                continue
            have = {c["name"] for c in inspector.get_columns(table)}
            for column in columns:
                if column not in have:
                    result["missing_columns"].append(f"{table}.{column}")
        result["ok"] = not (result["missing_tables"] or result["missing_columns"])
    except SQLAlchemyError as exc:
        result["error"] = type(exc).__name__
    except Exception as exc:  # noqa: BLE001 - readiness must not 500 on a driver surprise
        result["error"] = type(exc).__name__

    if not result["ok"]:
        log.warning(
            "required schema is not present: %d table(s), %d column(s) missing%s. "
            "Run `alembic upgrade head`; until then readiness reports not-ready.",
            len(result["missing_tables"]), len(result["missing_columns"]),
            (" - " + ", ".join((result["missing_tables"] + result["missing_columns"])[:12]))
            if (result["missing_tables"] or result["missing_columns"]) else
            (" (inspection failed: " + str(result["error"]) + ")"),
        )

    if use_cache:
        _required_cache["result"] = dict(result)
        _required_cache["expires_at"] = _time.monotonic() + REQUIRED_SCHEMA_TTL_SECONDS
    return result


def corpus_status(db: Session) -> Dict[str, Any]:
    """How much of the corpus can actually be quoted today."""
    status: Dict[str, Any] = {
        "chunks_total": 0, "chunks_verified": 0, "chunks_demo": 0,
        "by_confidence": {}, "latest_verification": None,
        "corpus_ready": False, "reason": "empty",
    }
    try:
        rows = db.execute(
            select(KnowledgeChunk.confidence, KnowledgeChunk.provenance, func.count())
            .group_by(KnowledgeChunk.confidence, KnowledgeChunk.provenance)
        ).all()
        by_confidence: Dict[str, int] = {}
        for confidence, provenance, count in rows:
            key = (confidence or "UNKNOWN").upper()
            by_confidence[key] = by_confidence.get(key, 0) + int(count)
            status["chunks_total"] += int(count)
            if (provenance or "").upper() == "DEMO":
                status["chunks_demo"] += int(count)
        status["by_confidence"] = by_confidence

        verified = list(db.execute(
            select(KnowledgeChunk).where(func.upper(KnowledgeChunk.confidence) == "VERIFIED")
        ).scalars())
        conflicts = policy.conflicts_in(db)
        usable = [c for c in verified
                  if policy.evaluate_record(db, c, entity_type=c.entity_type,
                                            conflicts=conflicts).usable]
        status["chunks_verified"] = len(usable)
        stamps = [c.verified_at for c in usable if c.verified_at]
        if stamps:
            status["latest_verification"] = max(stamps).isoformat()
    except SQLAlchemyError as exc:  # pragma: no cover
        status["reason"] = f"error:{type(exc).__name__}"
        return status

    if status["chunks_total"] == 0:
        status["reason"] = "empty"
    elif status["chunks_verified"] == 0:
        status["reason"] = "no_verified_records"
    else:
        status["corpus_ready"] = True
        status["reason"] = "ready"
    return status


def record_counts(db: Session) -> Dict[str, int]:
    """Catalogue size, and how much of it is quotable. Counts only - never contents."""
    counts: Dict[str, int] = {}
    try:
        counts["destinations"] = int(db.scalar(
            select(func.count()).select_from(Country).where(Country.is_study_destination.is_(True))
        ) or 0)
        counts["universities"] = int(db.scalar(select(func.count()).select_from(University)) or 0)
        counts["programs"] = int(db.scalar(select(func.count()).select_from(Program)) or 0)
        counts["scholarships"] = int(db.scalar(select(func.count()).select_from(Scholarship)) or 0)
    except SQLAlchemyError:
        pass
    return counts


def assistant_health(db: Session) -> Dict[str, Any]:
    """The public health payload. Safe to return to the widget: counts and versions only."""
    drift = schema_drift(db)
    corpus = corpus_status(db)
    return {
        "status": "ok" if not drift["detected"] else "degraded",
        "database": {
            "schema_drift": drift["detected"],
            "missing_tables": drift["missing_table_count"],
            "missing_columns": drift["missing_column_count"],
        },
        "corpus": corpus,
        "catalogue": record_counts(db),
        "policy": policy.deployment_summary(),
        "gate": {"domain_gate_enabled": None},   # filled in by the router
        "checked_at": drift["checked_at"],
    }


def log_schema_drift(db: Session) -> List[str]:
    """Startup diagnostic: say plainly what is missing, without failing the boot.

    A missing column is an operational fact, not a reason to refuse to start - the assistant has
    a degraded mode that reports it honestly, and the rest of the site does not depend on it.
    """
    drift = schema_drift(db)
    if drift["error"]:
        log.warning("assistant: schema inspection failed (%s)", drift["error"])
        return []
    if not drift["detected"]:
        log.info("assistant: database schema matches the models")
        return []
    missing = list(drift["missing_tables"]) + list(drift["missing_columns"])
    log.warning(
        "assistant: database schema is behind the code - %d table(s) and %d column(s) missing: %s. "
        "Run `alembic upgrade head`; until then the assistant answers in degraded mode.",
        drift["missing_table_count"], drift["missing_column_count"], ", ".join(missing[:12]),
    )
    return missing
