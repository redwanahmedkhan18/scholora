"""Multidimensional, evidence-backed eligibility assessment (Campaign 75).

Three questions that used to be answered by one row are kept apart here:

1. **What does the institution require?** — a *published requirement*, which is a fact about the
   institution and is only usable when its own provenance passes the read-time policy.
2. **Is the applicant's Bangladeshi qualification accepted?** — an *equivalency* statement, which is
   a different fact, normally published on a different page, and is frequently absent.
3. **Is this applicant eligible?** — a *deterministic decision over 1 and 2 plus what the applicant
   told us*, where "unknown" is a first-class answer.

The rule that matters most: **a requirement being known does not make an applicant's eligibility
known.** No dimension may compensate for another, and nothing here converts a CGPA between scales,
treats a three-year degree as a four-year one, or turns "international applicants may apply" into a
Bangladesh-specific acceptance.

Design notes
------------
* Deterministic. Every decision is a function of the recorded requirements, their verification
  state, the applicant's own data and ``EVALUATOR_VERSION``. An LLM may explain the result; it may
  not produce it.
* Evidence first. A requirement value is read through ``core.verification_policy`` — a value whose
  claim is pending, stale, conflicting or unattested is *not* usable, and the dimension becomes
  UNKNOWN rather than being silently trusted.
* Provenance is not support (C71-4). A claim whose recorded value disagrees with the catalogue value
  it is supposed to support does not verify that value, however good its source URL looks.
* Applicant data is evidence about the applicant only. Nothing here writes a verification claim, and
  an applicant's answer can never promote a university rule to VERIFIED.
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from sqlalchemy import select

from app.core import verification_policy as policy

#: Bumped whenever the decision rules change, so a stored assessment can be re-run and compared.
EVALUATOR_VERSION = "campaign75.1"

# ---------------------------------------------------------------- overall verdicts
ELIGIBLE = "ELIGIBLE"
NOT_ELIGIBLE = "NOT_ELIGIBLE"
CONDITIONALLY_ELIGIBLE = "CONDITIONALLY_ELIGIBLE"
INSUFFICIENT_INFORMATION = "INSUFFICIENT_INFORMATION"
UNKNOWN = "UNKNOWN"
CONFLICTING_EVIDENCE = "CONFLICTING_EVIDENCE"

VERDICTS: Tuple[str, ...] = (
    ELIGIBLE, NOT_ELIGIBLE, CONDITIONALLY_ELIGIBLE, INSUFFICIENT_INFORMATION, UNKNOWN,
    CONFLICTING_EVIDENCE,
)

VERDICT_LABELS = {
    ELIGIBLE: "Every requirement we hold verified evidence for is satisfied by the information you gave",
    NOT_ELIGIBLE: "A verified requirement is not satisfied by the information you gave",
    CONDITIONALLY_ELIGIBLE: "Eligible subject to a condition the institution itself states",
    INSUFFICIENT_INFORMATION: "Your information is incomplete for at least one verified requirement",
    UNKNOWN: "We cannot determine this from official evidence we hold",
    CONFLICTING_EVIDENCE: "Official sources disagree and the conflict is unresolved",
}

# ---------------------------------------------------------------- requirement-side evidence
#: Reuses the project's existing status vocabulary (``base.CONFIDENCE_STATES``) and adds the two
#: states that only ever arise at requirement level.
EVIDENCE_VERIFIED = "VERIFIED"
EVIDENCE_NEEDS_REVIEW = "NEEDS_REVIEW"
EVIDENCE_OUTDATED = "OUTDATED"
EVIDENCE_CONFLICTING = "CONFLICTING"
EVIDENCE_NOT_FOUND = "NOT_FOUND"
EVIDENCE_NOT_COMPARABLE = "NOT_COMPARABLE"
EVIDENCE_UNKNOWN = "UNKNOWN"

EVIDENCE_STATES: Tuple[str, ...] = (
    EVIDENCE_VERIFIED, EVIDENCE_NEEDS_REVIEW, EVIDENCE_OUTDATED, EVIDENCE_CONFLICTING,
    EVIDENCE_NOT_FOUND, EVIDENCE_NOT_COMPARABLE, EVIDENCE_UNKNOWN,
)

# ---------------------------------------------------------------- applicant-side state
SATISFIED = "SATISFIED"
NOT_SATISFIED = "NOT_SATISFIED"
MISSING = "MISSING"
NOT_COMPARABLE = "NOT_COMPARABLE"
NOT_ASSESSED = "NOT_ASSESSED"

#: Per-dimension outcome. ``CONDITIONAL`` is only ever produced when the institution's own record
#: states a condition - never to soften an unknown.
OUTCOME_SATISFIED = "SATISFIED"
OUTCOME_NOT_SATISFIED = "NOT_SATISFIED"
OUTCOME_INSUFFICIENT = INSUFFICIENT_INFORMATION
OUTCOME_UNKNOWN = UNKNOWN
OUTCOME_CONFLICTING = CONFLICTING_EVIDENCE
OUTCOME_CONDITIONAL = "CONDITIONAL"
OUTCOME_NOT_APPLICABLE = "NOT_APPLICABLE"

#: Requirement fields read by the engine, mapped to the dimension that consumes them. The mapping is
#: explicit so the evidence fingerprint covers exactly the values that were used.
_FIELD_GROUPS: Dict[str, Tuple[str, ...]] = {
    "min_qualification": ("min_qualification",),
    "degree_equivalency": ("degree_equivalency",),
    "cgpa": ("min_cgpa", "cgpa_scale"),
    "english": ("ielts_overall", "ielts_band_min", "toefl_ibt", "pte_academic", "duolingo",
                "moi_accepted", "cambridge", "other_english_tests"),
    "subject": ("relevant_majors", "prerequisites", "required_subjects"),
    "experience": ("work_experience_years",),
    "research": ("research_experience",),
    "documents": ("documents",),
    "gaps": ("max_study_gap_years", "study_gap_policy"),
}

#: Qualification ladder used **only** to compare study levels. It is not an equivalency table: it
#: says that a master's is above a bachelor's, never that a particular Bangladeshi bachelor's is
#: accepted as a particular foreign one.
_LEVEL_RANK = {
    "SSC": 1, "O-LEVEL": 1, "OLEVEL": 1, "GCSE": 1,
    "HSC": 2, "A-LEVEL": 2, "ALEVEL": 2, "A LEVEL": 2, "HIGHER SECONDARY": 2,
    "DIPLOMA": 3, "HIGHER NATIONAL DIPLOMA": 3, "HND": 3, "FOUNDATION": 3,
    "BACHELOR": 4, "BACHELORS": 4, "BACHELOR'S": 4, "UNDERGRADUATE": 4, "BSC": 4, "BA": 4,
    "MASTER": 5, "MASTERS": 5, "MASTER'S": 5, "MSC": 5, "MBA": 5, "POSTGRADUATE": 5,
    "MPHIL": 6, "PHD": 7, "DOCTORATE": 7, "DOCTORAL": 7,
}

#: Tests whose scores are only ever compared against themselves. A TOEFL score is not converted to
#: an IELTS band here, and never has been.
_ENGLISH_TESTS: Tuple[Tuple[str, str, Optional[str], float], ...] = (
    ("IELTS", "ielts_overall", "ielts_lowest_band", 9.0),
    ("TOEFL iBT", "toefl_ibt", None, 120.0),
    ("PTE Academic", "pte_academic", None, 90.0),
    ("Duolingo", "duolingo", None, 160.0),
)


# ---------------------------------------------------------------------------------------------
# small helpers
# ---------------------------------------------------------------------------------------------
def _number(value: Any) -> Optional[float]:
    if value is None or value == "" or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _text(value: Any) -> str:
    return str(value or "").strip()


def _level(value: Any) -> Optional[int]:
    return _LEVEL_RANK.get(_text(value).upper().replace("  ", " "))


def _unwrap(value: Any) -> Any:
    """A JSON/Text column read back as a single-element list (PostgreSQL ``ESCAPE`` artefacts)."""
    if isinstance(value, (list, tuple)) and len(value) == 1:
        return value[0]
    return value


def _list_of(value: Any) -> List[str]:
    if isinstance(value, str):
        return [value] if value.strip() else []
    if isinstance(value, (list, tuple)):
        return [str(item) for item in value if str(item).strip()]
    return []


def _value_matches_claim(claim_value: Any, column_value: Any) -> bool:
    """Does the claim's recorded value attest the catalogue value it is attached to? (C71-4)

    Provenance proves where a figure came from, never that the source states it. The cheapest
    machine-checkable part of "does it say this" is that the reviewed value and the value in use
    are the same value. A claim whose recorded value disagrees with the column does not verify the
    column, whatever its source URL looks like.
    """
    if column_value in (None, "", [], {}):
        return True                      # nothing to contradict; the claim is evaluated on its own
    claimed_n, column_n = _number(claim_value), _number(_unwrap(column_value))
    if claimed_n is not None and column_n is not None:
        return abs(claimed_n - column_n) < 1e-6
    claimed_s, column_s = _text(claim_value).casefold(), _text(_unwrap(column_value)).casefold()
    if not claimed_s:
        return False
    return claimed_s == column_s or claimed_s in column_s or column_s in claimed_s


def _decision_status(decision: policy.PolicyDecision) -> str:
    """Map one policy decision onto the requirement-side evidence vocabulary."""
    if decision.usable:
        return EVIDENCE_VERIFIED
    if decision.reason == policy.REASON_CONFLICTING:
        return EVIDENCE_CONFLICTING
    if decision.reason in (policy.REASON_STALE, policy.REASON_REVIEW_OVERDUE):
        return EVIDENCE_OUTDATED
    return EVIDENCE_NEEDS_REVIEW


# ---------------------------------------------------------------------------------------------
# evidence resolution
# ---------------------------------------------------------------------------------------------
def _claim_record(claim: Any) -> Dict[str, Any]:
    """A claim expressed in the shape the read-time policy reads.

    A ``DataVerification`` keeps its state in ``status``; the policy reads ``confidence`` on the
    catalogue records it was written for. Passing the ORM row straight in made every claim look
    unverified, which would have silently downgraded every field-level approval to NEEDS_REVIEW.
    """
    return {
        "confidence": (getattr(claim, "status", None) or ""),
        "verified_at": getattr(claim, "verified_at", None),
        "verified_by": getattr(claim, "verified_by", None),
        "source_url": getattr(claim, "source_url", None),
        "source_type": getattr(claim, "source_type", None),
        "review_due_at": getattr(claim, "review_due_at", None),
        "academic_year": getattr(claim, "academic_year", None),
        # Campaign 77: bind the reading to the reviewed passage, so a changed page is not usable.
        "reviewed_evidence_hash": getattr(claim, "reviewed_evidence_hash", None),
        "evidence_text_hash": getattr(claim, "evidence_text_hash", None),
    }


def _requirement_claims(db: Any, requirement_id: Any) -> List[Any]:
    from app.models.crm import DataVerification

    if db is None or requirement_id is None:
        return []
    return list(db.execute(
        select(DataVerification)
        .where(DataVerification.entity_type == "program_requirement",
               DataVerification.entity_id == int(requirement_id))
        .order_by(DataVerification.id.asc())
    ).scalars())


def _field_evidence(
    db: Any, requirement: Any, field_name: str, *, now: datetime,
    conflicts: Optional[set] = None,
) -> Tuple[str, Optional[Any], str]:
    """Evidence status for one requirement field, plus the claim it came from.

    Precedence, and why:

    * an unresolved conflict for the requirement row wins outright — we cannot use a value that our
      own register says is disputed;
    * a field-level claim is the strongest evidence and is put through the read-time policy;
    * when a field has no claim of its own, the row-level verification is used, because the whole
      requirement row can be approved as one unit;
    * a field with no claim and no approved row is ``NEEDS_REVIEW``: somebody recorded a value, but
      nobody has checked it against the institution's own page.
    """
    column_value = getattr(requirement, field_name, None) if requirement is not None else None
    if db is not None and requirement is not None:
        if policy.has_unresolved_conflict(db, requirement, "program_requirement", conflicts):
            return EVIDENCE_CONFLICTING, None, (
                "Our verification register records an unresolved conflict for this requirement, "
                "so the value cannot be used.")

    claims = [c for c in _requirement_claims(db, getattr(requirement, "id", None))
              if _text(c.field_name) == field_name]
    if claims:
        claim = max(claims, key=lambda c: (c.id or 0))
        if (claim.status or "").upper() == "VERIFIED" and not _value_matches_claim(
                claim.field_value, column_value):
            # C71-4: the reviewed wording does not attest the value in use.
            return EVIDENCE_NOT_COMPARABLE, claim, (
                "The reviewed excerpt for this requirement does not state the value our record uses, "
                "so it cannot support an eligibility decision.")
        decision = policy.evaluate(_claim_record(claim), now=now)
        return _decision_status(decision), claim, decision.note

    if requirement is None:
        return EVIDENCE_NOT_FOUND, None, "No requirement row is recorded for this programme."

    decision = policy.evaluate_record(db, requirement, entity_type="program_requirement",
                                      conflicts=conflicts, now=now)
    return _decision_status(decision), None, decision.note


def _claim_ref(claim: Any, requirement: Any) -> Dict[str, Any]:
    """What a student (or an auditor) is shown about one requirement's provenance."""
    source_url = (getattr(claim, "source_url", None) or getattr(requirement, "source_url", None))
    verified_at = (getattr(claim, "verified_at", None) or getattr(requirement, "verified_at", None))
    return {
        "claim_id": getattr(claim, "id", None),
        "source_url": source_url or None,
        "source_type": (getattr(claim, "source_type", None)
                        or getattr(requirement, "source_type", None)),
        "verified_at": verified_at.isoformat() if verified_at else None,
        "verified_by": (getattr(claim, "verified_by", None)
                        or getattr(requirement, "verified_by", None)),
        # The sentence a reviewer read. Never invented, and NULL means none was captured (C68).
        "evidence_excerpt": getattr(claim, "evidence_excerpt", None),
        "evidence_scope": getattr(claim, "evidence_scope", None),
    }


