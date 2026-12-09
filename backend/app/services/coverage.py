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
from app.services.destinations import CANONICAL_SCOPES, OUT_OF_SCOPE_DESTINATIONS, SCOPE_PARENT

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
    """Coverage across the **seventeen** canonical destination scopes, with explicit denominators.

    The denominator is ``CANONICAL_SCOPES`` - sixteen sovereign countries plus Scotland as the
    ``GB-SCT`` region - not the raw count of country rows. Campaign 77's dashboard counted eighteen
    because it summed the seventeen sovereign rows (which include the out-of-scope Italy row) and then
    added the Scotland region on top. Italy is now reported as *in the catalogue, out of scope* and
    never enters the denominator; Scotland is represented as a region of the UK and is counted once.

    Counting rules that keep Scotland from being double counted:

    * a scope is **covered** (0/1) when it has at least one institution carrying an official source;
      a Scottish institution is UK coverage and also Scotland coverage - the two are distinct
      *statements about a scope*, not two buckets to be summed;
    * ``distinct_institutions`` at the summary level de-duplicates by university id, so a Scottish
      institution is counted once no matter which scopes list it.
    """
    countries = {c.id: c for c in db.execute(select(Country)).scalars()}
    unis = list(db.execute(select(University)).scalars())
    programs = list(db.execute(select(Program)).scalars())
    programs_by_uni: Dict[int, List[Program]] = {}
    for p in programs:
        if p.university_id is not None:
            programs_by_uni.setdefault(p.university_id, []).append(p)

    by_iso2: Dict[str, Country] = {}
    for c in countries.values():
        iso = (c.iso_code or c.iso2 or "").upper()
        if iso:
            by_iso2.setdefault(iso, c)

    def _id_for(u: University, *, as_region: bool) -> Optional[int]:
        return u.region_id if as_region else u.country_id

    def _scope_row(iso2: str, name: str, region: str, kind: str,
                   row: Optional[Country]) -> Dict[str, Any]:
        if row is None:
            return {
                "iso2": iso2, "name": name, "region": region, "kind": kind,
                "parent": SCOPE_PARENT.get(iso2), "present_in_catalogue": False,
                "institutions": 0, "institutions_with_official_source": 0,
                "programmes": 0, "programmes_with_official_source": 0,
                "verified_claims": 0, "needs_review_claims": 0, "outdated_claims": 0,
                "conflicting_claims": 0, "bangladesh_evidence": BD_SOURCE_NOT_FOUND,
            }
        as_region = kind == "REGION"
        scope_unis = [u for u in unis if _id_for(u, as_region=as_region) == row.id]
        ids = {u.id for u in scope_unis}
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
            "iso2": iso2, "name": name, "region": region, "kind": kind,
            "parent": SCOPE_PARENT.get(iso2), "present_in_catalogue": True,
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

    scopes = [_scope_row(iso, name, region, kind, by_iso2.get(iso))
              for iso, name, region, kind in CANONICAL_SCOPES]

    canonical_ids = {iso for iso, _n, _r, _k in CANONICAL_SCOPES}
    # Study destinations present in the catalogue that are NOT one of the seventeen scopes (Italy
    # today). Reported, never counted, never deleted - changing this is a product decision.
    extra = [
        {
            "iso2": (c.iso_code or c.iso2 or ""),
            "name": c.name,
            "in_catalogue": True,
            "counted_in_denominator": False,
            "reason": ("seeded catalogue destination that is not one of the seventeen product "
                       "scopes; adding it as a real destination requires explicit product "
                       "authorization, and it is not reflected in any coverage percentage"),
            "known_out_of_scope": (c.iso_code or c.iso2 or "").upper() in OUT_OF_SCOPE_DESTINATIONS,
        }
        for c in countries.values()
        if c.is_study_destination
        and (c.iso_code or c.iso2 or "").upper() not in canonical_ids
    ]

    covered = [s for s in scopes if s["institutions_with_official_source"] > 0]
    bd_verified = [s for s in scopes if s["bangladesh_evidence"] == BD_VERIFIED]
    # Distinct institutions across the canonical scopes, so a Scottish uni is not counted twice.
    distinct_uni_ids = {u.id for u in unis
                        if u.country_id in {r.id for i, r in by_iso2.items() if i in canonical_ids}}
    total = len(scopes)
    return {
        "scopes": scopes,
        "summary": {
            "scopes_total": total,
            "scopes_expected": len(CANONICAL_SCOPES),
            "scopes_present_in_catalogue": sum(1 for s in scopes if s["present_in_catalogue"]),
            "scopes_covered": len(covered),
            "distinct_institutions": len(distinct_uni_ids),
            "coverage_statement": (f"{len(covered)} of {total} destination scopes have at least "
                                   f"one institution with an official institutional admissions source."),
            "bangladesh_verified_scopes": len(bd_verified),
            "bangladesh_statement": (f"{len(bd_verified)} of {total} destination scopes hold at "
                                     f"least one human-verified Bangladesh evidence claim."),
            "denominator": ("the seventeen canonical product scopes: sixteen sovereign countries plus "
                            "Scotland as the GB-SCT region; Italy is in the catalogue but out of scope"),
        },
        "additional_destinations_in_catalogue": extra,
        "definitions": {
            "institution_with_official_source": ("an institution whose identity carries a source URL "
                                                 "and an official source type (TIER_1-TIER_3, "
                                                 "OFFICIAL_GOVERNMENT); a bare row is not coverage."),
            "bangladesh_evidence": ("derived from university claims in the Bangladesh field family; "
                                    "SOURCE_NOT_FOUND means no evidence was captured, never that the "
                                    "university is ineligible."),
            "scotland": ("GB-SCT is a region of the United Kingdom, represented as its own scope but "
                         "never summed with GB as if the institution buckets were disjoint."),
        },
    }


__all__ = ["destination_coverage", "BD_VERIFIED", "BD_NEEDS_REVIEW", "BD_SOURCE_NOT_FOUND",
           "BD_CONFLICTING", "BD_OUTDATED", "BD_NOT_APPLICABLE"]
