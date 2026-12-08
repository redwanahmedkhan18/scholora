"""Admissions *availability*: may an application be made at all right now?

**Why this is not eligibility.** Campaign 76 captured Coventry University's own Bangladesh page,
which says, in full, "Recruitment is currently paused." That sentence is not a judgement about
anybody's qualifications: a student with perfect grades cannot apply while recruitment is paused,
and a student who fails every threshold can still apply when it is open. The eligibility engine
answers "would this application succeed on the evidence"; this module answers "is there an
application to make". Mixing them would produce the worst possible answer — telling a Bangladeshi
applicant they are "not eligible" when the university has simply closed the route.

**What is allowed to set the state.**

* A `VERIFIED` claim in the verification register whose ``field_name`` is one of the availability
  fields — read through ``verification_policy``, so an approval that has aged out, gone into conflict
  or lost its source does not survive here.
* A reviewer-approved `AdmissionCycle` row, whose dates give OPEN / CLOSED / NOT_YET_ANNOUNCED.
* Nothing else. Absence of evidence is ``UNKNOWN``, never ``CLOSED``.

**Scope is preserved, never widened.** Coventry's sentence sits in the page's *Bangladesh* section,
so it establishes a paused route for applicants applying from Bangladesh and nothing more. It is
returned as a scoped state; a general question ("is Coventry open?") is told that the only
availability evidence we hold is Bangladesh-scoped, rather than being given the pause as a general
fact. This is the same discipline C71-5 applies to requirements, applied to availability.
"""
from __future__ import annotations

import re
from datetime import date, datetime, timezone
from typing import Any, Dict, List, Optional

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models.crm import DataVerification
from app.models.cycle import (
    CYCLE_CLOSED,
    CYCLE_HISTORICAL,
    CYCLE_OPEN,
    CYCLE_PAUSED,
    CYCLE_UPCOMING,
    META_VERIFIED,
    AdmissionCycle,
)
from app.services import cycles as cycles_mod

#: The five states a student is shown. Nothing else is invented.
STATE_OPEN = "OPEN"
STATE_PAUSED = "PAUSED"
STATE_CLOSED = "CLOSED"
STATE_NOT_YET_ANNOUNCED = "NOT_YET_ANNOUNCED"
STATE_UNKNOWN = "UNKNOWN"

STATES = (STATE_OPEN, STATE_PAUSED, STATE_CLOSED, STATE_NOT_YET_ANNOUNCED, STATE_UNKNOWN)

#: Register fields that state availability. ``bangladesh_admissions_status`` is the Campaign 76
#: field name; ``admissions_availability`` is the general one. Both are read the same way.
AVAILABILITY_FIELDS = ("admissions_availability", "bangladesh_admissions_status")

#: What each state means, in the student's words. Kept here so the API, the card and the assistant
#: cannot drift into three different phrasings of the same fact.
STATE_LABEL = {
    STATE_OPEN: "Applications are open",
    STATE_PAUSED: "Recruitment is temporarily paused",
    STATE_CLOSED: "Applications are closed for this intake",
    STATE_NOT_YET_ANNOUNCED: "The next intake has not been announced",
    STATE_UNKNOWN: "Current availability could not be verified",
}

#: Why a state is unknown. A caller must be able to say which of these it is.
REASON_NO_EVIDENCE = "NO_AVAILABILITY_EVIDENCE"
REASON_UNREVIEWED = "CAPTURED_NOT_REVIEWED"
REASON_OUTDATED = "EVIDENCE_OUTDATED"
REASON_CONFLICTING = "SOURCES_DISAGREE"
REASON_NOT_COMPARABLE = "NOT_APPLICABLE_TO_APPLICANT"
#: The page wording changed after the reviewer approved it (Campaign 77). Distinct from
#: REASON_OUTDATED because the remedy is different: an aged approval needs a refresh, whereas a
#: changed passage needs someone to read the *new* words before it may be presented again.
REASON_PASSAGE_CHANGED = "PASSAGE_CHANGED"

#: Deliberately narrow patterns. A page saying "applications for the September intake closed on 30
#: June" is CLOSED, not PAUSED; only an institution stopping recruitment produces PAUSED.
_PAUSED = re.compile(
    r"\b(?:recruitment|applications?|admissions?|intake|enrol?ment)\b[^.]{0,80}?"
    r"\b(?:currently\s+)?(?:paused|suspended|on\s+hold|temporarily\s+closed)\b"
    r"|\b(?:paused|suspended|on\s+hold)\b[^.]{0,40}?\b(?:recruitment|applications?|admissions?)\b",
    re.I)