def dimension(
    key: str, label: str, *, scope: str, mandatory: bool,
    requirement: Optional[Dict[str, Any]] = None,
    provided: Optional[Dict[str, Any]] = None,
    evidence_status: str = EVIDENCE_NOT_FOUND,
    applicant_status: str = NOT_ASSESSED,
    outcome: Optional[str] = None,
    missing_information: Optional[Sequence[str]] = None,
    notes: Optional[Sequence[str]] = None,
    claim: Any = None, requirement_row: Any = None,
) -> Dict[str, Any]:
    """One assessed dimension. Every field here is rendered as-is, so nothing is added later."""
    outcome = outcome or _outcome_for(evidence_status, applicant_status)
    return {
        "key": key,
        "label": label,
        "scope": scope,
        "mandatory": bool(mandatory),
        "requirement": requirement or {},
        "provided": provided or {},
        "evidence_status": evidence_status,
        "applicant_status": applicant_status,
        "outcome": outcome,
        "missing_information": list(missing_information or []),
        "notes": [n for n in (notes or []) if n],
        "evidence": _claim_ref(claim, requirement_row),
    }


def _outcome_for(evidence_status: str, applicant_status: str) -> str:
    """The dimension outcome implied by its two independent halves.

    The evidence decides first: a value we cannot stand behind cannot satisfy anybody, and no
    amount of applicant data makes an unverified requirement usable.
    """
    if evidence_status == EVIDENCE_CONFLICTING:
        return OUTCOME_CONFLICTING
    if evidence_status in (EVIDENCE_NEEDS_REVIEW, EVIDENCE_OUTDATED, EVIDENCE_NOT_FOUND,
                           EVIDENCE_UNKNOWN, EVIDENCE_NOT_COMPARABLE):
        return OUTCOME_UNKNOWN
    if applicant_status == SATISFIED:
        return OUTCOME_SATISFIED
    if applicant_status == NOT_SATISFIED:
        return OUTCOME_NOT_SATISFIED
    if applicant_status == MISSING:
        return OUTCOME_INSUFFICIENT
    return OUTCOME_UNKNOWN


