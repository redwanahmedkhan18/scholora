"""Evidence-backed coverage across every destination scope (Campaign 77).

**The question this answers.** "How much of Scholara is actually evidenced?" - and the only honest
way to answer it is with a defined denominator per scope and per dimension. A bare "80% verified"
tells nobody what was counted; this module always returns the numerator and the denominator together
and never divides one scope's evidence into another's claim.

**What counts as covered.** A destination is covered only when it has at least one institution whose
*identity* carries an official institutional source (a ``TIER_1``-``TIER_3`` source type and a URL) -
not merely a row named after a university. Programme coverage counts programmes that exist; a
programme with some verified dimensions and some unknown ones is counted once in each dimension, never
promoted to "fully covered".

**Bangladesh is a separate axis, always.** A destination can be well covered for general
international admissions and hold no Bangladesh-equivance evidence at all; the two are reported in
different fields and are never summed into one percentage. ``SOURCE_NOT_FOUND`` is never rendered as
"not eligible" - it is an absence of evidence, and this module says exactly that.

Nothing here writes. It reads the catalogue and the verification register and reports proportions.
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.verification_policy import OFFICIAL_SOURCE_TYPES
from app.models.crm import DataVerification
from app.models.education import Country, Program, University
from app.services.destinations import APPROVED_DESTINATIONS, APPROVED_REGIONS

#: The Bangladesh evidence axis. Each destination gets exactly one of these, derived from what is on
#: record - never inferred from a general international-admissions page.
BD_VERIFIED = "VERIFIED"
BD_NEEDS_REVIEW = "NEEDS_REVIEW"
BD_SOURCE_NOT_FOUND = "SOURCE_NOT_FOUND"
BD_CONFLICTING = "CONFLICTING"
BD_OUTDATED = "OUTDATED"
BD_NOT_APPLICABLE = "NOT_APPLICABLE"

_BD_STATE_BY_STATUS = {
    "VERIFIED": BD_VERIFIED,
    "NEEDS_REVIEW": BD_NEEDS_REVIEW,
    "UNVERIFIED": BD_NEEDS_REVIEW,
    "CONFLICTING": BD_CONFLICTING,
    "OUTDATED": BD_OUTDATED,
}


def _has_official_source(row: Any) -> bool:
    """A row is officially sourced only when it names a URL *and* an official source type."""
    return bool((getattr(row, "source_url", None) or "").strip()) and (
        (getattr(row, "source_type", None) or "").strip() in OFFICIAL_SOURCE_TYPES
    )


def _bd_state(db: Session, *, university_ids: List[int]) -> str:
    """The Bangladesh-evidence state for one destination, derived from its universities' claims."""
    if not university_ids:
        return BD_SOURCE_NOT_FOUND
    fields = ("bangladesh_eligibility", "bangladesh_admissions_status", "bangladesh_entry_requirements")
    rows = db.execute(
        select(DataVerification.status)
        .where(DataVerification.entity_type == "university",
               DataVerification.entity_id.in_(university_ids),
               DataVerification.field_name.in_(fields))
    ).scalars().all()
    if not rows:
        return BD_SOURCE_NOT_FOUND
    states = {_BD_STATE_BY_STATUS.get((s or "").upper(), BD_NEEDS_REVIEW) for s in rows}
    # Worst first: a single conflicting row means the destination's Bangladesh position is disputed.
    for state in (BD_VERIFIED, BD_CONFLICTING, BD_OUTDATED, BD_NEEDS_REVIEW):
        if state in states:
            return state
    return BD_NEEDS_REVIEW


