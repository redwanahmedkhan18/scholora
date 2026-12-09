"""Persisted eligibility assessments (Campaign 75).

An assessment is an **audit artefact, not a fact**. It records what was decided, from which
evidence, by which evaluator version — so that a decision can be re-run and compared, and so that a
verdict cannot survive a change to the evidence it was based on.

Three properties are enforced by the schema rather than by convention:

* ``evidence_fingerprint`` — the hash of the requirement values, their claims, the Bangladesh
  statement, the published conditions and the conflict register that produced ``verdict``. On read
  it is recomputed; a mismatch means the stored verdict is stale and must not be shown as current.
* ``superseded_by_id`` — a re-assessment never overwrites its predecessor. The old row stays, marked
  superseded, so "what did we tell this student in November, and on what evidence" is answerable.
* ``applicant_snapshot`` — the applicant's own answers exactly as used. Nothing here is a copy of an
  institutional claim: the requirement values are read live through the verification policy, never
  duplicated into this table.
"""
from __future__ import annotations

from datetime import datetime
from typing import Any, List, Optional

from sqlalchemy import ForeignKey, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base
from app.models.base import JSONType, TimestampMixin


class EligibilityAssessment(Base, TimestampMixin):
    """One deterministic assessment of one applicant against one programme."""

    __tablename__ = "eligibility_assessments"

    id: Mapped[int] = mapped_column(primary_key=True)
    #: Opaque handle the student's own portal uses. Never a sequential id, so a guess cannot read
    #: somebody else's assessment.
    public_token: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    user_id: Mapped[Optional[int]] = mapped_column(ForeignKey("users.id"), index=True)
    student_profile_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("student_profiles.id"), index=True)
    program_id: Mapped[int] = mapped_column(ForeignKey("programs.id"), index=True)
    university_id: Mapped[Optional[int]] = mapped_column(ForeignKey("universities.id"), index=True)

    #: ELIGIBLE | NOT_ELIGIBLE | CONDITIONALLY_ELIGIBLE | INSUFFICIENT_INFORMATION | UNKNOWN |
    #: CONFLICTING_EVIDENCE (kept as text, like every other controlled vocabulary here).
    verdict: Mapped[str] = mapped_column(String(32), index=True)
    evidence_fingerprint: Mapped[str] = mapped_column(String(64), index=True)
    evaluator_version: Mapped[str] = mapped_column(String(40))
    policy_version: Mapped[str] = mapped_column(String(40))
    computed_at: Mapped[datetime] = mapped_column(index=True)

    #: The complete payload, so a stored decision can be reproduced without re-deriving it from a
    #: catalogue that has since changed.
    result: Mapped[dict] = mapped_column(JSONType, default=dict)
    #: The applicant's answers as used. Not evidence about the institution, and never treated as such.
    applicant_snapshot: Mapped[dict] = mapped_column(JSONType, default=dict)
    missing_information: Mapped[List[dict]] = mapped_column(JSONType, default=list)
    conflicts: Mapped[List[str]] = mapped_column(JSONType, default=list)

    #: A re-assessment points forward rather than overwriting. NULL means this is the current one.
    superseded_by_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("eligibility_assessments.id"), index=True)
    is_superseded: Mapped[bool] = mapped_column(default=False, index=True)

    items: Mapped[List["EligibilityAssessmentItem"]] = relationship(
        back_populates="assessment", cascade="all, delete-orphan",
        order_by="EligibilityAssessmentItem.id")


class EligibilityAssessmentItem(Base):
    """One dimension of one assessment, kept as a row so it can be queried and audited."""

    __tablename__ = "eligibility_assessment_items"

    id: Mapped[int] = mapped_column(primary_key=True)
    assessment_id: Mapped[int] = mapped_column(
        ForeignKey("eligibility_assessments.id", ondelete="CASCADE"), index=True)
    dimension_key: Mapped[str] = mapped_column(String(60), index=True)
    label: Mapped[str] = mapped_column(String(160))
    scope: Mapped[str] = mapped_column(String(40))
    mandatory: Mapped[bool] = mapped_column(default=True)
    #: Requirement-side evidence state (VERIFIED / NEEDS_REVIEW / OUTDATED / CONFLICTING /
    #: NOT_FOUND / NOT_COMPARABLE / UNKNOWN).
    evidence_status: Mapped[str] = mapped_column(String(32))
    #: Applicant-side state (SATISFIED / NOT_SATISFIED / MISSING / NOT_COMPARABLE / NOT_ASSESSED).
    applicant_status: Mapped[str] = mapped_column(String(32))
    outcome: Mapped[str] = mapped_column(String(32))
    requirement_value: Mapped[Optional[str]] = mapped_column(Text)
    source_url: Mapped[Optional[str]] = mapped_column(String(600))
    verified_at: Mapped[Optional[datetime]] = mapped_column()
    evidence_excerpt: Mapped[Optional[str]] = mapped_column(Text)

    assessment: Mapped[EligibilityAssessment] = relationship(back_populates="items")


def item_rows(assessment: Any, dimension_payload: List[dict]) -> List[dict]:
    """Flatten a dimension payload into column values. Pure, so the API and tests share it."""
    rows: List[dict] = []
    for dim in dimension_payload:
        evidence = dim.get("evidence") or {}
        requirement = dim.get("requirement") or {}
        verified_at = evidence.get("verified_at")
        rows.append({
            "dimension_key": dim["key"],
            "label": dim["label"],
            "scope": dim["scope"],
            "mandatory": bool(dim["mandatory"]),
            "evidence_status": dim["evidence_status"],
            "applicant_status": dim["applicant_status"],
            "outcome": dim["outcome"],
            "requirement_value": (requirement.get("value") if requirement else None),
            "source_url": evidence.get("source_url"),
            "verified_at": (datetime.fromisoformat(verified_at) if isinstance(verified_at, str)
                            else verified_at),
            "evidence_excerpt": evidence.get("evidence_excerpt"),
        })
    return rows


__all__ = ["EligibilityAssessment", "EligibilityAssessmentItem", "item_rows"]
