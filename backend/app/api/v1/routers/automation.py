"""Authenticated external scheduler endpoint (Campaign 77).

``POST /internal/automation/google-run`` is called by a Google Apps Script time-driven trigger, not
by a browser. It wakes a sleeping Render instance, runs the maintenance jobs that are due, records
the run and returns a structured result. It is the operations counterpart of the in-process scheduler
and never touches evidence decisions - see ``app.services.automation`` for the security model and the
job allowlist.

The route fails closed: with no ``AUTOMATION_HMAC_SECRET`` configured it answers 503 and runs nothing,
so an unconfigured deployment is inert rather than an open maintenance backdoor.
"""
from __future__ import annotations

import json
import logging
from typing import Any, Dict

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.database import get_db
from app.services import automation, tasks

logger = logging.getLogger(__name__)

router = APIRouter(tags=["automation"])

TIMESTAMP_HEADER = "x-scholara-timestamp"
REQUEST_ID_HEADER = "x-scholara-request-id"
SIGNATURE_HEADER = "x-scholara-signature"


@router.post("/internal/automation/google-run")
async def google_run(request: Request, db: Session = Depends(get_db)) -> Dict[str, Any]:
    """Run the allowlisted maintenance jobs for one signed external request.

    The raw body is read and the signature verified over it before anything is parsed, so a body
    cannot be interpreted differently by the authenticator and the executor. Every refusal is
    returned as a small, category-tagged JSON error - never a stack trace, never the secret.
    """
    raw = await request.body()
    timestamp = request.headers.get(TIMESTAMP_HEADER, "")
    request_id = request.headers.get(REQUEST_ID_HEADER, "")
    signature = request.headers.get(SIGNATURE_HEADER, "")

    try:
        automation.verify_signature(
            secret=settings.automation_hmac_secret, timestamp=timestamp, request_id=request_id,
            body=raw, signature=signature,
            skew_seconds=settings.automation_hmac_skew_seconds)
    except automation.AutomationError as exc:
        logger.warning("automation request refused: %s", exc.category)
        raise HTTPException(exc.http_status,
                            {"error": str(exc), "category": exc.category}) from exc

    try:
        payload = json.loads(raw or b"{}")
    except json.JSONDecodeError:
        raise HTTPException(400, {"error": "body is not valid JSON",
                                 "category": "MALFORMED"}) from None

    requested = payload.get("tasks")
    if not isinstance(requested, list):
        raise HTTPException(400, {"error": "tasks must be a list", "category": "MALFORMED"})

    try:
        result = automation.run(
            db, execution_id=request_id, tasks=requested,
            jobs={name: tasks.JOBS[name] for name in automation.SAFE_TASKS
                  if name in tasks.JOBS},
        )
    except automation.AutomationError as exc:
        logger.warning("automation run refused: %s", exc.category)
        raise HTTPException(exc.http_status,
                            {"error": str(exc), "category": exc.category}) from exc

    result["last_success"] = automation.last_success(db)
    return result
