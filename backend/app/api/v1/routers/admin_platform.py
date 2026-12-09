"""
Admin control surface for the four things that used to require an engineer:

* **Credentials** - WhatsApp, Meta, and the three LLM vendors, set from the UI, encrypted
  at rest, with a live "test connection" for each.
* **Embeddings** - choose the provider, see how many stored vectors are stale, reindex.
* **Retrieval tuning** - try candidate weights against real queries side by side with the
  current ones before committing them.
* **Data import** - stage a CSV/JSON load, review the field-level diff, resolve conflicts,
  commit with provenance.

Everything here is ADMIN-only and audit logged. Secrets are never echoed back.
"""
from __future__ import annotations

import json
from datetime import date
from typing import Any, Dict, List, Optional

import httpx
from fastapi import APIRouter, Body, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import desc, func, select
from sqlalchemy.orm import Session

from app.api import serializers as S
from app.core import embeddings as E
from app.core import llm, reviewer, runtime
from app.core.database import get_db
from app.core.deps import require_reviewer, require_role
from app.models.crm import AuditLog, DataVerification, ImportBatch, ImportRow, User
from app.models.education import Country, Program, University
from app.services import (
    coverage,
    email_templates,
    identity,
    importer,
    readiness,
    retrieval,
    review,
    source_verification,
)
from app.services import email as email_service

router = APIRouter()


def _audit(db: Session, user: User, action: str, **extra: Any) -> None:
    db.add(AuditLog(actor_id=user.id, actor_email=user.email, action=action,
                    entity_type=extra.pop("entity_type", "platform"),
                    entity_id=extra.pop("entity_id", None),
                    detail=extra or {}))


# ===========================================================================  configuration
@router.get("/config")
def read_config(db: Session = Depends(get_db), user: User = Depends(require_role("ADMIN"))):
    """Every runtime-editable setting, grouped. Secret values come back masked."""
    items = runtime.describe(db)
    groups: Dict[str, Dict[str, Any]] = {}
    for item in items:
        bucket = groups.setdefault(item["group"], {
            "key": item["group"], "label": item["group_label"], "items": []})
        bucket["items"].append(item)
    return {
        "groups": list(groups.values()),
        "configured": sum(1 for i in items if i["has_value"]),
        "total": len(items),
        "note": "Values set here are stored in the database and override the environment. "
                "Clearing a field hands the key back to the environment variable.",
    }


class ConfigIn(BaseModel):
    values: Dict[str, Any] = Field(default_factory=dict)


@router.put("/config")
def write_config(body: ConfigIn, db: Session = Depends(get_db),
                 user: User = Depends(require_role("ADMIN"))):
    try:
        # commit=False so the credential change and its audit entry land together; a
        # security-relevant change that is not logged is worse than one that fails.
        result = runtime.apply(db, body.values, actor=user.email, commit=False)
    except ValueError as exc:
        db.rollback()
        raise HTTPException(400, str(exc)) from exc
    # Log the keys touched, never the values.
    _audit(db, user, "UPDATE_RUNTIME_CONFIG",
           changed=result["changed"], cleared=result["cleared"])
    db.commit()
    runtime.invalidate()
    return result


# ---------------------------------------------------------------- connection tests
def _ok(label: str, detail: str, **extra: Any) -> Dict[str, Any]:
    return {"ok": True, "label": label, "detail": detail, **extra}


def _fail(label: str, detail: str, **extra: Any) -> Dict[str, Any]:
    return {"ok": False, "label": label, "detail": detail[:400], **extra}


@router.post("/config/test/{target}")
def test_integration(target: str, db: Session = Depends(get_db),
                     user: User = Depends(require_role("ADMIN")),
                     body: Optional[Dict[str, Any]] = Body(default=None)):
    """Prove a credential actually works, from the server, right now.

    A saved token that is wrong is worse than no token, because the failure shows up later
    as a silently undelivered message. Each test performs the cheapest real call the vendor
    offers and reports the verbatim error on failure.

    ``smtp`` is the exception that needs a body: an empty ``{}`` proves the connection and the
    credentials, and ``{"to": "<your own address>"}`` also sends one message. The recipient
    must be the caller's own account, so this can never be used to mail an arbitrary address.
    """
    from app.core.config import settings  # dynamic view, DB overlay on
    target = target.lower()
    _audit(db, user, "TEST_INTEGRATION", target=target)
    db.commit()

    try:
        if target == "smtp":
            state = email_service.status()
            if not state["configured"]:
                return _fail("Email (SMTP)", state["reason"] or "SMTP is not configured.",
                             status=state)
            if not body or not body.get("to"):
                probe = email_service.verify_connection()
                if probe.ok:
                    return _ok("Email (SMTP)",
                               f"Connected to {state['host']}:{state['port']} over "
                               f"{state['security']} as {state['username']}. "
                               "Send a test message to confirm delivery end to end.",
                               status=state)
                return _fail("Email (SMTP)", probe.error or "connection failed", status=state)

            requested = str(body.get("to") or "").strip().lower()
            if requested != (user.email or "").strip().lower():
                # No open relay: the owner verifies their own mailbox, nobody else's.
                return _fail("Email (SMTP)",
                             "A test message can only be sent to your own account address "
                             f"({user.email}).")
            rendered = email_templates.test_message(to=user.email, triggered_by=user.email)
            sent = email_service.send(user.email, rendered.subject, rendered.text, rendered.html)
            if sent.ok:
                return _ok("Email (SMTP)",
                           f"The mail server accepted the message for "
                           f"{email_service.mask_email(user.email)} on attempt {sent.attempts}. "
                           "Check that mailbox (and its spam folder) to confirm the last mile.",
                           status=state, attempts=sent.attempts)
            return _fail("Email (SMTP)", sent.error or "send failed",
                         status=state, attempts=sent.attempts)

        if target == "whatsapp":
            token = (settings.whatsapp_access_token or "").strip()
            phone_id = (settings.whatsapp_phone_number_id or "").strip()
            if not token or not phone_id:
                return _fail("WhatsApp Business", "Access token and phone number ID are both required.")
            with httpx.Client(timeout=15.0) as client:
                r = client.get(f"{settings.meta_graph_base_url}/{phone_id}",
                               params={"fields": "verified_name,display_phone_number,quality_rating"},
                               headers={"Authorization": f"Bearer {token}"})
            if r.status_code == 200:
                d = r.json()
                return _ok("WhatsApp Business",
                           f"Connected to {d.get('verified_name') or 'number'} "
                           f"({d.get('display_phone_number') or phone_id}).", payload=d)
            return _fail("WhatsApp Business", f"HTTP {r.status_code}: {r.text}")

        if target == "meta_capi":
            token = (settings.meta_capi_access_token or "").strip()
            pixel = (settings.meta_pixel_id or "").strip()
            if not token or not pixel:
                return _fail("Meta Conversions API", "Pixel ID and Conversions API token are both required.")
            with httpx.Client(timeout=15.0) as client:
                r = client.get(f"{settings.meta_graph_base_url}/{pixel}",
                               params={"fields": "name,id"},
                               headers={"Authorization": f"Bearer {token}"})
            if r.status_code == 200:
                return _ok("Meta Conversions API", f"Pixel reachable: {r.json().get('name') or pixel}.")
            return _fail("Meta Conversions API", f"HTTP {r.status_code}: {r.text}")

        if target == "facebook_page":
            token = (settings.facebook_page_access_token or "").strip()
            if not token:
                return _fail("Facebook page", "No page access token set.")
            with httpx.Client(timeout=15.0) as client:
                r = client.get(f"{settings.meta_graph_base_url}/me",
                               params={"fields": "name,link,fan_count"},
                               headers={"Authorization": f"Bearer {token}"})
            if r.status_code == 200:
                d = r.json()
                return _ok("Facebook page", f"Linked to {d.get('name')}.", payload=d)
            return _fail("Facebook page", f"HTTP {r.status_code}: {r.text}")

        if target in llm.PROVIDER_META:
            result = llm.ping(target)
            label = llm.PROVIDER_META[target].get("label", target)
            if result.get("ok"):
                return _ok(label, result.get("detail") or f"{result.get('model', '')} responded.",
                           payload=result)
            return _fail(label, str(result.get("error") or "no response"), payload=result)

        if target == "embeddings":
            backend = E.active_backend()
            vector = E.embed_query("scholarship eligibility for a Bangladeshi student")
            if not vector:
                return _fail("Embeddings", "The provider returned no vector.")
            return _ok("Embeddings",
                       f"{E.active_model_name()} returned a {len(vector)}-dimension vector.",
                       backend=backend, dim=len(vector),
                       matches_index=len(vector) == E.dim())

        if target == "llm":
            # Until now an LLM key could be pasted, saved and never exercised - the first
            # proof it was wrong would be a student getting silence from the assistant.
            configured = llm.configured_providers()
            if not configured:
                return _fail("Assistant model",
                             "No provider is configured. Add an xAI, Mistral or Gemini key.")
            results = []
            for provider in configured:
                try:
                    reply = llm._post(provider,
                                      [{"role": "user", "content": "Reply with the word OK."}],
                                      max_tokens=8, temperature=0.0)
                    results.append({"provider": provider.key, "label": provider.label,
                                    "ok": bool(reply), "detail": (reply or "")[:80]})
                except Exception as exc:                              # noqa: BLE001
                    results.append({"provider": provider.key, "label": provider.label,
                                    "ok": False, "detail": f"{type(exc).__name__}: {exc}"[:160]})
            working = [r for r in results if r["ok"]]
            if not working:
                return _fail("Assistant model",
                             "Every configured provider refused: "
                             + "; ".join(f"{r['label']} - {r['detail']}" for r in results),
                             providers=results)
            return _ok("Assistant model",
                       f"{len(working)} of {len(results)} configured providers responded "
                       f"({', '.join(str(r['label']) for r in working)}).",
                       providers=results)

        raise HTTPException(404, f"unknown test target '{target}'")
    except HTTPException:
        raise
    except Exception as exc:                                          # noqa: BLE001
        return _fail(target, f"{type(exc).__name__}: {exc}")


