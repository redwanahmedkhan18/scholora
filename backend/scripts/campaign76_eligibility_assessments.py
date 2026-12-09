"""Campaign 76 — the four eligibility demonstrations, honestly labelled.

The campaign's question is narrow: **can Scholara produce a trustworthy YES, NO and UNKNOWN, and
refuse to extend evidence beyond its scope?** This script answers it by running the Campaign 75
engine over four evidence *classes*, and it refuses to blur them:

``REAL_CAPTURED_UNREVIEWED``
    The real Coventry claim captured in this campaign (status ``NEEDS_REVIEW``) against a real
    catalogue programme. No reviewer has approved it, so the honest answer is UNKNOWN.

``PRODUCTION_CLAIM_PATTERN``
    The claim state that exists in production today, replicated in the isolated database: one
    programme requirement carries a VERIFIED claim *and* an unresolved CONFLICTING one. The engine
    must refuse to answer, not pick the friendlier value.

``FIXTURE_SIMULATED_REVIEW``
    A synthetic institution and programme whose statements are approved inside this run to prove the
    engine can reach ELIGIBLE and NOT_ELIGIBLE *when* evidence is verified. The grade threshold used
    in the negative case is the value stated verbatim in the captured IBA sentence (2.25 CGPA on a
    4.0 scale). These are **engine demonstrations, not claims about any real institution**, and the
    fixtures are deleted before the script exits.

Every assessment records its evidence fingerprint, evaluator version and the citations it used.
Isolation is mandatory (see `core/db_isolation.py`).

    SCHOLARA_ISOLATED_DB=1 SCHOLARA_ISOLATED_DB_URL=sqlite:///…/evidence.db \\
        python scripts/campaign76_eligibility_assessments.py --out assessments.json
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

BACKEND = Path(__file__).resolve().parents[1]
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from app.core import db_isolation  # noqa: E402

_TARGET = db_isolation.bootstrap_isolated_environment()
if _TARGET is None:
    raise SystemExit(
        "REFUSED: this script only runs against an isolated database. "
        f"Set {db_isolation.MODE_ENV}=1 and {db_isolation.URL_ENV}=<disposable url>.")

from app.core.database import SessionLocal  # noqa: E402
from sqlalchemy import select  # noqa: E402

# The bootstrap above only works because it ran before this import. Prove it rather than
# assume it: if the engine does not point at the isolated target, stop.
db_isolation.assert_engine_isolated()
from app.models.crm import DataVerification  # noqa: E402
from app.models.education import Country, Program, ProgramRequirement, University  # noqa: E402
from app.services import eligibility_assessment as engine  # noqa: E402
from app.services import review  # noqa: E402

T = "TIER_1_OFFICIAL_UNIVERSITY"
SIM_REVIEWER = "c76-fixture-reviewer@example.test"
FIXTURE_SLUG = "c76-fixture-university"
PATTERN_SLUG = "c76-pattern-university"
FIXTURE_PROGRAM = "c76-fixture-program"

#: Verbatim from the captured IBA sentence (the only value in this fixture that comes from a source).
CAPTURED_THRESHOLD = 2.25

APPLICANT_BANGLADESH_3YR: Dict[str, Any] = {
    "highest_qualification": "Bachelor", "major": "Business Administration",
    "awarding_country": "Bangladesh", "nationality": "Bangladesh",
    "qualification_duration_years": 3, "cgpa": 3.05, "cgpa_scale": 4.0,
    "ielts_overall": 7.0, "ielts_lowest_band": 6.5, "study_gap_years": 1,
}

APPLICANT_BELOW_THRESHOLD = dict(APPLICANT_BANGLADESH_3YR, cgpa=2.10)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _condensed(result: Dict[str, Any]) -> Dict[str, Any]:
    """The payload a reader needs, without the full applicant snapshot repeated four times."""
    return {
        "verdict": result["verdict"],
        "explanation": result["explanation"],
        "evidence_fingerprint": result["evidence_fingerprint"],
        "evaluator_version": result["evaluator_version"],
        "policy_version": result["policy_version"],
        "dimensions": [
            {
                "key": d["key"], "label": d["label"], "mandatory": d["mandatory"],
                "evidence_status": d["evidence_status"],
                "applicant_status": d["applicant_status"], "outcome": d["outcome"],
                "requirement": d["requirement"], "evidence_scope": d["evidence"].get("evidence_scope"),
                "evidence_excerpt": d["evidence"]["evidence_excerpt"],
                "notes": d["notes"], "missing_information": d["missing_information"],
            }
            for d in result["dimensions"]
        ],
        "missing_information": result["missing_information"],
        "citations": result["citations"],
        "conflicts": result["conflicts"],
    }


def _real_coventry(db) -> List[Dict[str, Any]]:
    """C: the real catalogue programme, with the real captured (unreviewed) claims."""
    from app.services import assistant  # noqa: F401  (import side effect: none, keeps parity)

    rows = db.execute(select(Program).where(Program.is_published.is_(True))
                      .order_by(Program.id.asc()).limit(400)).scalars().all()
    coventry = next((p for p in rows
                     if (p.university or None) and "coventry" in (p.university.slug or "")), None)
    if coventry is None:
        return []
    out = []
    for applicant, label in (
        (APPLICANT_BANGLADESH_3YR, "Bangladeshi three-year bachelor's, 3.05/4.0, IELTS 7.0"),
        (dict(APPLICANT_BANGLADESH_3YR, cgpa=3.95, ielts_overall=8.0), "same, but every number well above any minimum"),
    ):
        result = engine.assess(db, coventry, applicant)
        out.append({
            "id": f"C-real-coventry:{label}",
            "evidence_class": "REAL_CAPTURED_UNREVIEWED",
            "institution": coventry.university.name, "program": coventry.name,
            "applicant": label, "why": (
                "The Bangladesh-specific statement and the programme's requirements are captured but "
                "not approved by a reviewer, so no mandatory dimension can be satisfied from evidence."),
            "result": _condensed(result),
        })
    return out


def _production_pattern(db) -> List[Dict[str, Any]]:
    """A programme whose IELTS requirement carries a VERIFIED *and* a CONFLICTING claim - the exact
    state production holds today (program_requirement id 1). Replicated here, in isolation."""
    country = db.execute(select(Country).where(Country.iso2 == "US")).scalars().first()
    if country is None:
        return []
    uni = db.execute(select(University).where(University.slug == PATTERN_SLUG)).scalars().first()
    if uni is None:
        uni = University(country_id=country.id, name="C76 Pattern University",
                         slug="c76-pattern-university", website="https://c76.example.edu",
                         source_url="https://c76.example.edu/", source_type=T, overview="fixture",
                         faqs=[])
        db.add(uni)
        db.flush()
    program = db.execute(select(Program).where(Program.slug == "c76-pattern-program")).scalars().first()
    if program is None:
        program = Program(university_id=uni.id, name="MSc Pattern Studies",
                          slug="c76-pattern-program", degree_level="MASTER", is_published=True,
                          overview="fixture", currency="USD", tuition_annual=18000)
        db.add(program)
        db.flush()
        db.add(ProgramRequirement(program_id=program.id, min_qualification="Bachelor",
                                  min_cgpa=3.0, cgpa_scale=4.0, ielts_overall=6.5))
        db.flush()
    program = db.execute(select(Program).where(Program.slug == "c76-pattern-program")).scalars().first()
    existing = db.execute(select(DataVerification)
                          .where(DataVerification.entity_type == "program_requirement",
                                 DataVerification.entity_id == program.requirement.id)).scalars().all()
    if not existing:
        db.add_all([
            DataVerification(entity_type="program_requirement", entity_id=program.requirement.id,
                             field_name="ielts_overall", field_value="6.5",
                             source_url="https://c76.example.edu/entry", source_type=T,
                             status="VERIFIED", verified_at=_utcnow(), verified_by=SIM_REVIEWER,
                             review_due_at=None),
            DataVerification(entity_type="program_requirement", entity_id=program.requirement.id,
                             field_name="ielts_overall", field_value="6.5",
                             source_url="https://c76.example.edu/other-page",
                             source_type="TIER_7_THIRD_PARTY", status="CONFLICTING",
                             retrieved_at=_utcnow(),
                             conflict_with="the university's own page states a different band floor"),
        ])
        db.commit()
    result = engine.assess(db, db.execute(select(Program).where(Program.slug == "c76-pattern-program")).scalars().first(),
                           APPLICANT_BANGLADESH_3YR)
    return [{
        "id": "C2-production-claim-pattern",
        "evidence_class": "PRODUCTION_CLAIM_PATTERN",
        "institution": "C76 Pattern University (replicates the production claim state)",
        "program": "MSc Pattern Studies",
        "applicant": "Bangladeshi three-year bachelor's, 3.05/4.0, IELTS 7.0",
        "why": ("Production holds a VERIFIED and an unresolved CONFLICTING claim on one programme "
                "requirement. The engine must refuse rather than choose the friendlier value."),
        "result": _condensed(result),
    }]


def _fixtures(db) -> Dict[str, Any]:
    """A + B + D on a clearly synthetic institution, with a simulated reviewer approval."""
    country = db.execute(select(Country).where(Country.iso2 == "US")).scalars().first()
    uni = University(country_id=country.id, name="C76 Fixture University [synthetic]",
                     slug=FIXTURE_SLUG, website="https://c76-fixture.example.edu",
                     source_url="https://c76-fixture.example.edu/", source_type=T,
                     overview="Campaign 76 engine fixture - not a real institution.",
                     confidence="VERIFIED", verified_at=_utcnow(), verified_by=SIM_REVIEWER,
                     review_due_at=None, faqs=[])
    db.add(uni)
    db.flush()
    program = Program(university_id=uni.id, name="MSc Fixture Studies [synthetic]",
                      slug=FIXTURE_PROGRAM, degree_level="MASTER", is_published=True,
                      overview="Campaign 76 engine fixture.", currency="USD", tuition_annual=18000,
                      confidence="VERIFIED", verified_at=_utcnow(), verified_by=SIM_REVIEWER,
                      source_url="https://c76-fixture.example.edu/programmes",
                      source_type=T, review_due_at=None)
    db.add(program)
    db.flush()
    # Synthetic requirements. The CGPA minimum is the threshold the captured IBA sentence states
    # (2.25 on a 4.0 scale); nothing else in this requirement comes from a real institution.
    requirement = ProgramRequirement(
        program_id=program.id, min_qualification="Bachelor", min_cgpa=CAPTURED_THRESHOLD,
        cgpa_scale=4.0, ielts_overall=6.5, ielts_band_min=6.0, confidence="VERIFIED",
        source_url="https://c76-fixture.example.edu/entry-requirements", source_type=T,
        verified_at=_utcnow(), verified_by=SIM_REVIEWER, review_due_at=None)
    db.add(requirement)
    bd_claim = DataVerification(
        entity_type="university", entity_id=uni.id, field_name="bangladesh_eligibility",
        field_value="VERIFIED_BANGLADESH_ELIGIBLE",
        source_url="https://c76-fixture.example.edu/bangladesh",
        source_type=T, retrieved_at=_utcnow(), status="NEEDS_REVIEW",
        evidence_excerpt=("Students must have a three-year bachelor\u2019s and obtained at least a "
                          "Second Class/2.25 CGPA (on a 4.0 scale) or better."),
        evidence_scope="Bangladesh",
        evidence_location="International Qualifications > Bangladesh > Post Graduate Degrees")
    db.add(bd_claim)
    db.commit()

    # The simulated reviewer decision. In production this requires a DATA_MANAGER with MFA; here it
    # is recorded as such so nobody can mistake the fixture for a real verification.
    review.resolve_field(db, bd_claim, status="VERIFIED", actor_email=SIM_REVIEWER,
                         note="Campaign 76 fixture: simulated review of a synthetic statement.")
    db.commit()
    db.refresh(program)
    db.refresh(bd_claim)

    positive = engine.assess(db, program, APPLICANT_BANGLADESH_3YR)
    negative = engine.assess(db, program, APPLICANT_BELOW_THRESHOLD)

    # D: invalidate the supporting evidence and re-run the same assessment.
    fingerprint_before = positive["evidence_fingerprint"]
    review.resolve_field(db, bd_claim, status="CONFLICTING", actor_email=SIM_REVIEWER,
                         note="Campaign 76 fixture: simulated dispute of the equivalency statement.")
    db.commit()
    invalidated = engine.assess(db, program, APPLICANT_BANGLADESH_3YR)

    entry = {
        "fixture_ids": {"university": uni.id, "program": program.id,
                        "requirement": requirement.id, "bangladesh_claim": bd_claim.id},
        "simulated_reviewer": SIM_REVIEWER,
        "positive": positive, "negative": negative, "invalidated": invalidated,
        "fingerprint_before": fingerprint_before,
    }
    return entry


def _cleanup_pattern(db) -> bool:
    """Delete the synthetic production-pattern institution, programme, requirement and its claims."""
    uni = db.execute(select(University).where(University.slug == PATTERN_SLUG)).scalars().first()
    if uni is not None:
        for prog in db.execute(select(Program).where(Program.university_id == uni.id)).scalars().all():
            req_ids = [r.id for r in db.execute(select(ProgramRequirement)
                                                .where(ProgramRequirement.program_id == prog.id)).scalars()]
            if req_ids:
                db.query(DataVerification).filter(
                    DataVerification.entity_type == "program_requirement",
                    DataVerification.entity_id.in_(req_ids)).delete(synchronize_session=False)
            db.query(DataVerification).filter(
                DataVerification.entity_type == "program",
                DataVerification.entity_id == prog.id).delete(synchronize_session=False)
            db.delete(prog)
        db.query(DataVerification).filter(DataVerification.entity_type == "university",
                                          DataVerification.entity_id == uni.id).delete(
            synchronize_session=False)
        db.delete(uni)
        db.commit()
    return db.execute(select(University).where(University.slug == PATTERN_SLUG)).scalars().first() is None


def _residual_fixtures(db) -> Dict[str, int]:
    """Post-condition: no synthetic approval or synthetic institution may survive the run."""
    synthetic = db.execute(
        select(DataVerification).where(DataVerification.verified_by == SIM_REVIEWER)).scalars().all()
    institutions = db.execute(
        select(University).where(University.slug.in_([FIXTURE_SLUG, PATTERN_SLUG]))).scalars().all()
    return {"claims_approved_by_simulated_reviewer": len(synthetic),
            "synthetic_institutions": len(institutions)}


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", default="")
    args = parser.parse_args(argv)

    db = SessionLocal()
    artifact: Dict[str, Any] = {
        "campaign": 76,
        "generated_at": _utcnow().isoformat() + "Z",
        "isolated_target": _TARGET.describe(),
        "evaluator_version": engine.EVALUATOR_VERSION,
        "assessments": [],
        "fixture_demonstrations": {},
        "production_claims_written": 0,
    }
    try:
        artifact["assessments"].extend(_real_coventry(db))
        artifact["assessments"].extend(_production_pattern(db))

        fixture = _fixtures(db)
        artifact["fixture_demonstrations"] = {
            "ids": fixture["fixture_ids"],
            "simulated_reviewer": fixture["simulated_reviewer"],
            "A_positive": {"evidence_class": "FIXTURE_SIMULATED_REVIEW",
                           "why": "Synthetic statement approved inside this run; proves the ELIGIBLE path.",
                           "result": _condensed(fixture["positive"])},
            "B_negative": {"evidence_class": "FIXTURE_SIMULATED_REVIEW",
                           "why": ("Applicant CGPA 2.10/4.0 against a verified 2.25/4.0 minimum - "
                                   "the value stated verbatim in the captured IBA sentence."),
                           "result": _condensed(fixture["negative"])},
            "D_invalidation": {
                "why": "The supporting statement was disputed after an ELIGIBLE assessment.",
                "fingerprint_before": fixture["fingerprint_before"],
                "fingerprint_after": fixture["invalidated"]["evidence_fingerprint"],
                "fingerprint_changed": fixture["fingerprint_before"] != fixture["invalidated"]["evidence_fingerprint"],
                "verdict_after": fixture["invalidated"]["verdict"],
                "result": _condensed(fixture["invalidated"]),
            },
        }
        db.rollback()
        # Remove the synthetic institution and everything under it.
        fixture_uni = db.execute(select(University).where(University.slug == FIXTURE_SLUG)).scalars().first()
        if fixture_uni is not None:
            progs = db.execute(select(Program).where(Program.university_id == fixture_uni.id)).scalars().all()
            for prog in progs:
                req_ids = [r.id for r in db.execute(select(ProgramRequirement)
                                                    .where(ProgramRequirement.program_id == prog.id)).scalars()]
                if req_ids:
                    db.query(DataVerification).filter(
                        DataVerification.entity_type == "program_requirement",
                        DataVerification.entity_id.in_(req_ids)).delete(synchronize_session=False)
                db.query(DataVerification).filter(
                    DataVerification.entity_type == "program",
                    DataVerification.entity_id == prog.id).delete(synchronize_session=False)
                db.delete(prog)
            db.query(DataVerification).filter(DataVerification.entity_type == "university",
                                              DataVerification.entity_id == fixture_uni.id).delete(
                synchronize_session=False)
            db.delete(fixture_uni)
            db.commit()
        artifact["fixture_cleaned_up"] = fixture_uni is None
        # The production-pattern fixture is synthetic too, and leaving it behind would put fiction in
        # the register a later reader might mistake for a real institution (found during Campaign 76:
        # the first run left `c76-pattern-university` and a dangling requirement behind).
        artifact["pattern_cleaned_up"] = _cleanup_pattern(db)
        artifact["residual_fixtures"] = _residual_fixtures(db)
    finally:
        db.close()

    payload = json.dumps(artifact, indent=2, ensure_ascii=False)
    if args.out:
        Path(args.out).write_text(payload + "\n", encoding="utf-8")
        print(f"wrote {args.out}")
    else:
        print(payload)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