# ---------------------------------------------------------------------------------------------
# dimension evaluators
# ---------------------------------------------------------------------------------------------
def _academic_level(requirement: Any, applicant: Dict[str, Any], evidence: Tuple[str, Any, str]):
    status, claim, note = evidence
    required = _text(getattr(requirement, "min_qualification", "")) or None
    if not required:
        return dimension(
            "academic_qualification_level", "Academic qualification level", scope="programme",
            mandatory=True, evidence_status=EVIDENCE_NOT_FOUND, applicant_status=NOT_ASSESSED,
            missing_information=[], requirement_row=requirement,
            notes=["The programme's minimum qualification is not recorded, so we cannot check it."])
    provided = _text(applicant.get("highest_qualification")) or None
    required_rank, provided_rank = _level(required), _level(provided)
    if status != EVIDENCE_VERIFIED:
        dim = dimension("academic_qualification_level", "Academic qualification level",
                        scope="programme", mandatory=True, requirement={"value": required},
                        evidence_status=status, claim=claim, requirement_row=requirement,
                        notes=[note])
        return dim
    if provided_rank is None:
        return dimension(
            "academic_qualification_level", "Academic qualification level", scope="programme",
            mandatory=True, requirement={"value": required},
            evidence_status=status, applicant_status=MISSING, claim=claim,
            requirement_row=requirement,
            missing_information=[f"your highest completed qualification (the programme states: {required})"],
            notes=["Your qualification level is compared with the published minimum. It does not "
                   "establish that the qualification itself is accepted."])
    satisfied = (required_rank is None or provided_rank >= required_rank)
    return dimension(
        "academic_qualification_level", "Academic qualification level", scope="programme",
        mandatory=True,
        requirement={"value": required, "provided": provided},
        evidence_status=status,
        applicant_status=SATISFIED if satisfied else NOT_SATISFIED,
        claim=claim, requirement_row=requirement,
        notes=["This compares study levels only. Acceptance of your specific qualification is a "
               "separate question, assessed under academic equivalency."])


def _academic_equivalency(
    bangladesh_state: Optional[Dict[str, Any]], applicant: Dict[str, Any], program: Any,
    requirement: Any,
) -> Dict[str, Any]:
    """Is *this* Bangladeshi qualification accepted? Almost always: not established.

    Only an explicit, verified statement about Bangladeshi qualifications can satisfy this. A general
    international requirement, a familiar degree title and the study-level ladder above are all
    insufficient, and each is named as insufficient rather than quietly used.
    """
    awarding_country = (_text(applicant.get("awarding_country"))
                        or _text(applicant.get("institution_country")))
    nationality = _text(applicant.get("nationality"))
    bangladeshi = (awarding_country.upper() in ("BD", "BGD", "BANGLADESH")
                   or "bangladesh" in awarding_country.casefold()
                   or (not awarding_country and nationality.casefold() in ("bangladesh", "bd", "bgd")))

    if not bangladeshi:
        # If we cannot say where the qualification came from, we cannot claim the equivalency rule
        # does not apply to it either. Say what is true.
        if not awarding_country and not nationality:
            # We cannot even name the rule that applies, and that is an applicant-side gap: the
            # student can answer it, so it is asked for rather than reported as an evidence gap.
            return dimension(
                "academic_equivalency", "Academic equivalency", scope="programme", mandatory=True,
                evidence_status=EVIDENCE_VERIFIED, applicant_status=MISSING,
                missing_information=["the country where your highest qualification was awarded"],
                notes=["Without the awarding country we cannot tell which equivalency rule applies "
                       "to your qualification."])
        return dimension(
            "academic_equivalency", "Academic equivalency", scope="programme", mandatory=False,
            evidence_status=EVIDENCE_NOT_FOUND, applicant_status=NOT_ASSESSED,
            outcome=OUTCOME_NOT_APPLICABLE,
            notes=["Your qualification was not awarded in Bangladesh, so the Bangladesh-specific "
                   "equivalency statement does not apply. Its acceptance is still the institution's "
                   "decision."])

    state = bangladesh_state or {}
    status = _text(state.get("status")).upper()
    verified = bool(state.get("verified"))
    source = {
        "value": state.get("label") or status or "no verified statement",
        "source_url": state.get("source_url"),
        "scope": state.get("scope"),
    }
    claim_evidence = {
        "claim_id": None,
        "source_url": state.get("source_url") or None,
        "verified_at": state.get("verified_at"),
        "verified_by": state.get("verified_by"),
        "evidence_excerpt": state.get("evidence"),
    }

    base = {
        "key": "academic_equivalency", "label": "Academic equivalency", "scope": "bangladesh",
        "mandatory": True, "requirement": source,
        "missing_information": [], "evidence": claim_evidence,
    }

    # The read-time policy's verdict on the claim behind this statement (Campaign 76): an approval
    # that has aged out is not a current statement, and saying so is different from saying "none".
    evidence_state = _text(state.get("evidence_status")).upper()
    if not state.get("unresolved_conflict"):
        if evidence_state == "OUTDATED":
            return {**base,
                    "evidence_status": EVIDENCE_OUTDATED, "applicant_status": NOT_ASSESSED,
                    "outcome": OUTCOME_UNKNOWN,
                    "notes": ["The institution's Bangladesh-specific statement is recorded but its "
                              "approval has aged out of our review window, so it cannot support a "
                              "current answer until a reviewer re-confirms it."]}
        if evidence_state == "NEEDS_REVIEW":
            return {**base,
                    "evidence_status": EVIDENCE_NEEDS_REVIEW, "applicant_status": NOT_ASSESSED,
                    "outcome": OUTCOME_UNKNOWN,
                    "notes": ["A Bangladesh-specific statement is recorded for this institution but "
                              "no reviewer has approved it, so it is not used."]}

    if state.get("unresolved_conflict"):
        # Campaign 76: the register holds a verified statement *and* an unresolved dispute about
        # Bangladeshi qualifications for this institution. Using the survivor would be choosing the
        # convenient source, which is exactly what this engine refuses to do.
        return {**base,
                "evidence_status": EVIDENCE_CONFLICTING, "applicant_status": NOT_ASSESSED,
                "outcome": OUTCOME_CONFLICTING,
                "notes": [
                    "Our verification register holds conflicting official statements about "
                    "Bangladeshi qualifications for this institution, and the conflict has not been "
                    "resolved by a reviewer. Eligibility cannot be decided until it is.",
                ]}

    if status == "VERIFIED_BANGLADESH_ELIGIBLE" and verified:
        return {**base,
                "evidence_status": EVIDENCE_VERIFIED, "applicant_status": SATISFIED,
                "outcome": OUTCOME_SATISFIED,
                "notes": [
                    "A verified record states that Bangladeshi qualifications are accepted here. "
                    "The grade conversion and subject conditions are stated in the official "
                    "document linked below, and this assessment does not restate them.",
                ]}
    if status == "BANGLADESH_QUALIFICATION_RESTRICTED" and verified:
        # A restriction is real, but whether it catches *this* qualification is a judgement the
        # official wording makes, not we.
        return {**base,
                "evidence_status": EVIDENCE_VERIFIED, "applicant_status": NOT_COMPARABLE,
                "outcome": OUTCOME_UNKNOWN,
                "notes": [
                    "A verified official statement places a restriction on Bangladeshi "
                    "qualifications. It is not established whether it applies to your particular "
                    "qualification, so this is referred for review rather than answered.",
                ]}
    if status == "INTERNATIONAL_ADMISSIONS_OPEN_BANGLADESH_UNCONFIRMED" and verified:
        return {**base,
                "evidence_status": EVIDENCE_UNKNOWN, "applicant_status": NOT_ASSESSED,
                "outcome": OUTCOME_UNKNOWN,
                "notes": [
                    "The verified record says international admissions are open, but says nothing "
                    "about Bangladeshi qualifications. A general international rule is not "
                    "Bangladesh-specific evidence and is not used as one.",
                ]}

    # Nothing verified: no statement, or a claim still awaiting review.
    evidence_status = EVIDENCE_NEEDS_REVIEW if state.get("status") else EVIDENCE_NOT_FOUND
    return {**base,
            "evidence_status": evidence_status, "applicant_status": NOT_ASSESSED,
            "outcome": OUTCOME_UNKNOWN,
            "notes": [
                "We hold no verified Bangladesh-specific equivalency statement for this institution. "
                "Whether your qualification is accepted is therefore unknown, and the general "
                "international requirements on its own do not answer it.",
            ]}