# ===========================================================================  embeddings
@router.get("/embeddings/status")
def embeddings_status(db: Session = Depends(get_db), user: User = Depends(require_role("ADMIN"))):
    drift = retrieval.embedding_drift(db)
    return {
        "health": E.health(),
        "drift": drift,
        "providers": [
            {"key": p.key, "label": p.label, "model": p.model, "configured": p.configured,
             "priority": i + 1}
            for i, p in enumerate(E.providers())
        ],
        "order": E.provider_order(),
        "advice": (
            "Stored vectors were produced by a different model. Search quality is unreliable "
            "until you reindex." if drift["reindex_required"] else
            "Every stored vector matches the active model."
        ),
    }


@router.post("/embeddings/reindex")
def embeddings_reindex(background: bool = Query(default=True),
                       db: Session = Depends(get_db),
                       user: User = Depends(require_role("ADMIN"))):
    """Rebuild the corpus. Queued to Celery only when a worker exists to consume the queue.

    ``background`` used to mean "enqueue". A broker accepts a message whether or not any worker
    is listening, so on a single-service deployment (the only shape the Free hosting plan allows)
    this answered ``queued: true`` and then nothing ever happened: the admin was told the corpus
    was rebuilding and it was not. Now the decision is made from whether a *separate* worker is
    part of this deployment, and when there is none the work is done here.
    """
    from app.services import tasks as task_service

    _audit(db, user, "REINDEX_EMBEDDINGS", background=background)
    db.commit()
    celery = task_service.celery_app
    if background and celery is not None and task_service.separate_worker_expected():
        try:
            async_result = celery.send_task("scholara.reindex_knowledge")
            return {"queued": True, "task_id": str(async_result.id),
                    "detail": "Reindex queued. Progress appears in Operations > Jobs."}
        except Exception as exc:                                      # noqa: BLE001
            return {"queued": False,
                    "detail": f"Broker unavailable ({type(exc).__name__}); nothing was queued. "
                              "Retry with background=false to run it here."}
    # Inline was requested, or this deployment has no separate worker to consume a queue.
    result = retrieval.rebuild_index(db)
    return {"queued": False, "result": result, "drift": retrieval.embedding_drift(db),
            "detail": ("No separate Celery worker is part of this deployment, so the rebuild ran "
                       "in this request." if background else None)}


# ===========================================================================  retrieval tuning
class TuneIn(BaseModel):
    query: str
    dense_weight: Optional[float] = None
    min_score: Optional[float] = None
    limit: int = 8


@router.post("/retrieval/preview")
def retrieval_preview(body: TuneIn, db: Session = Depends(get_db),
                      user: User = Depends(require_role("ADMIN"))):
    """Run one query under the current weights and under candidate weights, side by side.

    The defaults (0.65 / 0.10) were calibrated against the local hashing vectoriser on demo
    content. A hosted embedding model has a different score distribution, so the only honest
    way to retune is to look at real results - not to guess a number.
    """
    from app.core.config import settings
    if not (body.query or "").strip():
        raise HTTPException(400, "query is required")

    current = {"dense_weight": float(settings.retrieval_dense_weight),
               "min_score": float(settings.retrieval_min_score)}
    candidate = {"dense_weight": float(body.dense_weight if body.dense_weight is not None
                                       else current["dense_weight"]),
                 "min_score": float(body.min_score if body.min_score is not None
                                    else current["min_score"])}
    for name, cfg in (("current", current), ("candidate", candidate)):
        if not 0.0 <= cfg["dense_weight"] <= 1.0 or not 0.0 <= cfg["min_score"] <= 1.0:
            raise HTTPException(400, f"{name} weights must be between 0 and 1")

    def run(cfg: Dict[str, float]) -> List[Dict[str, Any]]:
        # Curation surface: a retrieval tuner must see every indexed passage, including ones the
        # verification policy withholds from students. Otherwise the sample is empty on a corpus
        # that is still being verified and the weights cannot be tuned at all.
        hits = retrieval.search(db, body.query, limit=max(1, min(body.limit, 20)),
                                dense_weight=cfg["dense_weight"], min_score=cfg["min_score"],
                                apply_policy=False)
        return [{
            "rank": i + 1, "title": h.get("title"), "entity_type": h.get("entity_type"),
            "url_path": h.get("url_path"), "score": round(float(h.get("score") or 0), 4),
            "dense": round(float(h.get("dense") or 0), 4),
            "lexical": round(float(h.get("lexical") or 0), 4),
            "confidence": h.get("confidence"),
        } for i, h in enumerate(hits)]

    before, after = run(current), run(candidate)
    before_ids = [r["title"] for r in before]
    after_ids = [r["title"] for r in after]
    moved = [t for i, t in enumerate(after_ids)
             if i >= len(before_ids) or before_ids[i] != t]
    return {
        "query": body.query,
        "current": {"weights": current, "results": before},
        "candidate": {"weights": candidate, "results": after},
        "changed": before_ids != after_ids,
        "entered": [t for t in after_ids if t not in before_ids],
        "left": [t for t in before_ids if t not in after_ids],
        "reordered": moved,
        "embedding_model": E.active_model_name(),
    }