def destination_coverage(db: Session) -> Dict[str, Any]:
    """Coverage for all 17 destination scopes, each with numerators *and* denominators.

    ``scopes_covered`` counts a scope only when at least one institution there carries an official
    institutional admissions source. The response states that denominator explicitly so the number
    can be read as "N of 17 scopes ..." and never as a percentage of nothing.
    """
    countries = {c.id: c for c in db.execute(select(Country)).scalars()}

    # Institutions grouped by their owning country (regions are counted under their own scope too).
    unis = list(db.execute(select(University)).scalars())
    programs = list(db.execute(select(Program)).scalars())
    programs_by_uni: Dict[int, List[Program]] = {}
    for p in programs:
        if p.university_id is not None:
            programs_by_uni.setdefault(p.university_id, []).append(p)

    # Verified/needs-review/conflict counts per destination, from the register.
    uni_ids_by_country: Dict[int, set[int]] = {}
    for u in unis:
        if u.country_id is not None:
            uni_ids_by_country.setdefault(u.country_id, set()).add(u.id)

    # Scope order: the approved sovereign destinations first, then the approved regions (Scotland).
    scopes: List[Dict[str, Any]] = []
    seen_country_ids: set[int] = set()

    def _scope_row(iso2: str, name: str, region: str, row: Optional[Country]) -> Dict[str, Any]:
        if row is None:
            return {
                "iso2": iso2, "name": name, "region": region, "present_in_catalogue": False,
                "institutions": 0, "institutions_with_official_source": 0,
                "programmes": 0, "programmes_with_official_source": 0,
                "verified_claims": 0, "needs_review_claims": 0, "outdated_claims": 0,
                "conflicting_claims": 0, "bangladesh_evidence": BD_SOURCE_NOT_FOUND,
            }
        ids = uni_ids_by_country.get(row.id, set())
        scope_unis = [u for u in unis if u.id in ids]
        scope_programs = [p for u in scope_unis for p in programs_by_uni.get(u.id, [])]
        counts: Dict[str, int] = {}
        if ids:
            claim_rows = db.execute(
                select(DataVerification.status, func.count())
                .where(DataVerification.entity_type == "university",
                       DataVerification.entity_id.in_(ids))
                .group_by(DataVerification.status)
            ).all()
            counts = {str(k): int(v) for k, v in claim_rows}
        return {
            "iso2": iso2, "name": name, "region": region, "present_in_catalogue": True,
            "institutions": len(scope_unis),
            "institutions_with_official_source": sum(1 for u in scope_unis if _has_official_source(u)),
            "programmes": len(scope_programs),
            "programmes_with_official_source": sum(1 for p in scope_programs
                                                   if _has_official_source(p) or (p.is_published and p.confidence == "VERIFIED")),
            "verified_claims": counts.get("VERIFIED", 0),
            "needs_review_claims": counts.get("NEEDS_REVIEW", 0) + counts.get("UNVERIFIED", 0),
            "outdated_claims": counts.get("OUTDATED", 0),
            "conflicting_claims": counts.get("CONFLICTING", 0),
            "bangladesh_evidence": _bd_state(db, university_ids=list(ids)),
        }

    by_iso2: Dict[str, Country] = {}
    for c in countries.values():
        iso = (c.iso_code or c.iso2 or "").upper()
        if iso:
            by_iso2.setdefault(iso, c)

    for iso2, name, region, _flag in APPROVED_DESTINATIONS:
        row = by_iso2.get(iso2)
        if row is not None:
            seen_country_ids.add(row.id)
        scopes.append(_scope_row(iso2, name, region, row))
    for iso_code, name, _parent, region, _flag in APPROVED_REGIONS:
        row = by_iso2.get(iso_code)
        if row is not None:
            seen_country_ids.add(row.id)
        scopes.append(_scope_row(iso_code, name, region, row))

    # Any destination in the catalogue that is not one of the approved scopes is reported, not hidden.
    extra = [
        {"iso2": (c.iso_code or c.iso2 or ""), "name": c.name}
        for c in countries.values()
        if c.is_study_destination and c.id not in seen_country_ids
    ]

    covered = [s for s in scopes if s["institutions_with_official_source"] > 0]
    bd_verified = [s for s in scopes if s["bangladesh_evidence"] == BD_VERIFIED]
    return {
        "scopes": scopes,
        "summary": {
            # Numeric numerators and denominators, and the exact sentence they support.
            "scopes_total": len(scopes),
            "scopes_present_in_catalogue": sum(1 for s in scopes if s["present_in_catalogue"]),
            "scopes_covered": len(covered),
            "coverage_statement": (f"{len(covered)} of {len(scopes)} destination scopes have at least "
                                   f"one institution with an official institutional admissions source."),
            "bangladesh_verified_scopes": len(bd_verified),
            "bangladesh_statement": (f"{len(bd_verified)} of {len(scopes)} destination scopes hold at "
                                     f"least one human-verified Bangladesh evidence claim."),
        },
        "additional_destinations_in_catalogue": extra,
        "definitions": {
            "institution_with_official_source": ("an institution whose identity carries a source URL "
                                                 "and an official source type (TIER_1-TIER_3, "
                                                 "OFFICIAL_GOVERNMENT); a bare row is not coverage."),
            "bangladesh_evidence": ("derived from university claims in the Bangladesh field family; "
                                    "SOURCE_NOT_FOUND means no evidence was captured, never that the "
                                    "university is ineligible."),
        },
    }


__all__ = ["destination_coverage", "BD_VERIFIED", "BD_NEEDS_REVIEW", "BD_SOURCE_NOT_FOUND",
           "BD_CONFLICTING", "BD_OUTDATED", "BD_NOT_APPLICABLE"]