_CLOSED = re.compile(
    r"\bapplications?\s+(?:are\s+|is\s+)?(?:now\s+)?closed\b|\badmissions?\s+closed\b"
    r"|\bno\s+longer\s+accepting\b|\bclosed\s+for\s+(?:the\s+)?(?:20\d\d|entry|intake)",
    re.I)
_OPEN = re.compile(
    r"\bapplications?\s+(?:are\s+|is\s+)?(?:now\s+)?open\b|\bnow\s+accepting\s+applications?\b"
    r"|\baccepted?\s+for\s+(?:the\s+)?(?:20\d\d|entry|intake)",
    re.I)
_NOT_ANNOUNCED = re.compile(
    r"\b(?:next|following)\s+(?:intake|round|cycle|entry)\b[^.]{0,80}?\b(?:not\s+yet\s+"
    r"(?:been\s+)?announced|has\s+not\s+been\s+announced|to\s+be\s+(?:confirmed|announced)|"
    r"will\s+be\s+announced)\b", re.I)


def classify_statement(text: Optional[str]) -> Optional[str]:
    """Read an institution's own sentence into a state, or ``None`` when it states none.

    PAUSED is tested first and loses to nothing: "recruitment is currently paused, applications
    were closed in June" is a pause, and a narrower reading would under-report it.
    """
    text = (text or "").strip()
    if not text:
        return None
    if _PAUSED.search(text):
        return STATE_PAUSED
    if _NOT_ANNOUNCED.search(text):
        return STATE_NOT_YET_ANNOUNCED
    if _CLOSED.search(text):
        return STATE_CLOSED
    if _OPEN.search(text):
        return STATE_OPEN
    return None


def _claim_state(row: DataVerification) -> Dict[str, Any]:
    """Whether one availability claim may be presented today, and as what."""
    from app.core import verification_policy as policy

    decision = policy.evaluate({
        "confidence": (row.status or ""),
        "verified_at": row.verified_at,
        "verified_by": row.verified_by,
        "source_url": row.source_url,
        "source_type": row.source_type,
        "review_due_at": row.review_due_at,
        # Campaign 77: the approval is bound to the passage a reviewer read. Omitting these would
        # let a changed page keep its old approval here even though the policy refuses it elsewhere.
        "reviewed_evidence_hash": row.reviewed_evidence_hash,
        "evidence_text_hash": row.evidence_text_hash,
    })
    if decision.usable:
        state = classify_statement(row.evidence_excerpt) or classify_statement(row.field_value)
        return {"usable": True, "state": state, "reason": "VERIFIED" if state else "NO_STATE_IN_WORDS"}
    if decision.reason in (policy.REASON_CONFLICTING,):
        return {"usable": False, "state": None, "reason": REASON_CONFLICTING}
    if decision.reason == policy.REASON_PASSAGE_CHANGED:
        return {"usable": False, "state": None, "reason": REASON_PASSAGE_CHANGED}
    if decision.reason in (policy.REASON_STALE, policy.REASON_REVIEW_OVERDUE):
        return {"usable": False, "state": None, "reason": REASON_OUTDATED}
    return {"usable": False, "state": None, "reason": REASON_UNREVIEWED}


def _claims(db: Session, entity_type: str, entity_id: int) -> List[DataVerification]:
    return list(db.execute(
        select(DataVerification)
        .where(DataVerification.entity_type == entity_type,
               DataVerification.entity_id == entity_id,
               DataVerification.field_name.in_(AVAILABILITY_FIELDS))
        .order_by(DataVerification.updated_at.desc(), DataVerification.id.desc())
    ).scalars().all())


def _cycle_state(db: Session, *, university_id: int, program_id: Optional[int],
                 today: Optional[date] = None) -> Optional[Dict[str, Any]]:
    """The best reviewer-approved cycle row for this entity, as an availability reading."""
    stmt = select(AdmissionCycle).where(AdmissionCycle.status == META_VERIFIED)
    rows = [r for r in db.execute(stmt).scalars().all()
            if (r.entity_type == "university" and r.entity_id == university_id)
            or (program_id is not None and r.entity_type == "program" and r.entity_id == program_id)]
    if not rows:
        return None
    # A paused cycle outranks an open one: an institution that paused recruitment has not opened it.
    paused = [r for r in rows if (r.lifecycle or "").upper() == CYCLE_PAUSED]
    row = paused[0] if paused else rows[0]
    lifecycle = (row.lifecycle or "").upper()
    if lifecycle == CYCLE_PAUSED:
        state = STATE_PAUSED
    elif lifecycle == CYCLE_HISTORICAL:
        state = STATE_NOT_YET_ANNOUNCED
    elif (row.lifecycle or "").upper() in (CYCLE_OPEN, CYCLE_CLOSED, CYCLE_UPCOMING):
        derived = cycles_mod.lifecycle_from_dates(
            row.application_opens, row.application_closes, today=today,
            cycle_ends=row.cycle_ends,
            explicitly_historical=lifecycle == CYCLE_HISTORICAL)
        state = {CYCLE_OPEN: STATE_OPEN, CYCLE_CLOSED: STATE_CLOSED,
                 CYCLE_UPCOMING: STATE_NOT_YET_ANNOUNCED}.get(derived, STATE_UNKNOWN)
    else:
        state = STATE_UNKNOWN
    return {
        "state": state,
        "intake": row.intake or row.official_label,
        "opens": row.application_opens.isoformat() if row.application_opens else None,
        "closes": row.application_closes.isoformat() if row.application_closes else None,
        "source_url": row.source_url,
        "reviewed_by": row.reviewed_by,
        "reviewed_at": row.reviewed_at.isoformat() if row.reviewed_at else None,
        "evidence_excerpt": row.evidence_excerpt,
        "origin": "ADMISSION_CYCLE",
    }