@router.post("/retrieval/sweep")
def retrieval_sweep(queries: List[str] = Body(..., embed=True),
                    db: Session = Depends(get_db),
                    user: User = Depends(require_role("ADMIN"))):
    """Score a grid of dense weights across several real queries.

    Reports, for each weight, how many queries returned anything at all and the mean score of
    the top hit. It deliberately does not declare a winner: without labelled relevance
    judgements that would be a fabricated metric, which is exactly what this platform refuses
    to do elsewhere.
    """
    probes = [q.strip() for q in queries if q and q.strip()][:12]
    if not probes:
        raise HTTPException(400, "at least one query is required")

    from app.core.config import settings
    grid = [round(x / 10, 1) for x in range(0, 11)]
    rows = []
    for weight in grid:
        covered, tops = 0, []
        for probe in probes:
            # Same curation rule as the comparison above: sweep the raw index, not the
            # student-facing subset.
            hits = retrieval.search(db, probe, limit=5, dense_weight=weight,
                                    min_score=float(settings.retrieval_min_score),
                                    apply_policy=False)
            if hits:
                covered += 1
                tops.append(float(hits[0].get("score") or 0))
        rows.append({
            "dense_weight": weight,
            "queries_with_results": covered,
            "coverage_pct": round(covered / len(probes) * 100, 1),
            "mean_top_score": round(sum(tops) / len(tops), 4) if tops else 0.0,
        })
    return {
        "queries": probes,
        "current_dense_weight": float(settings.retrieval_dense_weight),
        "grid": rows,
        "embedding_model": E.active_model_name(),
        "caveat": "Coverage and mean score are diagnostics, not relevance. Read the "
                  "side-by-side preview before changing the weight.",
    }


# ===========================================================================  data import
@router.get("/import/schemas")
def import_schemas(user: User = Depends(require_role("DATA_MANAGER"))):
    return {"entity_types": importer.entity_types(),
            "source_types": list(__import__("app.models.base", fromlist=["x"]).SOURCE_TIERS),
            "confidence_states": list(__import__("app.models.base", fromlist=["x"]).CONFIDENCE_STATES)}


@router.get("/import/template/{entity_type}")
def import_template(entity_type: str, user: User = Depends(require_role("DATA_MANAGER"))):
    try:
        return {"entity_type": entity_type, "csv": importer.template_csv(entity_type)}
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


class StageIn(BaseModel):
    entity_type: str
    content: str
    filename: str = ""
    source_url: str = ""
    source_type: str = "TIER_1_OFFICIAL_UNIVERSITY"
    notes: str = ""


@router.post("/import/stage")
def import_stage(body: StageIn, db: Session = Depends(get_db),
                 user: User = Depends(require_role("DATA_MANAGER"))):
    """Parse and diff an upload. Writes nothing to live tables."""
    try:
        rows = importer.parse_payload(body.content, body.filename)
    except (ValueError, json.JSONDecodeError) as exc:
        raise HTTPException(400, f"could not parse the file: {exc}") from exc
    if not rows:
        raise HTTPException(400, "the file contained no rows")
    if len(rows) > 2000:
        raise HTTPException(400, "split files larger than 2000 rows")

    try:
        batch = importer.stage(db, entity_type=body.entity_type, rows=rows,
                               filename=body.filename, source_url=body.source_url,
                               source_type=body.source_type, notes=body.notes,
                               actor=user.email)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc

    _audit(db, user, "STAGE_IMPORT", entity_type="import_batch", entity_id=batch.id,
           reference=batch.reference, rows=batch.row_count)
    db.commit()
    return _batch_payload(batch, include_rows=True)


@router.get("/import/batches")
def import_batches(status: Optional[str] = None, limit: int = Query(default=30, le=100),
                   db: Session = Depends(get_db),
                   user: User = Depends(require_role("DATA_MANAGER"))):
    stmt = select(ImportBatch).order_by(desc(ImportBatch.created_at))
    if status:
        stmt = stmt.where(ImportBatch.status == status.upper())
    rows = db.execute(stmt.limit(limit)).scalars().all()
    return {"total": db.scalar(select(func.count()).select_from(ImportBatch)) or 0,
            "items": [_batch_payload(b, include_rows=False) for b in rows]}


@router.get("/import/batches/{batch_id}")
def import_batch_detail(batch_id: int, db: Session = Depends(get_db),
                        user: User = Depends(require_role("DATA_MANAGER"))):
    batch = db.get(ImportBatch, batch_id)
    if not batch:
        raise HTTPException(404, "batch not found")
    return _batch_payload(batch, include_rows=True)


class DecisionIn(BaseModel):
    decisions: Dict[int, str] = Field(default_factory=dict)   # row id -> APPROVE|SKIP


@router.post("/import/batches/{batch_id}/decide")
def import_decide(batch_id: int, body: DecisionIn, db: Session = Depends(get_db),
                  user: User = Depends(require_role("DATA_MANAGER"))):
    """Accept or reject individual rows - this is how a conflict gets resolved."""
    batch = db.get(ImportBatch, batch_id)
    if not batch:
        raise HTTPException(404, "batch not found")
    if batch.status != "STAGED":
        raise HTTPException(400, f"batch is {batch.status}")

    changed = 0
    for row_id, decision in body.decisions.items():
        decision = str(decision).upper()
        if decision not in {"APPROVE", "SKIP"}:
            raise HTTPException(400, "decision must be APPROVE or SKIP")
        row = db.get(ImportRow, int(row_id))
        if row is None or row.batch_id != batch.id:
            continue
        if row.errors:
            raise HTTPException(400, f"line {row.line_number} has validation errors and cannot be approved")
        row.decision = decision
        changed += 1
    db.commit()
    return {"updated": changed, "batch": _batch_payload(batch, include_rows=True)}


@router.post("/import/batches/{batch_id}/commit")
def import_commit(batch_id: int, db: Session = Depends(get_db),
                  user: User = Depends(require_role("DATA_MANAGER"))):
    batch = db.get(ImportBatch, batch_id)
    if not batch:
        raise HTTPException(404, "batch not found")
    try:
        result = importer.commit_batch(db, batch, actor=user.email)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    _audit(db, user, "COMMIT_IMPORT", entity_type="import_batch", entity_id=batch.id,
           reference=batch.reference, created=result["created"], updated=result["updated"])
    db.commit()
    return {**result, "batch": _batch_payload(batch, include_rows=False)}