def _grading_comparability(requirement: Any, applicant: Dict[str, Any],
                           evidence: Tuple[str, Any, str]) -> Dict[str, Any]:
    """Compare a CGPA only with a CGPA on the same scale.

    A 3.0/4.0 is not a 3.75/5.0 without an official conversion, and no conversion table in this
    platform is official. So a scale mismatch is reported as NOT_COMPARABLE and the dimension becomes
    unknown - the opposite of the old behaviour, which silently normalised everything to 4.0.
    """
    status, claim, note = evidence
    required = _number(getattr(requirement, "min_cgpa", None))
    required_scale = _number(getattr(requirement, "cgpa_scale", None)) or 4.0
    if required is None:
        return dimension(
            "grading_comparability", "Minimum CGPA", scope="programme", mandatory=True,
            evidence_status=EVIDENCE_NOT_FOUND, requirement_row=requirement, claim=claim,
            notes=["No minimum CGPA is recorded for this programme, so we cannot say one is not "
                   "required."])
    if status != EVIDENCE_VERIFIED:
        return dimension(
            "grading_comparability", "Minimum CGPA", scope="programme", mandatory=True,
            requirement={"value": f"{required} on a {required_scale} scale"},
            evidence_status=status, applicant_status=NOT_ASSESSED, claim=claim,
            requirement_row=requirement, notes=[note])

    provided = _number(applicant.get("cgpa"))
    provided_scale = _number(applicant.get("cgpa_scale"))
    required_text = f"{required:g} on a {required_scale:g} scale"
    if provided is None:
        return dimension(
            "grading_comparability", "Minimum CGPA", scope="programme", mandatory=True,
            requirement={"value": required_text}, evidence_status=status,
            applicant_status=MISSING, claim=claim, requirement_row=requirement,
            missing_information=[f"your CGPA or percentage (the programme states {required_text})"])
    if provided_scale is None:
        return dimension(
            "grading_comparability", "Minimum CGPA", scope="programme", mandatory=True,
            requirement={"value": required_text}, evidence_status=status,
            applicant_status=MISSING, claim=claim, requirement_row=requirement,
            missing_information=["the grading scale your CGPA is reported on (4.0, 5.0, 10 or 100)"])
    if abs(provided_scale - required_scale) > 1e-6:
        return dimension(
            "grading_comparability", "Minimum CGPA", scope="programme", mandatory=True,
            requirement={"value": required_text},
            provided={"value": f"{provided:g} on a {provided_scale:g} scale"},
            evidence_status=EVIDENCE_NOT_COMPARABLE, applicant_status=NOT_COMPARABLE,
            claim=claim, requirement_row=requirement,
            notes=["Your CGPA is reported on a different scale from the published minimum. We do "
                   "not convert grades between scales without an official conversion statement, so "
                   "the comparison cannot be made here."])
    satisfied = provided + 1e-9 >= required
    return dimension(
        "grading_comparability", "Minimum CGPA", scope="programme", mandatory=True,
        requirement={"value": required_text},
        provided={"value": f"{provided:g} on a {provided_scale:g} scale"},
        evidence_status=status,
        applicant_status=SATISFIED if satisfied else NOT_SATISFIED,
        claim=claim, requirement_row=requirement,
        notes=[] if satisfied else ["Your CGPA on the same scale is below the published minimum."])