def availability(db: Session, *, university_id: int, programme_id: Optional[int] = None,
                 applicant_country_iso2: Optional[str] = None,
                 today: Optional[date] = None) -> Dict[str, Any]:
    """The availability reading for one institution (and optionally one programme).

    Returns a *scoped* answer. When every piece of evidence we hold is scoped to an applicant
    country, ``state`` stays ``UNKNOWN`` for a general question and the scoped reading is returned
    in ``scoped_states`` — so a Bangladesh-scoped pause is never generalised to all applicants, and
    is never hidden from a Bangladeshi applicant either.
    """
    wanted = (applicant_country_iso2 or "").strip().upper() or None
    claims = _claims(db, "university", university_id)
    if programme_id is not None:
        claims = _claims(db, "program", programme_id) + claims

    applicable: List[Dict[str, Any]] = []
    withheld: List[Dict[str, Any]] = []
    scoped: List[Dict[str, Any]] = []
    for row in claims:
        reading = _claim_state(row)
        scope = (row.evidence_scope or "").strip()
        scope_iso2 = _scope_iso2(db, scope)
        entry = {
            "claim_id": row.id,
            "claim_field": row.field_name,
            "state": reading["state"],
            "scope": scope or None,
            "scope_iso2": scope_iso2,
            "source_url": row.source_url,
            "source_type": row.source_type,
            "verified_at": row.verified_at.isoformat() if row.verified_at else None,
            "verified_by": row.verified_by,
            "evidence_excerpt": row.evidence_excerpt,
            "evidence_location": row.evidence_location,
            "evidence_text_hash": row.evidence_text_hash,
            "reason": reading["reason"],
            "origin": "VERIFICATION_REGISTER",
        }
        if not reading["usable"]:
            withheld.append(entry)
            continue
        if scope_iso2 and scope_iso2 not in ("GLOBAL", "ALL", "INTERNATIONAL"):
            entry["applies_to"] = f"applicants applying from {scope}"
            scoped.append(entry)
            if wanted == scope_iso2:
                applicable.append(entry)
            continue
        entry["applies_to"] = "all applicants"
        applicable.append(entry)

    cycle = _cycle_state(db, university_id=university_id, program_id=programme_id, today=today)
    if cycle is not None:
        applicable.append({**cycle, "claim_id": None, "applies_to": "all applicants"})

    # Precedence: PAUSED beats OPEN beats CLOSED beats NOT_YET_ANNOUNCED. A pause is the strongest
    # statement an institution can make about a route, and an "applications open" line elsewhere on
    # the same site does not undo it.
    order = {STATE_PAUSED: 0, STATE_OPEN: 1, STATE_CLOSED: 2, STATE_NOT_YET_ANNOUNCED: 3}
    usable = [entry for entry in applicable if entry.get("state") in order]
    usable.sort(key=lambda e: order[e["state"]])
    chosen = usable[0] if usable else None

    if chosen is not None:
        state, reason = chosen["state"], "VERIFIED_EVIDENCE"
        evidence = chosen
    elif withheld:
        state = STATE_UNKNOWN
        reason = _worst_reason(withheld)
        evidence = withheld[0]
    else:
        state = STATE_UNKNOWN
        reason = REASON_NO_EVIDENCE
        evidence = None

    return {
        "state": state,
        "label": STATE_LABEL[state],
        "reason": reason,
        "scope": {
            "institution_id": university_id,
            "programme_id": programme_id,
            "applicant_country_iso2": wanted,
            "evidence_scope": (evidence or {}).get("scope"),
        },
        "evidence": evidence,
        "scoped_states": scoped,
        "withheld": withheld,
        "checked_at": datetime.now(timezone.utc).replace(tzinfo=None).isoformat() + "Z",
        "is_academic_verdict": False,
        "note": ("Availability is not eligibility: a paused or closed route says nothing about whether "
                 "an application would succeed on its merits."),
    }