@router.post("/import/batches/{batch_id}/discard")
def import_discard(batch_id: int, db: Session = Depends(get_db),
                   user: User = Depends(require_role("DATA_MANAGER"))):
    batch = db.get(ImportBatch, batch_id)
    if not batch:
        raise HTTPException(404, "batch not found")
    if batch.status == "COMMITTED":
        raise HTTPException(400, "a committed batch cannot be discarded")
    batch.status = "DISCARDED"
    _audit(db, user, "DISCARD_IMPORT", entity_type="import_batch", entity_id=batch.id)
    db.commit()
    return _batch_payload(batch, include_rows=False)


def _batch_payload(batch: ImportBatch, include_rows: bool) -> Dict[str, Any]:
    out: Dict[str, Any] = {
        "id": batch.id, "reference": batch.reference, "entity_type": batch.entity_type,
        "filename": batch.filename, "source_url": batch.source_url,
        "source_type": batch.source_type, "notes": batch.notes, "status": batch.status,
        "row_count": batch.row_count, "created_rows": batch.created_rows,
        "updated_rows": batch.updated_rows, "conflict_rows": batch.conflict_rows,
        "skipped_rows": batch.skipped_rows, "uploaded_by": batch.uploaded_by,
        "committed_by": batch.committed_by, "committed_at": S._dt(batch.committed_at),
        "created_at": S._dt(batch.created_at),
    }
    if include_rows:
        out["rows"] = [{
            "id": r.id, "line_number": r.line_number, "natural_key": r.natural_key,
            "action": r.action, "target_id": r.target_id, "decision": r.decision,
            "applied": r.applied, "errors": r.errors or [], "message": r.message,
            "diff": r.diff or {},
        } for r in sorted(batch.rows, key=lambda r: r.line_number)]
    return out


# ===========================================================================  verification queue
#: Fields that are cohort- or nationality-scoped rather than facts about the institution. They are
#: decided on their own axis (Campaign 27) and must never be read as institutional verification.
COHORT_FIELDS = frozenset({"bangladesh_eligibility", "admission_constraints"})
ADMISSIONS_FIELDS = frozenset({
    "admissions_page", "admissions_page_undergraduate", "admissions_page_graduate",
    "admissions_page_doctoral", "admissions_scope_graduate", "admissions_scope_undergraduate",
    "ielts_overall", "ielts_min_component", "toefl_ibt", "pte_academic", "duolingo_english_test",
    "english_requirement", "tuition_annual", "tuition_total", "application_fee",
    "application_deadline", "intake",
})


def _conflict_payload(raw: Optional[str]) -> Any:
    """Parse the stored conflict note without ever failing the queue.

    ``conflict_with`` is written as JSON by the importer, but older rows and manual notes can hold
    plain text. ``json.loads`` on those raised inside the queue handler and answered 500, so a
    reviewer could be locked out of the whole queue by one malformed row. A conflict note is
    advisory context, never a decision, so the queue degrades to showing the raw text.
    """
    if not raw:
        return None
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return {"note": str(raw)}


def _claim_scope(record: DataVerification) -> str:
    """Which layer a claim belongs to, so a reviewer never mistakes one for another.

    ``INSTITUTION`` (identity and general facts), ``ADMISSIONS`` (a route or requirement),
    ``PROGRAMME`` (a programme-scoped requirement) or ``COHORT`` (nationality-scoped eligibility or
    admission condition). Institution verification, admissions-route verification and Bangladesh
    eligibility are separate states and the queue must say which one a row touches.
    """
    if record.entity_type in ("program", "program_requirement"):
        return "PROGRAMME"
    if (record.field_name or "").strip().lower() in COHORT_FIELDS:
        return "COHORT"
    if (record.field_name or "").strip().lower() in ADMISSIONS_FIELDS:
        return "ADMISSIONS"
    return "INSTITUTION"


def _reviewer_readiness(user: User) -> Dict[str, Any]:
    """Whether this account can decide, and the plain reason when it cannot.

    Read-only and safe to return to the reviewer themselves: it exposes the *reason code* the gate
    would give (role / MFA / published credential / inactive) and no secret. It mirrors
    ``reviewer.refusal_reason`` so the UI can explain a blocked session instead of guessing.
    """
    reason = reviewer.refusal_reason(user)
    return {
        "can_decide": reason is None,
        "reason": reason,
        "message": reviewer.MESSAGES.get(reason, "") if reason else
                   "This account may decide verification claims.",
        "role": getattr(user, "role", None),
        "mfa_enrolled": bool(getattr(user, "mfa_confirmed_at", None)),
    }


def _entity_context(db: Session, records: List[DataVerification]) -> Dict[tuple, Dict[str, Any]]:
    """Institution/programme labels, destination and derived state, resolved in bulk.

    The queue showed ``university #19``; a reviewer had to look the record up to know what it was.
    This resolves the label and the register-derived state once per distinct entity, so the queue can
    say *what* is being decided and whether the record is currently withheld.
    """
    from app.services import review as review_service

    uni_ids = {r.entity_id for r in records if r.entity_type == "university"}
    prog_ids = {r.entity_id for r in records if r.entity_type in ("program", "program_requirement")}
    universities = {u.id: u for u in db.execute(
        select(University).where(University.id.in_(uni_ids))).scalars().all()} if uni_ids else {}
    programs = {p.id: p for p in db.execute(
        select(Program).where(Program.id.in_(prog_ids))).scalars().all()} if prog_ids else {}
    # A programme claim's institution comes from the programme row.
    parent_ids = {p.university_id for p in programs.values() if p.university_id}
    missing = parent_ids - set(universities)
    if missing:
        universities.update({u.id: u for u in db.execute(
            select(University).where(University.id.in_(missing))).scalars().all()})
    country_ids = {u.country_id for u in universities.values() if u.country_id}
    countries = {c.id: c for c in db.execute(
        select(Country).where(Country.id.in_(country_ids))).scalars().all()} if country_ids else {}

    state_cache: Dict[tuple, Dict[str, Any]] = {}

    def state(entity_type: str, entity_id: int) -> Dict[str, Any]:
        key = (entity_type, entity_id)
        if key not in state_cache:
            try:
                state_cache[key] = review_service.explain_entity_state(db, entity_type, entity_id)
            except Exception:                                    # noqa: BLE001 - never fail the queue
                state_cache[key] = {"state": None, "reason": None, "supplementary": {}}
        return state_cache[key]

    context: Dict[tuple, Dict[str, Any]] = {}
    for r in records:
        if r.entity_type == "university":
            uni = universities.get(r.entity_id)
            label = uni.name if uni else f"university #{r.entity_id}"
            country = countries.get(uni.country_id) if uni else None
            derived = state("university", r.entity_id)
        elif r.entity_type in ("program", "program_requirement"):
            prog = programs.get(r.entity_id)
            uni = universities.get(prog.university_id) if prog and prog.university_id else None
            label = (f"{prog.name} — {uni.name}" if prog and uni else (prog.name if prog else
                     f"programme #{r.entity_id}"))
            country = countries.get(uni.country_id) if uni else None
            derived = state(r.entity_type, r.entity_id)
        else:
            label = f"{r.entity_type} #{r.entity_id}"
            country = None
            derived = {"state": None, "reason": None, "supplementary": {}}
        context[(r.entity_type, r.entity_id)] = {
            "entity_label": label,
            "destination": country.name if country else None,
            "destination_iso2": country.iso2 if country else None,
            "entity_state": derived.get("state"),
            "entity_state_reason": derived.get("reason"),
            "derived_supplementary": derived.get("supplementary") or {},
        }
    return context


