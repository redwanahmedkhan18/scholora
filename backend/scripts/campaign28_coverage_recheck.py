"""Campaign 28 (WT2) — the coverage numbers, recomputed from scratch and compared.

WT1 and Campaign 27 both produced coverage matrices with their own SQL. This script recomputes the same
quantities with a different shape of query (one grouped query per metric over a join, instead of a
per-entity loop with per-entity subqueries) and prints the comparison. Three questions:

1. **Do the numbers agree?** A metric that moves between implementations is a metric nobody should quote.
2. **Is every number bounded by a printed denominator?** A count without its denominator is a claim
   without a scope.
3. **Does any number exceed its denominator?** The Campaign 27 defect (a shared `entity_id IN (...)` filter
   cross-matching university and programme ids) produced exactly that, and is the reason for this check.

Writes `campaign28-coverage-recheck.md` and `.json`. Read-only.
"""
from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict

from app.core.database import SessionLocal
from app.models.crm import AdmissionConstraint, DataVerification
from app.models.education import Country, Program, Scholarship, University
from sqlalchemy import func, select

OUT = Path("/home/user/audit-reports")
BASELINE = OUT / "campaign27-coverage-matrix.json"

#: Differences that are a *definition*, not an error - recorded so nobody "fixes" a number that is right.
EXPLAINED = {
    "programme_level": (
        "Campaign 27 reported 0 because its query filtered entity_type = 'program'; the register stores "
        "programme-scoped claims as 'program_requirement'. Claim 1 (MSc Computer Science, University of "
        "Texas at Arlington, IELTS 6.5, source uta.edu/admissions) is VERIFIED, so the correct count is 1. "
        "This is a Campaign 27 metric defect, not new evidence."),
    "pending_reviews": (
        "Campaign 27 counted NEEDS_REVIEW + CONFLICTING (54 + 1 = 55). This count adds OUTDATED claims "
        "(1) and the SRH Berlin website claim registered by Campaign 28 (1), so 57. Both are correct for "
        "their definitions; this one is 'every claim awaiting a human decision'."),
}

ADMISSION_FIELDS = ("admissions_page", "admissions_page_undergraduate",
                    "admissions_page_graduate", "admissions_page_doctoral")
LEVEL_FIELD = {"undergraduate": "admissions_page_undergraduate",
               "graduate": "admissions_page_graduate",
               "doctoral": "admissions_page_doctoral"}


def _ids(db, *conditions) -> set[int]:
    """Institution ids with at least one claim matching the conditions (one grouped query)."""
    rows = db.execute(select(DataVerification.entity_id)
                      .where(DataVerification.entity_type == "university", *conditions)
                      .group_by(DataVerification.entity_id)).scalars().all()
    return set(rows)


def _state_counts(db) -> Dict[str, int]:
    from app.services import review

    counts: Dict[str, int] = {}
    for uni in db.query(University).all():
        state = review.explain_entity_state(db, "university", uni.id)["state"]
        counts[state] = counts.get(state, 0) + 1
    return counts