#: Names that appear in a page's country sections but not verbatim in the countries table.
_SCOPE_ALIASES = {
    "bangladesh": "BD", "bd": "BD", "united kingdom": "GB", "uk": "GB", "great britain": "GB",
    "england": "GB", "scotland": "GB-SCT", "united states": "US", "usa": "US", "us": "US",
    "united arab emirates": "AE", "uae": "AE", "south korea": "KR", "korea": "KR",
    "saudi arabia": "SA", "new zealand": "NZ", "sri lanka": "LK", "nepal": "NP",
    "pakistan": "PK", "india": "IN", "nigeria": "NG", "kenya": "KE",
}


def _scope_iso2(db: Optional[Session], scope: str) -> Optional[str]:
    """The ISO 3166-1 alpha-2 code an evidence scope names, or None when it names no country.

    A scope is whatever the publisher's section heading said. Reading the countries table rather
    than hard-coding keeps one vocabulary in the product; the alias map covers the wording that
    institutions actually use ("UK", "Scotland", "Korea").
    """
    text = (scope or "").strip().lower()
    if not text:
        return None
    if text in ("global", "international", "all", "all international"):
        return "GLOBAL"
    if text in _SCOPE_ALIASES:
        return _SCOPE_ALIASES[text]
    if db is not None:
        from app.models.education import Country

        row = db.execute(select(Country).where(func.lower(Country.name) == text)).scalars().first()
        if row is not None and row.iso2:
            return row.iso2.upper()
    return None


def _worst_reason(withheld: List[Dict[str, Any]]) -> str:
    for wanted in (REASON_CONFLICTING, REASON_PASSAGE_CHANGED, REASON_OUTDATED, REASON_UNREVIEWED):
        if any(entry.get("reason") == wanted for entry in withheld):
            return wanted
    return REASON_UNREVIEWED


def answer_text(university_name: str, reading: Dict[str, Any]) -> str:
    """One sentence a student reads. Never an eligibility statement, never a probability."""
    state = reading["state"]
    if state == STATE_PAUSED:
        return (f"{university_name} currently states that recruitment is paused"
                f"{_scope_phrase(reading)}, so there is no application to make at the moment. "
                f"This is an availability fact, not a judgement about your qualifications.")
    if state == STATE_OPEN:
        return (f"{university_name} currently states that applications are open"
                f"{_scope_phrase(reading)}. Whether an application would succeed still depends on "
                f"the requirements, which are checked separately.")
    if state == STATE_CLOSED:
        return (f"{university_name}'s published dates put applications closed for this intake"
                f"{_scope_phrase(reading)}.")
    if state == STATE_NOT_YET_ANNOUNCED:
        return (f"{university_name} has not yet announced the next intake{_scope_phrase(reading)}, "
                f"so we cannot tell you whether applications are open.")
    scoped = reading.get("scoped_states") or []
    if scoped:
        scope = scoped[0].get("scope") or "one applicant country"
        return (f"We hold an availability statement for {university_name} that applies only to "
                f"applicants from {scope}, and nothing that covers every applicant. For your own "
                f"situation a counselor should confirm the current status.")
    if reading.get("reason") == REASON_CONFLICTING:
        return (f"Our records disagree about whether {university_name} is currently accepting "
                f"applications, so no answer is given until a reviewer resolves it.")
    if reading.get("reason") == REASON_PASSAGE_CHANGED:
        return (f"The page our evidence for {university_name} came from has changed since a reviewer "
                f"approved it, so we cannot answer until someone reads the new wording.")
    if reading.get("reason") == REASON_OUTDATED:
        return (f"The availability evidence we hold for {university_name} is out of date, so we "
                f"cannot say whether applications are open today.")
    return (f"We do not hold verified evidence about whether {university_name} is currently "
            f"accepting applications, so we will not guess. A counselor can confirm it.")


def _scope_phrase(reading: Dict[str, Any]) -> str:
    scope = ((reading.get("evidence") or {}).get("applies_to") or "").strip()
    if scope and scope.startswith("applicants"):
        return f" for {scope}"
    return ""


__all__ = ["STATE_OPEN", "STATE_PAUSED", "STATE_CLOSED", "STATE_NOT_YET_ANNOUNCED", "STATE_UNKNOWN",
           "STATES", "STATE_LABEL", "AVAILABILITY_FIELDS", "classify_statement", "availability",
           "answer_text", "REASON_NO_EVIDENCE", "REASON_UNREVIEWED", "REASON_OUTDATED",
           "REASON_CONFLICTING", "REASON_PASSAGE_CHANGED"]