@router.get("/verification/readiness")
def verification_readiness(user: User = Depends(require_role("DATA_MANAGER"))):
    """Whether the signed-in account can decide, and why not when it cannot.

    The UI shows this above the queue so a reviewer knows before they click whether the decision
    would be accepted, and an operator can see the exact blocked prerequisite (MFA not enrolled, a
    published password, or an insufficient role) without any secret being returned.
    """
    return _reviewer_readiness(user)


@router.get("/verification/queue")
def verification_queue(status: Optional[str] = None, entity_type: Optional[str] = None,
                       limit: int = Query(default=50, le=200),
                       db: Session = Depends(get_db),
                       user: User = Depends(require_role("DATA_MANAGER"))):
    """Field-level provenance records needing attention, newest first.

    Each item carries what a reviewer needs to decide it without leaving the page: the field and the
    exact attested value, the source URL and type, the retrieval/verification timestamps, the
    institution or programme it belongs to and that record's destination, the layer the claim
    belongs to (institution / admissions / programme / cohort), and the *derived* state of the
    parent record. ``readiness`` says whether this account may decide at all.

    A reading is never returned here: this endpoint lists evidence, and only the decision routes
    record a person's judgement.
    """
    stmt = select(DataVerification).order_by(desc(DataVerification.created_at))
    if status:
        stmt = stmt.where(DataVerification.status == status.upper())
    if entity_type:
        stmt = stmt.where(DataVerification.entity_type == entity_type)
    rows = db.execute(stmt.limit(limit)).scalars().all()
    context = _entity_context(db, list(rows))

    counts = dict(db.execute(
        select(DataVerification.status, func.count()).group_by(DataVerification.status)
    ).all())
    items = []
    for r in rows:
        ctx = context.get((r.entity_type, r.entity_id)) or {}
        items.append({
            "id": r.id, "entity_type": r.entity_type, "entity_id": r.entity_id,
            "entity_label": ctx.get("entity_label"),
            "destination": ctx.get("destination"),
            "destination_iso2": ctx.get("destination_iso2"),
            "entity_state": ctx.get("entity_state"),
            "entity_state_reason": ctx.get("entity_state_reason"),
            "scope": _claim_scope(r),
            "field_name": r.field_name, "field_value": r.field_value,
            "source_url": r.source_url, "source_type": r.source_type,
            "status": r.status, "verified_by": r.verified_by,
            "retrieved_at": S._dt(r.retrieved_at), "verified_at": S._dt(r.verified_at),
            "review_due_at": S._dt(r.review_due_at),
            "conflict_with": _conflict_payload(r.conflict_with),
            # The sentence on the official page that states this value (Campaign 68). NULL means
            # no excerpt has been captured - never that none is needed. ``evidence_status`` tells a
            # reviewer whether the page was read and disagreed (NOT_FOUND), carried the value only
            # in navigation (BOILERPLATE_ONLY), or could not be read at all (FETCH_FAILED:*).
            "evidence_excerpt": r.evidence_excerpt,
            "evidence_location": r.evidence_location,
            "evidence_status": r.evidence_status,
            "evidence_text_hash": r.evidence_text_hash,
            # Set when the page groups requirements by applicant country: the reviewer must not
            # treat a Slovenia section as a general rule, and never as Bangladesh eligibility.
            "evidence_scope": r.evidence_scope,
            "evidence_captured_at": S._dt(r.evidence_captured_at),
        })
    return {
        "counts": {k: int(v) for k, v in counts.items()},
        "total": sum(int(v) for v in counts.values()),
        "readiness": _reviewer_readiness(user),
        "items": items,
    }


class ResolveIn(BaseModel):
    status: str
    note: str = ""
    #: The state the reviewer was shown. When present and stale, the decision is refused (409)
    #: instead of overwriting a decision that arrived in between.
    expected_status: Optional[str] = None


class WithdrawIn(BaseModel):
    """Taking a claim out of the register (F-2). A reason is required; nothing is deleted."""

    reason: str = ""
    expected_status: Optional[str] = None


@router.post("/verification/{verification_id}/resolve")
def verification_resolve(verification_id: int, body: ResolveIn,
                         db: Session = Depends(get_db),
                         user: User = Depends(require_reviewer)):
    """Record one field decision, and derive the entity's state from its whole register.

    Replaces a handler that accepted any confidence state, stamped the *entity* VERIFIED from a
    single field, and let the uploader approve its own import. The rules live in
    ``services.review`` so every caller inherits them.
    """
    from app.services import review

    record = db.get(DataVerification, verification_id)
    if not record:
        raise HTTPException(404, "verification record not found")

    try:
        if (body.status or "").upper() == "VERIFIED":
            review.assert_review_authority(db, record, user.email)
        result = review.resolve_field(db, record, status=body.status,
                                      actor_email=user.email, note=body.note,
                                      expected_status=body.expected_status)
    except review.ReviewError as exc:
        db.rollback()
        raise HTTPException(exc.code, str(exc)) from None

    _audit(db, user, "RESOLVE_VERIFICATION", entity_type=record.entity_type,
           entity_id=record.entity_id, field=record.field_name,
           status=result["field_status"], note=body.note or None)
    db.commit()
    return result


@router.get("/verification/prepare/plan")
def verification_prepare_plan(limit: int = Query(default=200, le=500),
                              db: Session = Depends(get_db),
                              user: User = Depends(require_reviewer)):
    """What is reviewable, per institution, and what evidence is still missing.

    Inventory only: no network call and no write. It answers the question the review queue could not
    answer before - which of the 23 institutions has *captured evidence* at all - and names the
    categories that are still empty instead of leaving a reviewer to guess.
    """
    from app.services import evidence_review

    _ = user
    return evidence_review.plan(db, limit=limit)


class EvidencePrepareIn(BaseModel):
    #: Recording evidence is a write; it stays off unless a reviewer asks for it explicitly.
    persist: bool = False
    max_pages: int = Field(default=6, ge=1, le=12)