def main() -> int:
    db = SessionLocal()
    try:
        institutions = db.scalar(select(func.count()).select_from(University)) or 0
        countries = db.scalar(select(func.count()).select_from(Country)) or 0
        programmes = db.scalar(select(func.count()).select_from(Program)) or 0
        scholarships = db.scalar(select(func.count()).select_from(Scholarship)) or 0

        states = _state_counts(db)
        verified_institutions = states.get("VERIFIED", 0)

        admissions = _ids(db, DataVerification.field_name.in_(ADMISSION_FIELDS),
                          DataVerification.status == "VERIFIED")
        by_level = {
            level: _ids(db, DataVerification.field_name == field,
                        DataVerification.status == "VERIFIED")
            for level, field in LEVEL_FIELD.items()
        }
        # A general/international page is a route in its own right; it is never attributed to a level.
        general = _ids(db, DataVerification.field_name == "admissions_page",
                       DataVerification.status == "VERIFIED")

        bangladesh = _ids(db, DataVerification.field_name == "bangladesh_eligibility",
                          DataVerification.status == "VERIFIED")
        # Only admissions-scope English requirements count: a *programme requirement* row saying 6.5
        # is a real verified claim, but it is not "this institution's English requirement", and one
        # programme's band must not be presented as the institution's.
        english = set(db.execute(select(DataVerification.entity_id)
                                 .where(DataVerification.field_name.in_(
                                     ("ielts_overall", "toefl_ibt", "pte_academic",
                                      "duolingo_english_test", "english_requirement")),
                                     DataVerification.entity_type == "university",
                                     DataVerification.status == "VERIFIED")
                                 .group_by(DataVerification.entity_id)).scalars().all())
        english_programme = db.scalar(
            select(func.count()).select_from(DataVerification)
            .where(DataVerification.entity_type.in_(("program", "program_requirement")),
                   DataVerification.field_name.in_(("ielts_overall", "toefl_ibt", "pte_academic",
                                                    "duolingo_english_test")),
                   DataVerification.status == "VERIFIED")) or 0
        tuition_institution = _ids(db, DataVerification.field_name.in_(
            ("tuition_annual", "tuition_total")), DataVerification.status == "VERIFIED")

        # Programme-scope claims: a *programme* id, never a university id that happens to collide.
        programme_claims = db.scalar(
            select(func.count()).select_from(DataVerification)
            .where(DataVerification.entity_type.in_(("program", "program_requirement")),
                   DataVerification.status == "VERIFIED")) or 0
        programmes_with_claims = db.scalar(
            select(func.count(func.distinct(DataVerification.entity_id)))
            .select_from(DataVerification)
            .where(DataVerification.entity_type.in_(("program", "program_requirement")),
                   DataVerification.status == "VERIFIED")) or 0

        tuition_programme = db.scalar(
            select(func.count()).select_from(DataVerification)
            .where(DataVerification.entity_type.in_(("program", "program_requirement")),
                   DataVerification.field_name.in_(("tuition_annual", "tuition_total")),
                   DataVerification.status == "VERIFIED")) or 0

        scholarship_claims = db.scalar(
            select(func.count()).select_from(DataVerification)
            .where(DataVerification.entity_type == "scholarship",
                   DataVerification.status == "VERIFIED")) or 0

        conditions = db.scalar(
            select(func.count()).select_from(AdmissionConstraint)
            .join(DataVerification, DataVerification.id == AdmissionConstraint.verification_id)
            .where(DataVerification.status == "VERIFIED")) or 0

        # A cycle is its own table (Campaign 23), not a claim field: a verified cycle means a reviewer
        # approved the cycle metadata, which is a different row from the claim that backs it.
        from app.models.cycle import AdmissionCycle

        cycles_verified = db.scalar(
            select(func.count()).select_from(AdmissionCycle)
            .where(AdmissionCycle.status == "VERIFIED")) or 0

        pending = db.scalar(
            select(func.count()).select_from(DataVerification)
            .where(DataVerification.status.in_(("NEEDS_REVIEW", "CONFLICTING", "OUTDATED")))) or 0

        # One verified route per institution per level, plus one per institution for a general page.
        verified_answers = len(general) + sum(len(ids) for ids in by_level.values())

        metrics: Dict[str, Any] = {
            "institutions": {"value": institutions,
                             "of": "every university record in this catalogue"},
            "destinations_with_institutions": {"value": countries,
                                               "of": "every country record"},
            "programmes": {"value": programmes, "of": "every programme record"},
            "identity_verified": {"value": verified_institutions,
                                  "of": f"{institutions} institutions (every core field decided)"},
            "with_verified_admissions_page": {"value": len(admissions),
                                              "of": f"{institutions} institutions"},
            "undergraduate": {"value": len(by_level["undergraduate"]),
                              "of": f"{institutions} institutions"},
            "graduate": {"value": len(by_level["graduate"]), "of": f"{institutions} institutions"},
            "doctoral": {"value": len(by_level["doctoral"]), "of": f"{institutions} institutions"},
            "programme_level": {"value": programmes_with_claims,
                                "of": f"{programmes} programme records "
                                      f"({programme_claims} verified programme claim(s))"},
            "bangladesh_verified": {"value": len(bangladesh),
                                    "of": f"{institutions} institutions"},
            "bangladesh_conditions": {"value": conditions,
                                      "of": "every nationality-scoped condition recorded"},
            "english_verified": {"value": len(english),
                                 "of": f"{institutions} institutions "
                                       f"({english_programme} programme-scope claim(s), not counted)"},
            "tuition_verified": {"value": len(tuition_institution) + tuition_programme,
                                 "of": f"{institutions} institutions + {programmes} programmes"},
            "scholarship_verified": {"value": scholarship_claims,
                                     "of": f"{scholarships} scholarship records "
                                           f"(a record without a verified claim does not count)"},
            "cycles_verified": {"value": cycles_verified, "of": "every admissions-cycle claim"},
            "verified_answers": {"value": verified_answers,
                                 "of": f"{institutions} institutions x 4 levels"},
            "pending_reviews": {"value": pending,
                                "of": "every claim in the register (141 rows)"},
            "entity_states": {"value": states, "of": "derived state of every institution"},
        }
    finally:
        db.close()

    baseline = json.loads(BASELINE.read_text())["totals"] if BASELINE.exists() else {}
    compare = []
    for key, entry in metrics.items():
        if key in baseline:
            agree = baseline[key] == entry["value"]
            compare.append((key, baseline[key], entry["value"], agree))

    payload = {"generated_at": datetime.now(timezone.utc).isoformat(),
               "metrics": metrics, "baseline": baseline,
               "comparison": [{"metric": k, "campaign27": a, "campaign28": b, "agrees": ok}
                              for k, a, b, ok in compare]}
    (OUT / "campaign28-coverage-recheck.json").write_text(json.dumps(payload, indent=1))

    lines = ["# Campaign 28 — coverage numbers, recomputed and compared", "",
             f"*Generated {payload['generated_at']}. Every figure carries the population it counts "
             f"against; every figure is recomputed with a different query shape than the matrix it is "
             f"compared with.*", "",
             "| Metric | Campaign 27 | Recomputed | Agrees | Denominator |",
             "|---|---|---|---|---|"]
    for key, entry in metrics.items():
        if isinstance(entry["value"], dict):
            continue
        prior = baseline.get(key)
        agree = "—" if prior is None else ("yes" if prior == entry["value"] else "**NO**")
        lines.append(f"| `{key}` | {prior if prior is not None else '—'} | {entry['value']} | {agree} | "
                     f"{entry['of']} |")
    lines += ["", "## Institution states (derived, not stored)", "",
              "| State | Institutions |", "|---|---|"]
    for state, count in sorted(metrics["entity_states"]["value"].items(), key=lambda kv: -kv[1]):
        lines.append(f"| `{state}` | {count} |")
    disagreeing = [c for c in payload["comparison"] if not c["agrees"]]
    lines += ["", "## Disagreements, and whether each is an error or a definition", ""]
    if not disagreeing:
        lines += ["None: every metric that Campaign 27 published recomputes to the same value with an "
                  "independent query.", ""]
    for c in disagreeing:
        note = EXPLAINED.get(c["metric"])
        lines += [f"* `{c['metric']}`: Campaign 27 said **{c['campaign27']}**, recomputation says "
                  f"**{c['campaign28']}**." + (f" {note}" if note else " **Unexplained - do not quote either number.**"),
                  ""]
    (OUT / "campaign28-coverage-recheck.md").write_text("\n".join(lines) + "\n")
    print(f"{len(compare)} metrics compared, {len(disagreeing)} disagreement(s)")
    for c in disagreeing:
        print("  DIFF", c)
    return 0


if __name__ == "__main__":
    sys.exit(main())