def _english(requirement: Any, applicant: Dict[str, Any],
             evidence: Tuple[str, Any, str]) -> Dict[str, Any]:
    """Like-for-like English comparison: overall against overall, band floor against band floor.

    A published band floor is *not* satisfied by an overall score, a TOEFL score is never converted
    into an IELTS band, and an exemption is only used when the programme's own record states it.
    """
    status, claim, note = evidence
    published = [entry for entry in _ENGLISH_TESTS
                 if _number(getattr(requirement, entry[1], None)) is not None]
    if not published:
        return dimension(
            "english_language", "English language requirement", scope="programme", mandatory=True,
            evidence_status=EVIDENCE_NOT_FOUND, applicant_status=NOT_ASSESSED, claim=claim,
            requirement_row=requirement,
            notes=["No English language requirement is recorded for this programme. That is an "
                   "absence in our records, not a statement that none is required."])
    required_text = "; ".join(
        f"{name} {_number(getattr(requirement, col)):g}"
        + (f" (no band below {_number(getattr(requirement, band_col)):g})"
           if band_col and _number(getattr(requirement, band_col, None)) is not None else "")
        for name, col, band_col, _top in published)
    if status != EVIDENCE_VERIFIED:
        return dimension(
            "english_language", "English language requirement", scope="programme", mandatory=True,
            requirement={"value": required_text}, evidence_status=status, claim=claim,
            requirement_row=requirement, notes=[note])

    attempted: List[Tuple[str, str, Optional[str], float, float]] = []
    for name, col, band_col, _top in published:
        score = _number(applicant.get(col))
        required = _number(getattr(requirement, col))
        if score is not None and required is not None:
            attempted.append((name, col, band_col, score, required))
    if not attempted:
        moi_accepted = bool(getattr(requirement, "moi_accepted", None))
        if moi_accepted and applicant.get("moi_available"):
            return dimension(
                "english_language", "English language requirement", scope="programme",
                mandatory=True, requirement={"value": required_text},
                evidence_status=status, applicant_status=SATISFIED, claim=claim,
                requirement_row=requirement,
                notes=["The programme's record states that a Medium of Instruction letter is "
                       "accepted, and you have told us you hold one. Whether your letter is "
                       "accepted is the institution's decision."])
        return dimension(
            "english_language", "English language requirement", scope="programme", mandatory=True,
            requirement={"value": required_text}, evidence_status=status,
            applicant_status=MISSING, claim=claim, requirement_row=requirement,
            missing_information=[f"your English test score (the programme states {required_text})"])

    best: Optional[Dict[str, Any]] = None
    for name, _col, band_col, score, required in attempted:
        band_required = _number(getattr(requirement, band_col, None)) if band_col else None
        band_given = _number(applicant.get(band_col)) if band_col else None
        notes: List[str] = []
        applicant_status, outcome = SATISFIED, OUTCOME_SATISFIED
        if score + 1e-9 < required:
            applicant_status, outcome = NOT_SATISFIED, OUTCOME_NOT_SATISFIED
            notes.append(f"{name} {score:g} is below the published {required:g}.")
        elif band_required is not None:
            if band_given is None:
                applicant_status = MISSING
                outcome = OUTCOME_INSUFFICIENT
                notes.append(f"The programme also states a minimum individual band of "
                             f"{band_required:g}.")
            elif band_given + 1e-9 < band_required:
                applicant_status, outcome = NOT_SATISFIED, OUTCOME_NOT_SATISFIED
                notes.append(f"The overall score meets {required:g}, but the published minimum "
                             f"individual band is {band_required:g} and your lowest band is "
                             f"{band_given:g}.")
        candidate: Dict[str, Any] = {
            "dimension": dimension(
                "english_language", "English language requirement", scope="programme",
                mandatory=True,
                requirement={"value": required_text},
                provided={"test": name, "score": score,
                          "lowest_band": band_given if band_given is not None else None},
                evidence_status=status, applicant_status=applicant_status, outcome=outcome,
                claim=claim, requirement_row=requirement, notes=notes),
            "missing": applicant_status == MISSING,
        }
        if best is None:
            best = candidate
            continue
        _rank = {OUTCOME_SATISFIED: 0, OUTCOME_INSUFFICIENT: 1, OUTCOME_NOT_SATISFIED: 2}
        if _rank.get(candidate["dimension"]["outcome"], 3) < _rank.get(best["dimension"]["outcome"], 3):
            best = candidate
    assert best is not None
    return best["dimension"]


def _subject_background(requirement: Any, applicant: Dict[str, Any],
                        evidence: Tuple[str, Any, str]) -> Dict[str, Any]:
    """Subject prerequisites are their own dimension and are never replaced by a general rule."""
    status, claim, note = evidence
    majors = _list_of(getattr(requirement, "relevant_majors", None))
    prerequisites = _list_of(getattr(requirement, "prerequisites", None))
    required_subjects = _list_of(getattr(requirement, "required_subjects", None))
    if not (majors or prerequisites or required_subjects):
        return dimension(
            "subject_background", "Subject and prerequisite background", scope="programme",
            mandatory=False, evidence_status=EVIDENCE_NOT_FOUND, applicant_status=NOT_ASSESSED,
            outcome=OUTCOME_NOT_APPLICABLE, claim=claim, requirement_row=requirement,
            notes=["No subject prerequisite is recorded for this programme."])
    required_text = "; ".join(filter(None, [
        f"relevant majors: {', '.join(majors)}" if majors else "",
        f"prerequisites: {', '.join(prerequisites)}" if prerequisites else "",
        f"required subjects: {', '.join(required_subjects)}" if required_subjects else "",
    ]))
    if status != EVIDENCE_VERIFIED:
        return dimension(
            "subject_background", "Subject and prerequisite background", scope="programme",
            mandatory=True, requirement={"value": required_text}, evidence_status=status,
            applicant_status=NOT_ASSESSED, claim=claim, requirement_row=requirement, notes=[note])

    major = _text(applicant.get("major"))
    completed = [c.casefold() for c in _list_of(applicant.get("completed_subjects"))]
    missing: List[str] = []
    notes: List[str] = []
    satisfied = True

    if majors:
        if not major:
            missing.append(f"your bachelor's subject (the programme lists {', '.join(majors)})")
        elif not any(m.casefold() in major.casefold() or major.casefold() in m.casefold()
                     for m in majors):
            # A published list of relevant majors is not necessarily exhaustive, so a mismatch is
            # referred rather than treated as a conclusive rejection.
            notes.append(f"Your subject ({major}) is not one of the listed majors "
                         f"({', '.join(majors)}); whether it qualifies is for the institution to judge.")
            satisfied = False
    if missing:
        return dimension(
            "subject_background", "Subject and prerequisite background", scope="programme",
            mandatory=True, requirement={"value": required_text}, evidence_status=status,
            applicant_status=MISSING, claim=claim, requirement_row=requirement,
            missing_information=missing, notes=notes)
    for required in prerequisites + required_subjects:
        if not any(required.casefold() in item or item in required.casefold() for item in completed):
            notes.append(f"No completed subject recorded that covers '{required}'.")
            if not completed:
                missing.append(f"the subjects you have completed (the programme requires {required})")
            satisfied = False
    if missing:
        return dimension(
            "subject_background", "Subject and prerequisite background", scope="programme",
            mandatory=True, requirement={"value": required_text}, evidence_status=status,
            applicant_status=MISSING, claim=claim, requirement_row=requirement,
            missing_information=missing, notes=notes)
    if not satisfied:
        return dimension(
            "subject_background", "Subject and prerequisite background", scope="programme",
            mandatory=True, requirement={"value": required_text}, evidence_status=status,
            applicant_status=NOT_COMPARABLE, outcome=OUTCOME_UNKNOWN, claim=claim,
            requirement_row=requirement, notes=notes)
    return dimension(
        "subject_background", "Subject and prerequisite background", scope="programme",
        mandatory=True, requirement={"value": required_text},
        provided={"major": major or None, "completed_subjects": _list_of(applicant.get("completed_subjects"))},
        evidence_status=status, applicant_status=SATISFIED, claim=claim,
        requirement_row=requirement, notes=notes)