@router.post("/verification/prepare/{university_id}")
def verification_prepare(university_id: int, body: Optional[EvidencePrepareIn] = None,
                         db: Session = Depends(get_db),
                         user: User = Depends(require_reviewer)):
    """Discover this institution's official pages and propose claims from them.

    Defaults to a dry run that writes nothing, so a reviewer can see exactly which pages would be
    cited before any row is created. Every claim it writes is ``NEEDS_REVIEW``; this endpoint can
    not produce a verified one, and the reviewer decides each claim through
    ``POST /verification/{id}/resolve``.
    """
    from app.services import evidence_review

    options = body or EvidencePrepareIn()
    university = db.get(University, university_id)
    if not university:
        raise HTTPException(404, "university not found")

    result = evidence_review.prepare(db, university, persist=options.persist,
                                     max_pages=options.max_pages)
    if options.persist:
        _audit(db, user, "PREPARE_EVIDENCE", entity_type="university",
               entity_id=university.id, pages=len(result["pages"]),
               claims=result["claims"])
        db.commit()
    else:
        db.rollback()
    return result


@router.post("/verification/{verification_id}/withdraw")
def verification_withdraw(verification_id: int, body: WithdrawIn,
                         db: Session = Depends(get_db),
                         user: User = Depends(require_reviewer)):
    """Withdraw a field's evidence without deleting its history (F-2).

    This is the replacement for the generic ``DELETE /admin/verifications/{id}``, which no longer
    exists. The row keeps its recorded value and source; its status becomes ``WITHDRAWN``; the
    entity is recomputed in the same transaction and can only be withheld, never promoted. The
    actor and the reason are recorded twice: on the row's audit entry, and in this response.
    """
    from app.services import review

    record = db.get(DataVerification, verification_id)
    if not record:
        raise HTTPException(404, "verification record not found")

    try:
        result = review.withdraw_field(db, record, actor_email=user.email,
                                       note=body.reason, expected_status=body.expected_status)
    except review.ReviewError as exc:
        db.rollback()
        raise HTTPException(exc.code, str(exc)) from None

    _audit(db, user, "WITHDRAW_VERIFICATION", entity_type=record.entity_type,
           entity_id=record.entity_id, field=record.field_name,
           status=result["field_status"], note=body.reason.strip() or None)
    db.commit()
    return result


class RetireIn(BaseModel):
    """Retiring a register row that was never evidence. A reason is required; nothing is deleted."""

    reason: str = ""
    expected_status: Optional[str] = None


@router.post("/verification/{verification_id}/retire")
def verification_retire(verification_id: int, body: RetireIn,
                        db: Session = Depends(get_db),
                        user: User = Depends(require_reviewer)):
    """Take a non-claim out of the register's evidence without deleting it.

    A research batch that records "we found no Bangladesh statement" is writing an *observation*
    into a register of *claims*. Such a row can never be verified as a fact about the institution,
    and while it sits at NEEDS_REVIEW it keeps the entity's derived state at NEEDS_REVIEW forever.
    Retirement says exactly that: the row stays for the audit trail, stops participating in the
    derivation, and appears in no student-facing evidence. An approved row cannot be retired - use
    the withdraw route, which keeps it withholding the record.
    """
    from app.services import review

    record = db.get(DataVerification, verification_id)
    if not record:
        raise HTTPException(404, "verification record not found")

    try:
        result = review.retire_field(db, record, actor_email=user.email,
                                     note=body.reason, expected_status=body.expected_status)
    except review.ReviewError as exc:
        db.rollback()
        raise HTTPException(exc.code, str(exc)) from None

    # The service records the audit entry itself (RETIRE_VERIFICATION, with the reason), so the
    # route does not write a second one for the same decision.
    db.commit()
    return result


@router.get("/verification/changes")
def verification_changes(status: str = "PENDING", classification: Optional[str] = None,
                         limit: int = 50, offset: int = 0,
                         db: Session = Depends(get_db),
                         user: User = Depends(require_role("DATA_MANAGER"))):
    """Material catalogue changes waiting for a decision, newest first and bounded."""
    from app.services import catalogue_changes

    page = catalogue_changes.queue(db, status=status, limit=limit, offset=offset,
                                   classification=classification)
    return {"total": page["total"], "limit": page["limit"], "offset": page["offset"],
            "items": [{
                "id": c.id, "entity_type": c.entity_type, "entity_id": c.entity_id,
                "field_name": c.field_name, "previous_value": c.previous_value,
                "new_value": c.new_value, "classification": c.classification,
                "status": c.status, "version": c.version, "actor": c.actor,
                "source_url": c.source_url, "source_type": c.source_type,
                "retrieved_at": c.retrieved_at.isoformat() if c.retrieved_at else None,
                "created_at": c.created_at.isoformat() if c.created_at else None,
            } for c in page["items"]]}


class ChangeDecisionIn(BaseModel):
    status: str
    note: Optional[str] = None


@router.post("/verification/changes/{change_id}/decide")
def verification_change_decide(change_id: int, body: ChangeDecisionIn,
                               db: Session = Depends(get_db),
                               user: User = Depends(require_reviewer)):
    from app.services import catalogue_changes

    change = db.get(catalogue_changes.CatalogueChange, change_id)
    if not change:
        raise HTTPException(404, "change not found")
    status = (body.status or "").upper()
    if status not in ("APPROVED", "REJECTED"):
        raise HTTPException(400, "status must be APPROVED or REJECTED")
    if status == "REJECTED" and not (body.note or "").strip():
        raise HTTPException(400, "a note is required when a change is rejected")
    try:
        catalogue_changes.decide(db, change, status=status, actor=user.email, note=body.note)
    except ValueError as exc:
        db.rollback()
        raise HTTPException(409, str(exc)) from None

    # An approved change is a statement about the evidence, not about the value: the stored
    # record keeps NEEDS_REVIEW until a reviewer confirms the field itself, so this action can
    # never promote a figure straight to "official".
    #
    # But it *is* the second half of one ordering (C71-3): a reviewer who confirms a corrected
    # value while this change is still pending has their promotion withheld, and nothing would ever
    # retry it - the record would keep no verification date and the corrected figure would stay
    # unanswerable for good. Re-deriving here is safe because the derivation reads the register and
    # ``review._apply_entity_state`` only promotes while no current field row disagrees: a change
    # decided before the field was reviewed still certifies nothing.
    derived = None
    if status == "APPROVED":
        derived = review.reapply_entity_state(db, change.entity_type, change.entity_id,
                                              actor_email=user.email)

    _audit(db, user, "DECIDE_CATALOGUE_CHANGE", entity_type=change.entity_type,
           entity_id=change.entity_id, field=change.field_name, status=status,
           note=body.note or None)
    db.commit()
    return {"id": change.id, "status": change.status, "decided_by": change.decided_by,
            "entity_state": derived}


@router.get("/verification/entity/{entity_type}/{entity_id}")
def verification_entity(entity_type: str, entity_id: int,
                        db: Session = Depends(get_db),
                        user: User = Depends(require_role("DATA_MANAGER"))):
    """Review detail: stored values, field evidence, pending changes and history."""
    from app.services import review

    try:
        return review.entity_review_detail(db, entity_type, entity_id)
    except review.ReviewError as exc:
        raise HTTPException(exc.code, str(exc)) from None


@router.get("/catalogue/integrity")
def catalogue_integrity(sample: int = 5, db: Session = Depends(get_db),
                        user: User = Depends(require_role("DATA_MANAGER"))):
    """Where the catalogue is not yet trustworthy. A report; it repairs nothing."""
    from app.services import catalogue_integrity as integrity

    return integrity.audit(db, sample=sample)


