"""Campaign 26 (WT2) — independent challenge of the seven University of Glasgow claims.

This deliberately shares no code with the package script that prepares the review
(`campaign26_glasgow_review_package.py`). If both reach the same conclusion through different code,
the conclusion is about the page rather than about a bug in one implementation.

Each claim is challenged against a *different question* from the one the package asked:

| field | the independent question |
|---|---|
| `website` | does the recorded URL resolve to `gla.ac.uk` with HTTP 200 and no hop to another owner? |
| `official_name` | is the full name "University of Glasgow" on the page, not just "Glasgow"? |
| `admissions_page*` | is the page about applying, and does it belong to the level the field names? |
| `established_year` | is 1451 stated as the founding year (not as some other number)? |
| `city` | is Glasgow given as the institution's city (not just as a keyword)? |

It also asserts the state of the register: all seven must still be `NEEDS_REVIEW`. A campaign that
"verifies" a claim on its way to proving it is unverified is a worse outcome than a campaign that
finds nothing.

Usage:
  DATABASE_URL=... ENVIRONMENT=development python scripts/campaign26_glasgow_challenge.py
        [--json PATH] [--md PATH]
"""
from __future__ import annotations

import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict
from urllib.parse import urlparse

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.core.database import SessionLocal  # noqa: E402
from app.models.crm import DataVerification  # noqa: E402
from app.models.education import University  # noqa: E402
from app.services import monitor  # noqa: E402

SLUG = "university-of-glasgow"
EXPECTED_IDS = (88, 89, 90, 91, 92, 110, 111)


def _host(url: str) -> str:
    return (urlparse(url or "").hostname or "").lower().replace("www.", "")


def _text(url: str) -> Dict[str, Any]:
    if not monitor.robots_allowed(url):
        return {"allowed": False, "error": "robots.txt disallows automated retrieval"}
    try:
        page = monitor.fetch(url)
    except Exception as exc:                                   # noqa: BLE001
        return {"allowed": True, "error": f"{type(exc).__name__}: {exc}"[:160]}
    return {"allowed": True, "status": page.get("status"), "final_url": page.get("final_url"),
            "text": " ".join((page.get("text") or "").split())}


def _challenge(claim, uni: University) -> Dict[str, Any]:
    field = (claim.field_name or "").strip()
    value = (claim.field_value or "").strip()
    source = (claim.source_url or "").strip()
    out = {"claim_id": int(claim.id), "field": field, "value": value, "source": source,
           "status": claim.status, "verdict": None, "reason": "", "checked_at":
           datetime.now(timezone.utc).isoformat()}
    page = _text(source)
    if page.get("error"):
        out.update(verdict="SOURCE_UNAVAILABLE", reason=page["error"])
        return out
    text = page["text"]
    host = _host(page["final_url"] or source)
    if not (host == "gla.ac.uk" or host.endswith(".gla.ac.uk")):
        out.update(verdict="CHALLENGED",
                   reason=f"the source now resolves to {host}, not the institution")
        return out
    lowered = text.lower()
    if field == "website":
        ok = host in ("gla.ac.uk",) and int(page["status"] or 0) < 400
        out.update(verdict="CONFIRMED" if ok else "CHALLENGED",
                   reason=f"{host} answers HTTP {page['status']}")
    elif field == "official_name":
        ok = "university of glasgow" in lowered
        out.update(verdict="CONFIRMED" if ok else "CHALLENGED",
                   reason="the page states the full name" if ok else
                          "the page does not state the full name")
    elif field in ("admissions_page", "admissions_page_undergraduate", "admissions_page_graduate"):
        applies = re.search(r"how to apply|apply|application|admission", lowered) is not None
        level = field.split("_")[-1] if field != "admissions_page" else "general"
        levels = {"undergraduate": r"undergraduate|bachelor",
                  "graduate": r"postgraduate|graduate|master|phd|doctoral"}.get(level)
        level_ok = True if levels is None else re.search(levels, lowered) is not None
        out.update(verdict="CONFIRMED" if (applies and level_ok) else "CHALLENGED",
                   reason=f"applying={bool(applies)} level={level}:{bool(level_ok)}")
    elif field == "established_year":
        # Not "1451 appears somewhere": it must appear as a founding statement.
        match = re.search(r"(since|founded|established|in)\D{0,40}(1451)", lowered)
        out.update(verdict="CONFIRMED" if match else "CHALLENGED",
                   reason=("a founding statement names 1451" if match else
                           "1451 was not found in a founding statement"))
    elif field == "city":
        match = re.search(r"university of glasgow[^.]{0,120}glasgow", lowered) or \
            re.search(r"glasgow, scotland", lowered)
        out.update(verdict="CONFIRMED" if match else "CHALLENGED",
                   reason="the page places the institution in Glasgow" if match else
                          "the page does not state the city in context")
    else:
        out.update(verdict="UNCHALLENGED", reason="no independent check for this field")
    return out


def run(db) -> Dict[str, Any]:
    uni = db.query(University).filter(University.slug == SLUG).first()
    if uni is None:
        raise SystemExit(f"no institution with slug {SLUG}")
    claims = (db.query(DataVerification)
              .filter(DataVerification.id.in_(EXPECTED_IDS))
              .order_by(DataVerification.id.asc()).all())
    results = [_challenge(claim, uni) for claim in claims]
    still_pending = [row for row in results if row["status"] == "NEEDS_REVIEW"]
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "institution": {"id": int(uni.id), "slug": uni.slug, "name": uni.name,
                        "confidence": uni.confidence},
        "expected_claim_ids": list(EXPECTED_IDS),
        "found_claim_ids": [row["claim_id"] for row in results],
        "all_still_needs_review": len(still_pending) == len(results),
        "results": results,
        "verdicts": {v: sum(1 for row in results if row["verdict"] == v)
                     for v in {row["verdict"] for row in results}},
    }


def markdown(package: Dict[str, Any]) -> str:
    out = ["# Campaign 26 — independent challenge of the Glasgow claims", "",
           f"*Generated {package['generated_at']} by an implementation that shares no code with the "
           f"review-package script.*", "",
           f"* Claim ids found: {package['found_claim_ids']}",
           f"* All still `NEEDS_REVIEW`: **{package['all_still_needs_review']}**",
           f"* Verdicts: {package['verdicts']}", "",
           "| Claim | Field | Recorded value | Verdict | Reason |", "|---|---|---|---|---|"]
    for row in package["results"]:
        out.append(f"| {row['claim_id']} | `{row['field']}` | `{row['value']}` | "
                   f"**{row['verdict']}** | {row['reason']} |")
    out += ["", "A `CONFIRMED` here is an audit finding, not a verification status: the claims stay",
            "queued until a human `DATA_MANAGER` records a decision.", ""]
    return "\n".join(out)


def main() -> None:
    args = sys.argv[1:]
    json_path = Path(args[args.index("--json") + 1]) if "--json" in args else Path(
        "/home/user/audit-reports/campaign26-glasgow-challenge.json")
    md_path = Path(args[args.index("--md") + 1]) if "--md" in args else Path(
        "/home/user/audit-reports/campaign26-glasgow-challenge.md")
    db = SessionLocal()
    try:
        package = run(db)
    finally:
        db.close()
    json_path.parent.mkdir(parents=True, exist_ok=True)
    json_path.write_text(json.dumps(package, indent=2, ensure_ascii=False))
    md_path.write_text(markdown(package))
    print(f"wrote {md_path}")
    print(f"wrote {json_path}")
    print("verdicts:", package["verdicts"], "| all NEEDS_REVIEW:", package["all_still_needs_review"])


if __name__ == "__main__":
    main()
