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

from sqlalchemy import func, inspect, select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.core import verification_policy as policy
from app.models.crm import KnowledgeChunk
from app.models.education import Country, Program, Scholarship, University

log = logging.getLogger(__name__)


#: How long a single readiness probe statement may run before PostgreSQL cancels it.
#:
#: Readiness is called by a platform probe with its own timeout. Without a server-side bound, a
#: database that accepts the connection but stalls (a lock, a saturated pooler) makes the probe
#: hang until the *client* gives up - and a health check that never answers is indistinguishable,
#: from the platform's side, from a dead process. Bounded means "answers not_ready", which is the
#: honest answer and the one the deployment logic can act on.
PROBE_STATEMENT_TIMEOUT_MS = 5000


def bound_probe(db: Session, *, timeout_ms: int = PROBE_STATEMENT_TIMEOUT_MS) -> None:
    """Ask the server to cancel this probe's statements after ``timeout_ms``. Never raises.

    PostgreSQL only (the setting does not exist elsewhere), and deliberately best-effort: a
    database that refuses ``SET LOCAL`` is not a readiness failure by itself, so the probe goes on
    with whatever timeouts the connection already has.
    """
    try:
        if db.get_bind().dialect.name != "postgresql":
            return
        from sqlalchemy import text as _text

        db.execute(_text(f"SET LOCAL statement_timeout = {int(timeout_ms)}"))
    except Exception:  # noqa: BLE001 - a probe must not fail because it could not set a limit
        return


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
    # ---- Campaign 24/27 evidence tables -------------------------------------------
    # These arrived after the readiness guard was written. Their absence is exactly the
    # 2026-12-01 incident: the release read `admission_constraints` on every university page
    # while readiness kept answering "ready" because the guard never asked about it.
    "admission_cycles": ("id", "verification_id", "entity_type", "entity_id", "lifecycle", "status"),
    "source_snapshots": ("id", "source_url", "entity_type", "entity_id", "content_hash"),
    "monitor_jobs": ("id", "status"),
    "university_aliases": ("id", "university_id", "name_normalized"),
    "admission_constraints": ("id", "verification_id", "entity_type", "entity_id",
                              "constraint_kind"),
    # ---- Campaign 75: persisted eligibility assessments ---------------------------
    # The release reads these on the assessment routes. The 2026-12-01 incident was a release
    # reading a table the readiness guard had never heard of, so a table added by code is added
    # here in the same commit as the migration that creates it.
    "eligibility_assessments": ("id", "public_token", "program_id", "verdict",
                               "evidence_fingerprint", "computed_at"),
    "eligibility_assessment_items": ("id", "assessment_id", "dimension_key", "evidence_status",
                                    "outcome"),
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
        bound_probe(db)
        conn = db.get_bind()
        dialect = getattr(getattr(conn, "dialect", None), "name", "")
        inspector = inspect(conn)
        present = set(inspector.get_table_names())

        # On PostgreSQL (production) reading one table's columns is a round trip to the remote
        # pooler; doing that per required table is ~28 round trips and dominated the readiness
        # schema check (~2 s here, ~20 s on a cold pool). Fetch every required table's columns in
        # a single query instead. The table-presence set still comes from the inspector so the
        # two outcomes (missing table vs missing column) stay exactly as before. SQLite and any
        # other dialect keep the portable inspector loop: only PostgreSQL gets the batch query.
        have_by_table: Dict[str, set] = {}
        if dialect == "postgresql":
            wanted = [t for t in REQUIRED_SCHEMA if t in present]
            if wanted:
                schema = getattr(inspector, "default_schema_name", None) or "public"
                rows = db.execute(
                    text("SELECT table_name, column_name FROM information_schema.columns "
                         "WHERE table_schema = :schema AND table_name = ANY(:names)"),
                    {"schema": schema, "names": wanted},
                ).all()
                for tname, cname in rows:
                    have_by_table.setdefault(tname, set()).add(cname)

        for table, columns in REQUIRED_SCHEMA.items():
            if table not in present:
                result["missing_tables"].append(table)
                continue
            if dialect == "postgresql":
                have = have_by_table.get(table, set())
            else:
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