# ----------------------------------------------------------- source-level verification
class VerifySourceIn(BaseModel):
    source_url: str
    #: The reviewer's own name. Required, and it must match the signed-in account: the decision is
    #: recorded against that account, not against whatever text arrives here (F-2).
    verifier: str
    field_ids: Optional[List[int]] = None
    note: str = ""


@router.get("/verification/sources")
def verification_sources(state: Optional[str] = None, limit: int = 100,
                         db: Session = Depends(get_db),
                         _: User = Depends(require_role("DATA_MANAGER"))):
    """
    The backlog grouped by the page a verifier would actually open.

    Field-by-field the queue runs to thousands of rows across a few dozen pages, which
    nobody will ever work through. One university fee page typically carries 70-100 claims
    at once, so grouping turns the job from impossible into an afternoon.
    """
    rows = source_verification.source_queue(db, state=state, limit=limit)
    return {
        "total": len(rows),
        "states": {s: sum(1 for r in rows if r["link_state"] == s)
                   for s in source_verification.STATES},
        "legend": {
            "OK": "the page answered normally",
            "BROKEN": "the page is genuinely gone (404/410) - the citation needs replacing",
            "BLOCKED": "the site refused an automated request; the citation may be fine, open it by hand",
            "UNREACHABLE": "the check itself could not run - this says nothing about the page",
            "UNCHECKED": "never checked",
        },
        "items": rows,
    }


@router.post("/verification/sources/check")
def verification_sources_check(limit: int = 50, only_unchecked: bool = False,
                               db: Session = Depends(get_db),
                               _: User = Depends(require_role("DATA_MANAGER"))):
    """Reachability only. This never changes a record's confidence - a machine cannot
    confirm that a page says what we claim it says."""
    return source_verification.sweep(db, limit=limit, only_unchecked=only_unchecked)


@router.post("/verification/sources/verify")
def verification_sources_verify(body: VerifySourceIn, db: Session = Depends(get_db),
                                actor: User = Depends(require_role("DATA_MANAGER"))):
    """
    Mark every claim citing one page as VERIFIED, under the signed-in reviewer.

    The verifier is recorded against the acting account and defaults to nobody: the entire
    provenance model depends on a human being answerable for that word, so this cannot be reached
    from a scheduled job - and a caller cannot name somebody else as the person who decided (F-2).
    """
    try:
        result = source_verification.verify_source(
            db, source_url=body.source_url, verifier=body.verifier,
            actor_email=actor.email, actor_name=actor.full_name,
            fields=body.field_ids, note=body.note)
    except ValueError as exc:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    _audit(db, actor, "VERIFY_SOURCE", entity_type="data_verification",
           source_url=body.source_url, claims=result["verified"],
           verified_by=result["verified_by"])
    db.commit()
    return result


# -------------------------------------------------------------------- go-live readiness
@router.get("/readiness")
def go_live_readiness(db: Session = Depends(get_db),
                      _: User = Depends(require_role("ADMIN"))):
    """
    What still needs an account the consultancy has to open, and exactly where to get it.

    Returns no secrets - only whether each setting has a value.
    """
    return readiness.report(db)


# ===================================================================  admissions cycles (C23)
class CycleApproveIn(BaseModel):
    """A reviewer's approval, with optional corrections to the machine's reading."""

    official_label: Optional[str] = None
    normalized: Optional[str] = None
    application_opens: Optional[date] = None
    application_closes: Optional[date] = None
    cycle_starts: Optional[date] = None
    cycle_ends: Optional[date] = None
    published_on: Optional[date] = None
    historical: bool = False
    #: The source states recruitment is paused. Recorded verbatim from the institution's own words;
    #: it is an availability fact, never an eligibility decision (Campaign 77).
    paused: bool = False
    note: str = ""
    #: The status the reviewer was shown; a stale decision is refused rather than applied.
    expected_status: Optional[str] = None


class CycleNoteIn(BaseModel):
    note: str = ""
    expected_status: Optional[str] = None


class CycleSupersedeIn(BaseModel):
    superseded_by_id: int
    note: str = ""


def _cycle_review_call(db: Session, user: User, action: str, fn, *args, **kwargs):
    from app.services import cycle_review

    try:
        result = fn(db, *args, **kwargs)
    except cycle_review.CycleReviewError as exc:
        db.rollback()
        raise HTTPException(exc.code, str(exc)) from None
    _audit(db, user, action, entity_type="admission_cycle", entity_id=result.get("id"),
           status=result.get("status"), label=result.get("official_label"),
           note=kwargs.get("note") or None)
    db.commit()
    return result


@router.get("/admissions/cycles")
def admissions_cycle_queue(status: str = "CANDIDATE", limit: int = Query(default=100, le=200),
                           db: Session = Depends(get_db),
                           user: User = Depends(require_role("DATA_MANAGER"))):
    """Cycle candidates awaiting review, with the evidence and source each one came from."""
    from app.services import cycle_review

    return cycle_review.queue(db, status=status, limit=limit)


@router.get("/admissions/cycles/institution/{university_id}")
def admissions_cycles_for_institution(university_id: int, db: Session = Depends(get_db),
                                      user: User = Depends(require_role("DATA_MANAGER"))):
    """Every cycle row for one institution - pending, verified, rejected - with its history."""
    from app.services import admissions, cycle_review

    return {"review": cycle_review.institution(db, university_id),
            "student_view": admissions.admissions_links(db, university_id)}


@router.post("/admissions/cycles/{cycle_id}/approve")
def admissions_cycle_approve(cycle_id: int, body: CycleApproveIn,
                             db: Session = Depends(get_db),
                             user: User = Depends(require_reviewer)):
    """Approve a cycle, optionally correcting its label or dates. Attributed to the reviewer."""
    from app.services import cycle_review

    return _cycle_review_call(
        db, user, "APPROVE_ADMISSION_CYCLE", cycle_review.approve, cycle_id,
        actor_email=user.email, note=body.note, official_label=body.official_label,
        normalized=body.normalized, application_opens=body.application_opens,
        application_closes=body.application_closes, cycle_starts=body.cycle_starts,
        cycle_ends=body.cycle_ends, published_on=body.published_on, historical=body.historical,
        paused=body.paused, expected_status=body.expected_status)


@router.post("/admissions/cycles/{cycle_id}/reject")
def admissions_cycle_reject(cycle_id: int, body: CycleNoteIn,
                            db: Session = Depends(get_db),
                            user: User = Depends(require_reviewer)):
    """Reject a candidate the evidence does not support. The row is kept, not deleted."""
    from app.services import cycle_review

    return _cycle_review_call(db, user, "REJECT_ADMISSION_CYCLE", cycle_review.reject, cycle_id,
                              actor_email=user.email, note=body.note)


@router.post("/admissions/cycles/{cycle_id}/historical")
def admissions_cycle_historical(cycle_id: int, body: CycleNoteIn,
                                db: Session = Depends(get_db),
                                user: User = Depends(require_reviewer)):
    """Mark a verified guide historical. It stays retrievable for historical questions."""
    from app.services import cycle_review

    return _cycle_review_call(db, user, "MARK_CYCLE_HISTORICAL", cycle_review.mark_historical,
                              cycle_id, actor_email=user.email, note=body.note,
                              expected_status=body.expected_status)