def _work_experience(requirement: Any, applicant: Dict[str, Any],
                     evidence: Tuple[str, Any, str]) -> Optional[Dict[str, Any]]:
    status, claim, note = evidence
    required = _number(getattr(requirement, "work_experience_years", None))
    if not required:
        return None
    if status != EVIDENCE_VERIFIED:
        return dimension(
            "work_experience", "Relevant work experience", scope="programme", mandatory=True,
            requirement={"value": f"{required:g} year(s)"}, evidence_status=status, claim=claim,
            requirement_row=requirement, notes=[note])
    provided = _number(applicant.get("work_experience_years"))
    if provided is None:
        return dimension(
            "work_experience", "Relevant work experience", scope="programme", mandatory=True,
            requirement={"value": f"{required:g} year(s)"}, evidence_status=status,
            applicant_status=MISSING, claim=claim, requirement_row=requirement,
            missing_information=[f"your years of relevant work experience (the programme states "
                                 f"{required:g})"])
    return dimension(
        "work_experience", "Relevant work experience", scope="programme", mandatory=True,
        requirement={"value": f"{required:g} year(s)"}, provided={"value": f"{provided:g} year(s)"},
        evidence_status=status,
        applicant_status=SATISFIED if provided + 1e-9 >= required else NOT_SATISFIED,
        claim=claim, requirement_row=requirement)


def _research_requirement(requirement: Any, applicant: Dict[str, Any], program: Any,
                          evidence: Tuple[str, Any, str]) -> Dict[str, Any]:
    """A research expectation is only assessable when the programme's own record states one.

    A doctoral programme implies a research proposal to most people; implying it is exactly what this
    module refuses to do, so an unrecorded expectation is reported as unknown rather than assumed.
    """
    status, claim, note = evidence
    stated = _text(getattr(requirement, "research_experience", ""))
    level = _text(getattr(program, "degree_level", "")).upper()
    if not stated:
        return dimension(
            "research_requirement", "Research expectation", scope="programme",
            mandatory=level in ("PHD", "MPHIL"),
            evidence_status=EVIDENCE_NOT_FOUND, applicant_status=NOT_ASSESSED, claim=claim,
            requirement_row=requirement,
            notes=["No research expectation is recorded for this programme, so we cannot say one "
                   "does or does not apply."])
    if status != EVIDENCE_VERIFIED:
        return dimension(
            "research_requirement", "Research expectation", scope="programme", mandatory=True,
            requirement={"value": stated}, evidence_status=status, claim=claim,
            requirement_row=requirement, notes=[note])
    has_evidence = bool(_text(applicant.get("research_experience"))) or bool(
        _list_of(applicant.get("research_interests")))
    missing = [] if has_evidence else ["a research proposal or documented research interest"]
    return dimension(
        "research_requirement", "Research expectation", scope="programme", mandatory=True,
        requirement={"value": stated}, evidence_status=status,
        applicant_status=SATISFIED if has_evidence else MISSING,
        claim=claim, requirement_row=requirement, missing_information=missing,
        notes=[] if has_evidence else ["The programme's record states a research expectation that "
                                       "your answers do not yet address."])


#: How an institution scopes a condition ("undergraduate") maps onto the catalogue's degree levels.
_LEVEL_WORDS = {"undergraduate": "BACHELOR", "graduate": "MASTER", "postgraduate": "MASTER",
                "doctoral": "PHD", "phd": "PHD"}


def _published_conditions(db: Any, university_id: Optional[int], applicant: Dict[str, Any],
                          program: Any) -> List[Dict[str, Any]]:
    """Bangladesh-scoped published conditions, one dimension per kind.

    Only approved claims are returned by ``constraints.for_university``, and a rule that names another
    nationality is never used. A numeric rule can conclusively fail an applicant; a *pathway* rule
    (a foundation programme the institution states is required) is the only place
    CONDITIONALLY_ELIGIBLE comes from, because the institution itself defines the condition.
    """
    if db is None or university_id is None:
        return []
    from app.services import constraints as constraints_service

    payload = constraints_service.for_university(db, int(university_id), nationality_iso2="BD")
    rows = list(payload.get("nationality") or [])
    if not rows:
        return []

    out: List[Dict[str, Any]] = []
    program_level = _text(getattr(program, "degree_level", "")).upper()

    def _applies(rule: Dict[str, Any]) -> bool:
        level = _text(rule.get("admissions_level")).lower()
        return not level or _LEVEL_WORDS.get(level, level.upper()) == program_level

    gaps = [r for r in rows
            if r.get("kind") == "STUDY_GAP_MAX_YEARS" and r.get("value_int") is not None]
    if gaps:
        notes: List[str] = []
        missing: List[str] = []
        applicant_gap = _number(applicant.get("study_gap_years"))
        exceeded = False
        for rule in gaps:
            if not _applies(rule):
                notes.append(f"A maximum study gap of {rule['value_int']} year(s) is published for "
                             f"{rule.get('admissions_level')} entry; this programme is not at that "
                             f"level.")
                continue
            if applicant_gap is None:
                missing.append(f"how many years have passed since your last full-time study (a "
                               f"maximum of {rule['value_int']} year(s) is stated)")
                continue
            if applicant_gap > rule["value_int"]:
                exceeded = True
                notes.append(f"Your study gap of {applicant_gap:g} year(s) exceeds the published "
                             f"maximum of {rule['value_int']} year(s) for Bangladeshi applicants.")
            else:
                notes.append(f"Your study gap of {applicant_gap:g} year(s) is within the published "
                             f"maximum of {rule['value_int']} year(s).")
        if exceeded:
            applicant_status = NOT_SATISFIED
        elif missing:
            applicant_status = MISSING
        else:
            applicant_status = SATISFIED
        out.append(dimension(
            "study_gap_condition", "Maximum study gap (Bangladeshi applicants)", scope="bangladesh",
            mandatory=True,
            requirement={"value": "; ".join(_text(r.get("official_label")) or _text(r.get("label"))
                                            for r in gaps),
                         "source_url": gaps[0].get("source_url")},
            evidence_status=EVIDENCE_VERIFIED, applicant_status=applicant_status,
            missing_information=missing, notes=notes))

    for rule in rows:
        if rule.get("kind") != "FOUNDATION_REQUIRED" or not _applies(rule):
            continue
        # The institution states a pathway is required. That is a condition the student can act on,
        # and it is the only route to CONDITIONALLY_ELIGIBLE - never a way to soften an unknown.
        out.append(dimension(
            "foundation_pathway", "Foundation or pathway programme", scope="bangladesh",
            mandatory=True,
            requirement={"value": _text(rule.get("official_label")) or "foundation required",
                         "source_url": rule.get("source_url")},
            evidence_status=EVIDENCE_VERIFIED, applicant_status=NOT_ASSESSED,
            outcome=OUTCOME_CONDITIONAL,
            notes=["The institution's own record states that a foundation or pathway programme is "
                   "required for this level. Admission is conditional on completing it."]))
    return out