#: The Alembic head this release's code was written against, used when the migration scripts
#: cannot be read (a slimmed image, a relocated checkout).
#:
#: Present schema is necessary but not sufficient: a database can hold every required column and
#: still be one release behind in behaviour (a lifecycle column that the code now writes, a
#: constraint table the new query expects). Readiness therefore also compares the recorded
#: migration revision, and refuses to report ready when it is not this exact value.
#:
#: It is a *fallback*, not the primary answer: see :func:`expected_heads`. Pinning readiness to a
#: literal here would make every subsequent migration report a false "not ready" until somebody
#: remembered to edit this line - and a readiness signal that lies in the other direction is no
#: better than the one this campaign set out to fix.
FALLBACK_ALEMBIC_HEAD = "e7f8a9b0c1d2"

_heads_cache: Dict[str, Any] = {"heads": None, "source": ""}


def expected_heads() -> Dict[str, Any]:
    """The Alembic head revision(s) this checkout's migrations produce.

    Read from the revision files themselves, once per process. A database is ready only when it
    records *every* one of these revisions (normally exactly one). Never raises: if the scripts
    are unavailable the compiled-in fallback is used, and the source is reported so an operator
    can tell which answer they got.
    """
    if _heads_cache["heads"] is not None:
        return dict(_heads_cache)
    heads: tuple[str, ...] = (FALLBACK_ALEMBIC_HEAD,)
    source = "fallback"
    try:
        from pathlib import Path

        from alembic.config import Config
        from alembic.script import ScriptDirectory

        root = Path(__file__).resolve().parents[2]
        ini = root / "alembic.ini"
        if ini.exists():
            script = ScriptDirectory.from_config(Config(str(ini)))
            found = tuple(sorted(script.get_heads()))
            if found:
                heads, source = found, "scripts"
    except Exception:  # noqa: BLE001 - readiness must degrade, not 500
        heads, source = (FALLBACK_ALEMBIC_HEAD,), "fallback"
    _heads_cache.update({"heads": heads, "source": source})
    return dict(_heads_cache)


def reset_expected_heads_cache() -> None:
    """Forget the cached head set. Tests use this after pretending the scripts changed."""
    _heads_cache["heads"] = None
    _heads_cache["source"] = ""


def migration_status(db: Session, *, use_cache: bool = True) -> Dict[str, Any]:
    """Whether the database records the release's Alembic revision.

    Outcomes: ``current`` (ok), ``mismatch`` (a different revision), ``missing`` (no recorded
    revision), ``unavailable`` (the metadata could not be read). Never raises; returns a code
    only - no SQL, no URL, no row contents.
    """
    import time as _time

    if use_cache:
        cached = _migration_cache["result"]
        if cached is not None and _time.monotonic() < _migration_cache["expires_at"]:
            return dict(cached)

    expected = expected_heads()
    result: Dict[str, Any] = {
        "ok": False,
        "current": None,
        "expected": list(expected["heads"]),
        "expected_source": expected["source"],
        "state": "unknown",
        "error": None,
    }
    try:
        from sqlalchemy import text as _text

        bound_probe(db)
        # A multi-head database records one row per head; readiness needs the whole set, not the
        # first row. ``LIMIT 1`` here would call a two-head database "current" by accident.
        statement = _text("SELECT version_num FROM alembic_version")
        recorded = {str(v) for v in (db.execute(statement).scalars().all() or []) if v}
        result["current"] = sorted(recorded)
        if not recorded:
            result["state"] = "missing"
            result["error"] = "MigrationMissing"
        elif recorded == set(expected["heads"]):
            result["state"] = "current"
            result["ok"] = True
        else:
            result["state"] = "mismatch"
            result["error"] = "MigrationState"
    except SQLAlchemyError as exc:
        result["state"] = "unavailable"
        result["error"] = type(exc).__name__
    except Exception as exc:  # noqa: BLE001 - readiness must not 500 on a driver surprise
        result["state"] = "unavailable"
        result["error"] = type(exc).__name__

    if not result["ok"]:
        log.warning(
            "database migration revision is %s (state=%s, expected=%s). Readiness reports "
            "not-ready until `alembic upgrade head` matches the release.",
            result["error"], result["state"], ",".join(result["expected"]),
        )

    if use_cache:
        _migration_cache["result"] = dict(result)
        _migration_cache["expires_at"] = _time.monotonic() + REQUIRED_SCHEMA_TTL_SECONDS
    return result


_migration_cache: Dict[str, Any] = {"expires_at": 0.0, "result": None}


def reset_migration_cache() -> None:
    """Forget the cached migration answer. Tests and the migration runbook use this."""
    _migration_cache["expires_at"] = 0.0
    _migration_cache["result"] = None
