"""Campaign 76 — Ask Scholara asked about the *real* captured evidence.

Runs the seven scenarios of the campaign brief against the isolated evidence database, where the
Coventry claims captured in this campaign sit at ``NEEDS_REVIEW``. The point is not to make the
assistant say something impressive; it is to record exactly what it says when the only Bangladesh
evidence we hold has not been approved.

Output is a JSON artifact. Isolation is mandatory.
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import List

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
from app.models.education import Program  # noqa: E402
from app.services import assistant_engine  # noqa: E402

SCENARIOS: List[dict] = [
    {"id": "S1", "question": "Does Coventry University accept a three-year Bangladeshi bachelor's degree?",
     "brief": "verified narrow equivalency"},
    {"id": "S2",
     "question": "Is a Bangladeshi Higher Secondary Certificate accepted for MSc Data Science and "
                 "Computational Intelligence at Coventry University?",
     "brief": "outside the evidence scope"},
    {"id": "S3", "question": "My CGPA is 3.05 on a 4.0 scale. Is that enough for Coventry University?",
     "brief": "CGPA threshold"},
    {"id": "S4", "question": "What are Coventry University's English language requirements?",
     "brief": "general requirement"},
    {"id": "S5", "question": "Am I eligible for MSc Data Science and Computational Intelligence at "
                            "Coventry University with a Bangladeshi bachelor's degree?",
     "brief": "individual eligibility"},
    {"id": "S6", "question": "Do Coventry University and IBA agree on Bangladeshi entry requirements?",
     "brief": "conflicting sources"},
    {"id": "S7", "question": "Do I need a student visa for Coventry University?",
     "brief": "visa"},
]


def main(argv=None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", default="")
    args = parser.parse_args(argv)

    db = SessionLocal()
    artifact = {
        "campaign": 76,
        "generated_at": datetime.now(timezone.utc).replace(tzinfo=None).isoformat() + "Z",
        "isolated_target": _TARGET.describe(),
        "evidence_state_at_question_time": (
            "the Coventry Bangladesh claims captured by this campaign, at NEEDS_REVIEW: "
            "capture is an observation, not an approval"),
        "scenarios": [],
    }
    try:
        coventry = next(
            (p for p in db.execute(select(Program).where(Program.is_published.is_(True))).scalars()
             if (p.university or None) and "coventry" in (p.university.slug or "")), None)
        artifact["programme_context"] = (
            {"institution": coventry.university.name, "programme": coventry.name}
            if coventry is not None else None)
        for scenario in SCENARIOS:
            answer = assistant_engine.ask(db, scenario["question"])
            assessment = (answer.get("data") or {}).get("eligibility_assessment") or {}
            artifact["scenarios"].append({
                **scenario,
                "intent": answer.get("intent"),
                "grounded": answer.get("grounded"),
                "verdict": assessment.get("verdict"),
                "answer": answer.get("answer"),
                "sources": answer.get("sources") or [],
                "assertions": {
                    "no_personal_verdict_language":
                        "you are eligible" not in (answer.get("answer") or "").casefold(),
                    "no_probability":
                        "%" not in (answer.get("answer") or ""),
                    "visa_is_not_admission": (
                        "visa" not in (assessment.get("verdict") or "").lower()),
                },
            })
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