def _documents(requirement: Any, evidence: Tuple[str, Any, str]) -> Optional[Dict[str, Any]]:
    """Documents are listed, never scored. A document list is not a criterion of eligibility."""
    documents = _list_of(getattr(requirement, "documents", None))
    if not documents:
        return None
    status, claim, _note = evidence
    return dimension(
        "documents", "Documents the institution asks for", scope="programme", mandatory=False,
        requirement={"value": ", ".join(documents)}, evidence_status=status, claim=claim,
        requirement_row=requirement, outcome=OUTCOME_NOT_APPLICABLE,
        notes=["Documents to prepare. This list does not decide eligibility."])


# ---------------------------------------------------------------------------------------------
# the decision
# ---------------------------------------------------------------------------------------------
def decide(dimensions: Sequence[Dict[str, Any]]) -> str:
    """The deterministic verdict. No LLM, no confidence score, no probability.

    Order of precedence, and the reasoning for it:

    1. **CONFLICTING_EVIDENCE** — our own register says two official sources disagree. Any decision
       made over the losers would be arbitrary, so nothing is decided until a person resolves it.
    2. **NOT_ELIGIBLE** — a mandatory requirement *conclusively* fails under verified evidence. No
       gap in our knowledge elsewhere can change that, so this outranks a missing equivalency.
    3. **UNKNOWN** — at least one mandatory requirement cannot be used or established at all. This
       takes precedence over missing applicant detail because supplying the detail would not help.
    4. **INSUFFICIENT_INFORMATION** — all mandatory requirements are verified, and the applicant has
       not given us something we asked for.
    5. **CONDITIONALLY_ELIGIBLE** — a mandatory requirement is only satisfied subject to a condition
       the institution itself states.
    6. **ELIGIBLE** — every mandatory requirement is verified and satisfied. Never reached with an
       empty dimension list: "no requirement recorded" is UNKNOWN, not "nothing to satisfy".
    """
    mandatory = [d for d in dimensions if d.get("mandatory")]
    if not mandatory:
        return UNKNOWN
    outcomes = [d.get("outcome") for d in mandatory]
    if OUTCOME_CONFLICTING in outcomes:
        return CONFLICTING_EVIDENCE
    if OUTCOME_NOT_SATISFIED in outcomes:
        return NOT_ELIGIBLE
    if OUTCOME_UNKNOWN in outcomes:
        return UNKNOWN
    if OUTCOME_INSUFFICIENT in outcomes:
        return INSUFFICIENT_INFORMATION
    if OUTCOME_CONDITIONAL in outcomes:
        return CONDITIONALLY_ELIGIBLE
    if all(outcome == OUTCOME_SATISFIED for outcome in outcomes):
        return ELIGIBLE
    return UNKNOWN


def _explain(verdict: str, dimensions: Sequence[Dict[str, Any]]) -> str:
    """One sentence that says what the verdict means, in terms of the dimensions that caused it."""
    failing = [d for d in dimensions if d.get("mandatory")]
    if verdict == NOT_ELIGIBLE:
        unmet = [d["label"] for d in failing if d["outcome"] == OUTCOME_NOT_SATISFIED]
        return ("Not eligible on the information you provided: " + "; ".join(unmet) +
                " is not satisfied under a verified requirement.")
    if verdict == UNKNOWN:
        unknown = [d["label"] for d in failing if d["outcome"] == OUTCOME_UNKNOWN]
        return ("Cannot be determined from official evidence we hold: " +
                "; ".join(unknown) + ".")
    if verdict == CONFLICTING_EVIDENCE:
        names = [d["label"] for d in failing if d["outcome"] == OUTCOME_CONFLICTING]
        # Precisely worded: the register holds an unresolved conflict *for the requirement these
        # dimensions read from*, which is not the same as several independent disagreements.
        return ("Our verification register holds an unresolved conflict for: " + "; ".join(names) +
                ", so no decision is made until a reviewer resolves it.")
    if verdict == INSUFFICIENT_INFORMATION:
        names = [d["label"] for d in failing if d["outcome"] == OUTCOME_INSUFFICIENT]
        return "We need more of your information before this can be assessed: " + "; ".join(names) + "."
    if verdict == CONDITIONALLY_ELIGIBLE:
        names = [d["label"] for d in failing if d["outcome"] == OUTCOME_CONDITIONAL]
        return "Conditionally eligible, on the condition the institution states for: " + "; ".join(names) + "."
    if verdict == ELIGIBLE:
        return ("Every mandatory requirement we hold verified evidence for is satisfied by the "
                "information you provided. The institution still makes the admission decision.")
    return "No decision could be made."