@router.post("/admissions/cycles/{cycle_id}/superseded")
def admissions_cycle_superseded(cycle_id: int, body: CycleSupersedeIn,
                                db: Session = Depends(get_db),
                                user: User = Depends(require_reviewer)):
    """Point an older guide at the newer verified cycle that replaced it."""
    from app.services import cycle_review

    return _cycle_review_call(db, user, "MARK_CYCLE_SUPERSEDED", cycle_review.mark_superseded,
                              cycle_id, superseded_by_id=body.superseded_by_id,
                              actor_email=user.email, note=body.note)


@router.post("/admissions/cycles/{cycle_id}/reverify")
def admissions_cycle_reverify(cycle_id: int, body: CycleNoteIn,
                              db: Session = Depends(get_db),
                              user: User = Depends(require_reviewer)):
    """Send a verified cycle back to the queue for another look at the official source."""
    from app.services import cycle_review

    return _cycle_review_call(db, user, "REQUEST_CYCLE_REVERIFICATION",
                              cycle_review.request_reverification, cycle_id,
                              actor_email=user.email, note=body.note)


@router.get("/admissions/monitor")
def admissions_monitor_status(db: Session = Depends(get_db),
                              user: User = Depends(require_role("DATA_MANAGER"))):
    """Monitoring state: registered sources, pending candidates, the last job and its cursor."""
    from app.services import monitor

    return monitor.summary(db)


@router.post("/admissions/monitor/run")
def admissions_monitor_run(limit: int = Query(default=5, ge=1, le=25),
                           discover: bool = False,
                           db: Session = Depends(get_db),
                           user: User = Depends(require_role("DATA_MANAGER"))):
    """Run one bounded monitoring pass now, without waiting for the schedule.

    The pass stops after ``limit`` sources and leaves a durable cursor, so this is safe to trigger
    from a free-tier instance that may be asleep when the schedule would have fired.
    """
    from app.services import monitor

    result = monitor.run_monitor(db, limit=limit, allow_discovery=discover)
    _audit(db, user, "RUN_ADMISSIONS_MONITOR", limit=limit, discover=discover,
           status=result.get("status"), checked=result.get("checked"))
    db.commit()
    return result


# -------------------------------------------------------------------- identity & email change
# Campaign 40. Email is a login identifier, so replacing it is a verified identity change, not a
# form field. These ADMIN-only routes inventory accounts, propose a change (pending + token to the
# new mailbox), and cancel one. The confirmation half is public (it is proved by the token, not a
# session) and lives in public.py. None of these routes changes a role, password, MFA or status.


class EmailChangeIn(BaseModel):
    email: str


def _identity_row(u: User) -> Dict[str, Any]:
    """Admin-facing identity metadata. Never includes a token or any secret."""
    status = identity.identity_status(u)
    return {
        "id": u.id,
        "email": u.email,
        "email_verified_at": S._dt(u.email_verified_at),
        "pending_email": u.pending_email,
        "pending_email_expires_at": S._dt(u.pending_email_expires_at),
        "pending_email_requested_by": u.pending_email_requested_by,
        "role": u.role,
        "is_active": u.is_active,
        "mfa_enrolled": bool(u.mfa_confirmed_at),
        "identity_status": status,
        "needs_attention": status != "verified",
    }


@router.get("/identity/accounts")
def identity_accounts(role: Optional[str] = None, status: Optional[str] = None,
                      needs_attention: bool = False, db: Session = Depends(get_db),
                      user: User = Depends(require_role("ADMIN"))):
    """Inventory accounts by identity state. Facts only - it never guesses which are 'placeholders'.

    ``identity_status`` is recorded, not inferred: ``verified`` (an address confirmed through the
    token flow), ``pending_verification`` (a proposal awaiting the new mailbox), or ``unverified``
    (no confirmed address). Which of those are *placeholders* is an owner judgement, not a domain guess.
    """
    stmt = select(User)
    if role:
        stmt = stmt.where(User.role == role)
    if status == "active":
        stmt = stmt.where(User.is_active.is_(True))
    elif status == "inactive":
        stmt = stmt.where(User.is_active.is_(False))
    rows = db.execute(stmt.order_by(User.id)).scalars().all()
    items = [_identity_row(u) for u in rows]
    if needs_attention:
        items = [i for i in items if i["needs_attention"]]
    return {
        "counts": {
            "total": len(rows),
            "needs_attention": sum(1 for u in rows if identity.identity_status(u) != "verified"),
            "pending": sum(1 for u in rows if u.pending_email),
            "unverified": sum(1 for u in rows if identity.identity_status(u) == "unverified"),
        },
        "items": items,
        "note": ("Each change is an individual, verified operation. There is no bulk email replace. "
                 "An address is only replaced after the new mailbox confirms a single-use token."),
    }


@router.get("/identity/accounts/{user_id}")
def identity_account(user_id: int, db: Session = Depends(get_db),
                     user: User = Depends(require_role("ADMIN"))):
    target = db.get(User, user_id)
    if not target:
        raise HTTPException(404, "User not found")
    return _identity_row(target)


@router.post("/identity/users/{user_id}/email-change")
def identity_start_email_change(user_id: int, body: EmailChangeIn,
                                db: Session = Depends(get_db),
                                user: User = Depends(require_role("ADMIN"))):
    """Propose a new email for one account. The current address stays authoritative until confirmed."""
    target = db.get(User, user_id)
    if not target:
        raise HTTPException(404, "User not found")
    from app.core.config import settings
    try:
        # The confirmation link emailed to the new mailbox must be an absolute URL on the public
        # site origin, or the recipient cannot click it (a bare "/verify-email?..." has no host).
        return identity.start_change(db, target=target, new_email=body.email, actor=user,
                                     base_url=settings.public_site_url)
    except identity.EmailChangeError as exc:
        code = 409 if exc.code in ("duplicate_email", "unchanged") else (
            429 if exc.code == "rate_limited" else 400)
        raise HTTPException(code, exc.message) from None


@router.delete("/identity/users/{user_id}/email-change")
def identity_cancel_email_change(user_id: int, db: Session = Depends(get_db),
                                 user: User = Depends(require_role("ADMIN"))):
    target = db.get(User, user_id)
    if not target:
        raise HTTPException(404, "User not found")
    try:
        return identity.cancel_change(db, target=target, actor=user)
    except identity.EmailChangeError as exc:
        raise HTTPException(409, exc.message) from None


@router.get("/coverage/destinations")
def destination_coverage(db: Session = Depends(get_db),
                         user: User = Depends(require_role("DATA_MANAGER"))):
    """Evidence-backed coverage for every destination scope, with explicit numerators/denominators.

    This is the reviewer's and owner's honest view of "how much of Scholara is actually evidenced?".
    It counts an institution as covered only when it carries an official institutional source, keeps
    Bangladesh evidence on its own axis, and always returns the denominator beside the count so the
    figure reads as "N of 17 scopes ..." rather than an unanchored percentage. It reads only.
    """
    return coverage.destination_coverage(db)