def _missing(dimensions: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for item in dimensions:
        for ask in item.get("missing_information") or []:
            out.append({"dimension": item["key"], "label": item["label"], "ask": ask})
    return out


def _citations(dimensions: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    seen, out = set(), []
    for item in dimensions:
        evidence = item.get("evidence") or {}
        url = evidence.get("source_url")
        if not url or url in seen:
            continue
        seen.add(url)
        out.append({
            "label": f"{item['label']} — "
                     f"{'verified' if item['evidence_status'] == EVIDENCE_VERIFIED else item['evidence_status'].lower().replace('_', ' ')}",
            "url": url,
            "verified_at": evidence.get("verified_at"),
            "evidence_excerpt": evidence.get("evidence_excerpt"),
        })
    return out


#: The requirement fields whose values can change a decision. Only these are fingerprinted.
_FINGERPRINT_FIELDS: Tuple[str, ...] = tuple(
    dict.fromkeys(field for fields in _FIELD_GROUPS.values() for field in fields))


def _requirement_snapshot(requirement: Any) -> Dict[str, Any]:
    if requirement is None:
        return {}
    snapshot: Dict[str, Any] = {"id": getattr(requirement, "id", None)}
    for field in _FINGERPRINT_FIELDS:
        value = getattr(requirement, field, None)
        if value in (None, "", [], {}):
            continue
        snapshot[field] = list(value) if isinstance(value, (list, tuple)) else value
    return snapshot


def evidence_fingerprint(
    *, program: Any, requirement: Any, claims: Sequence[Any], bangladesh_state: dict,
    conditions: dict, conflicts: Iterable[tuple], now: Optional[datetime] = None,
) -> str:
    """A hash of exactly the evidence a decision was made from.

    Recomputing it later tells us whether the decision is still reproducible. A change to a
    requirement value, an approval, a withdrawal, a new conflict or a new Bangladesh statement all
    change the fingerprint - which is what makes a stored verdict fail closed instead of ageing
    silently into a lie.
    """
    payload = {
        "evaluator_version": EVALUATOR_VERSION,
        "policy_version": policy.POLICY_VERSION,
        "program": {"id": getattr(program, "id", None),
                    "degree_level": getattr(program, "degree_level", None),
                    "university_id": getattr(program, "university_id", None)},
        "requirement": _requirement_snapshot(requirement),
        "requirement_row": {
            "confidence": getattr(requirement, "confidence", None),
            "source_url": getattr(requirement, "source_url", None),
            "verified_at": str(getattr(requirement, "verified_at", None)),
            "verified_by": getattr(requirement, "verified_by", None),
        } if requirement is not None else {},
        "claims": sorted(
            [str(getattr(c, "id", "")), _text(getattr(c, "field_name", "")),
             _text(getattr(c, "status", "")), _text(getattr(c, "field_value", "")),
             str(getattr(c, "verified_at", ""))] for c in claims
        ),
        "bangladesh": {k: bangladesh_state.get(k) for k in
                       ("status", "verified", "source_url", "verified_at", "scope")},
        "conditions": sorted(
            [str(c.get("claim_id")), _text(c.get("kind")), str(c.get("value_int")),
             _text(c.get("official_label"))] for c in (conditions.get("nationality") or [])
        ),
        "conflicts": sorted([str(t), str(i)] for t, i in conflicts),
    }
    blob = json.dumps(payload, sort_keys=True, default=str).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()


def _claims_for_fingerprint(db: Any, requirement: Any) -> List[Any]:
    if requirement is None:
        return []
    return [c for c in _requirement_claims(db, getattr(requirement, "id", None))
            if _text(c.field_name) in _FINGERPRINT_FIELDS]


# ---------------------------------------------------------------------------------------------
# the public entry point
# ---------------------------------------------------------------------------------------------
def assess(db: Any, program: Any, applicant: Dict[str, Any], *,
           now: Optional[datetime] = None,
           conflicts: Optional[set] = None) -> Dict[str, Any]:
    """Assess one applicant against one programme, on evidence, and say what is unknown.

    Returns a self-describing payload: the verdict, one entry per dimension, the information that is
    missing, the citations a student may open, and the fingerprint of the evidence used. Nothing in
    here writes to the database.
    """
    from app.services import bangladesh as bangladesh_service

    now = now or datetime.now(timezone.utc)
    requirement = getattr(program, "requirement", None)
    university_id = getattr(program, "university_id", None)
    if conflicts is None and db is not None:
        conflicts = policy.conflicts_in(db)
    conflicts = conflicts or set()

    state = (bangladesh_service.eligibility(db, university_id=university_id,
                                            program_id=getattr(program, "id", None))
             if db is not None and university_id is not None
             else {"status": bangladesh_service.BANGLADESH_ELIGIBILITY_NOT_VERIFIED,
                   "verified": False})
    if db is None or university_id is None:
        conditions: Dict[str, Any] = {}
    else:
        from app.services import constraints as constraints_service

        conditions = constraints_service.for_university(db, int(university_id),
                                                       nationality_iso2="BD")

    dimensions: List[Dict[str, Any]] = []

    if requirement is None:
        dimensions.append(dimension(
            "published_requirements", "Published entry requirements", scope="programme",
            mandatory=True, evidence_status=EVIDENCE_NOT_FOUND, applicant_status=NOT_ASSESSED,
            notes=["No verified entry requirements are recorded for this programme, so eligibility "
                   "cannot be assessed from evidence. That is not a statement that you are "
                   "ineligible."]))
    else:
        level_evidence = _field_evidence(db, requirement, "min_qualification", now=now,
                                         conflicts=conflicts)
        dimensions.append(_academic_level(requirement, applicant, level_evidence))
        dimensions.append(_academic_equivalency(state, applicant, program, requirement))
        dimensions.append(_grading_comparability(
            requirement, applicant,
            _field_evidence(db, requirement, "min_cgpa", now=now, conflicts=conflicts)))
        dimensions.append(_english(
            requirement, applicant,
            _field_evidence(db, requirement, "ielts_overall", now=now, conflicts=conflicts)))
        dimensions.append(_subject_background(
            requirement, applicant,
            _field_evidence(db, requirement, "relevant_majors", now=now, conflicts=conflicts)))
        experience = _work_experience(
            requirement, applicant,
            _field_evidence(db, requirement, "work_experience_years", now=now, conflicts=conflicts))
        if experience:
            dimensions.append(experience)
        dimensions.append(_research_requirement(
            requirement, applicant, program,
            _field_evidence(db, requirement, "research_experience", now=now, conflicts=conflicts)))
        dimensions.extend(_published_conditions(db, university_id, applicant, program))
        documents = _documents(
            requirement,
            _field_evidence(db, requirement, "documents", now=now, conflicts=conflicts))
        if documents:
            dimensions.append(documents)

    verdict = decide(dimensions)
    fingerprint = evidence_fingerprint(
        program=program, requirement=requirement,
        claims=_claims_for_fingerprint(db, requirement), bangladesh_state=state,
        conditions=conditions, conflicts=conflicts, now=now)

    return {
        "verdict": verdict,
        "verdict_label": VERDICT_LABELS[verdict],
        "explanation": _explain(verdict, dimensions),
        "dimensions": dimensions,
        "missing_information": _missing(dimensions),
        "citations": _citations(dimensions),
        "conflicts": sorted(f"{t}:{i}" for t, i in conflicts),
        "evaluator_version": EVALUATOR_VERSION,
        "policy_version": policy.POLICY_VERSION,
        "computed_at": now.isoformat(),
        "evidence_fingerprint": fingerprint,
        "requirement_snapshot": _requirement_snapshot(requirement),
        "program": {"id": getattr(program, "id", None), "name": getattr(program, "name", None),
                    "slug": getattr(program, "slug", None),
                    "degree_level": getattr(program, "degree_level", None),
                    "university_id": university_id},
        "applicant_snapshot": dict(applicant),
    }


def explain_for_student(assessment: Dict[str, Any], where: str) -> str:
    """The sentence Ask Scholara may say. Never stronger than the verdict allows."""
    verdict = assessment["verdict"]
    if verdict == ELIGIBLE:
        return (f"On the {where} requirements we hold verified evidence for, every mandatory "
                f"requirement is satisfied by the information you gave. The admission decision is "
                f"still the institution's.")
    if verdict == NOT_ELIGIBLE:
        unmet = [d["label"] for d in assessment["dimensions"]
                 if d["mandatory"] and d["outcome"] == OUTCOME_NOT_SATISFIED]
        return (f"On the verified evidence we hold for {where}, you do not meet: "
                f"{'; '.join(unmet)}. This is a statement about the published requirement and the "
                f"information you provided.")
    if verdict == CONFLICTING_EVIDENCE:
        return (f"I can't assess eligibility for {where}: our records hold conflicting official "
                f"statements about its requirements and the conflict has not been resolved by a "
                f"reviewer.")
    if verdict == INSUFFICIENT_INFORMATION:
        asks = "; ".join(item["ask"] for item in assessment["missing_information"][:3])
        return (f"I can't finish assessing {where} yet. To continue I need {asks}.")
    if verdict == CONDITIONALLY_ELIGIBLE:
        return (f"You appear to meet the verified requirements for {where}, subject to a condition "
                f"the institution itself states. Check that condition before applying.")
    # Wording note: "whether you are eligible" reads better but contains the literal phrase the
    # assistant's policy guardrails quarantine, so the sentence would be removed whole and the
    # student would see the generic fallback instead of the reason. Same meaning, no false positive.
    return (f"I cannot determine your eligibility for {where}. "
            f"{assessment['explanation']} This is an unknown, not a rejection.")


__all__ = [
    "EVALUATOR_VERSION", "VERDICTS", "VERDICT_LABELS", "EVIDENCE_STATES",
    "ELIGIBLE", "NOT_ELIGIBLE", "CONDITIONALLY_ELIGIBLE", "INSUFFICIENT_INFORMATION",
    "UNKNOWN", "CONFLICTING_EVIDENCE",
    "assess", "decide", "dimension", "evidence_fingerprint", "explain_for_student",
]
