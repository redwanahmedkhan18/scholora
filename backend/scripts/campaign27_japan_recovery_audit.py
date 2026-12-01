"""Campaign 27 — the Japan catalogue recovery, institution by institution.

Thirteen Japanese institutions were withheld from the register-derived state by a single row each:
`bangladesh_eligibility = BANGLADESH_ELIGIBILITY_NOT_VERIFIED`, `status UNVERIFIED`, `source_url NULL`.
This script does not change any of them. It re-reads each institution's own admissions page, records
what it found, and states - per institution - what the register now derives and what remains unknown.

Three things are kept apart on purpose, because the defect was that they were one thing:

* **the placeholder** - what the row says, and the fact that it has no source at all;
* **the institutions's own evidence** - the verified fields, re-read live here;
* **the cohort question** - whether a Bangladeshi applicant is eligible, which stays unanswered until
  somebody records a sourced claim.

Usage:
  DATABASE_URL=... ENVIRONMENT=development python scripts/campaign27_japan_recovery_audit.py
        [--json PATH] [--md PATH]
"""
from __future__ import annotations

import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List
from urllib.parse import urlparse

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.core.database import SessionLocal  # noqa: E402
from app.models.crm import DataVerification  # noqa: E402
from app.models.education import Country, University  # noqa: E402
from app.services import bangladesh, review  # noqa: E402

PLACEHOLDERS = ("BANGLADESH_ELIGIBILITY_NOT_VERIFIED",
               "INTERNATIONAL_ADMISSIONS_OPEN_BANGLADESH_UNCONFIRMED")
ADMISSION_WORDS = re.compile(r"admission|apply|application|entry requirement|how to apply", re.I)


def _host(url: str) -> str:
    return (urlparse(url or "").hostname or "").lower().replace("www.", "")


def _fetch(url: str) -> Dict[str, Any]:
    from app.services import monitor

    out: Dict[str, Any] = {"url": url, "status": None, "final_url": None, "ok": False,
                           "error": None, "excerpt": ""}
    try:
        if not monitor.robots_allowed(url):
            out["error"] = "robots.txt disallows automated retrieval"
            return out
        page = monitor.fetch(url)
        out["status"] = page.get("status")
        out["final_url"] = page.get("final_url") or url
        text = " ".join((page.get("text") or "").replace("\xa0", " ").split())
        # Strip markup so the excerpt is what a reader sees.
        plain = " ".join(re.sub(r"<[^>]+>", " ", text).split())
        match = ADMISSION_WORDS.search(plain)
        out["excerpt"] = plain[max(0, match.start() - 100):match.end() + 140] if match else ""
        out["ok"] = bool(page.get("status") and int(page["status"]) < 400 and match)
        if not out["ok"] and not out["error"]:
            out["error"] = (f"HTTP {page.get('status')}: the page does not discuss applying"
                            if page.get("status") else "no answer")
        if _host(out["final_url"]) != _host(url):
            out["error"] = f"redirected to {_host(out['final_url'])}"
            out["ok"] = False
    except Exception as exc:                                    # noqa: BLE001
        out["error"] = f"{type(exc).__name__}: {exc}"[:160]
    return out


def audit(db) -> Dict[str, Any]:
    country = db.query(Country).filter(Country.iso2 == "JP").first()
    if country is None:
        raise SystemExit("Japan is not in this database")
    institutions = (db.query(University).filter(University.country_id == country.id)
                    .order_by(University.id.asc()).all())
    rows: List[Dict[str, Any]] = []
    for uni in institutions:
        claims = (db.query(DataVerification)
                  .filter(DataVerification.entity_type == "university",
                          DataVerification.entity_id == uni.id)
                  .order_by(DataVerification.id.asc()).all())
        placeholder = next((c for c in claims if c.field_name == "bangladesh_eligibility"
                            and (c.field_value or "") in PLACEHOLDERS
                            and not (c.source_url or "").strip()), None)
        derivation = review.explain_entity_state(db, "university", uni.id)
        core_verified = [c.field_name for c in claims
                         if c.status == "VERIFIED" and c is not placeholder
                         and c.field_name not in ("bangladesh_eligibility", "admission_constraints")]
        eligibility = bangladesh.eligibility(db, university_id=uni.id)
        admission_claim = next((c for c in claims
                                if c.field_name == "admissions_page"
                                and c.status == "VERIFIED" and c.source_url), None)
        live = _fetch(admission_claim.source_url) if admission_claim else {
            "ok": False, "error": "no verified admissions page on record"}
        rows.append({
            "institution": {"id": int(uni.id), "slug": uni.slug, "name": uni.name,
                            "website": uni.website},
            "placeholder": None if placeholder is None else {
                "claim_id": int(placeholder.id), "field": placeholder.field_name,
                "value": placeholder.field_value, "status": placeholder.status,
                "source_url": placeholder.source_url,
                "source_type": placeholder.source_type},
            "core_verified_fields": sorted(core_verified),
            "derivation": {"state": derivation["state"], "reason": derivation["reason"],
                           "supplementary": derivation.get("supplementary")},
            "presentable": derivation["state"] == "VERIFIED",
            "bangladesh_eligibility": {"status": eligibility["status"],
                                       "verified": eligibility["verified"],
                                       "source_url": eligibility["source_url"]},
            "admissions_page": None if admission_claim is None else {
                "claim_id": int(admission_claim.id), "url": admission_claim.source_url,
                "retrieved_at": admission_claim.retrieved_at.isoformat()
                if admission_claim.retrieved_at else None},
            "live_check": live,
        })
    affected = [row for row in rows if row["placeholder"]]
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "japan_institutions": len(rows),
        "affected_by_placeholder": len(affected),
        "presentable_now": sum(1 for row in rows if row["presentable"]),
        "eligibility_verified_anywhere": sum(1 for row in rows
                                            if row["bangladesh_eligibility"]["verified"]),
        "live_admissions_confirmed": sum(1 for row in rows if row["live_check"].get("ok")),
        "institutions": rows,
        "cause": ("scripts/campaign16_japan_import.py wrote one "
                  "bangladesh_eligibility row per institution with no source and status UNVERIFIED "
                  "whenever it had no Bangladesh-specific evidence. The register-derived state "
                  "required every registered field to be approved, so an absence of knowledge about a "
                  "cohort withheld the institution's identity and admissions pages."),
        "fix": ("app/services/review.py derives cohort-conditional fields (SUPPLEMENTARY_FIELDS) on a "
                "separate axis: they cannot withhold the institution and cannot promote it. The "
                "importer no longer writes an unsourced eligibility row at all."),
        "what_remains": ("Bangladeshi eligibility is still not verified for any of these institutions, "
                         "and is still reported as such. What changed is that the institution can be "
                         "described without it."),
    }


def markdown(package: Dict[str, Any]) -> str:
    out = ["# Campaign 27 — Japan catalogue recovery", "",
           f"*Generated {package['generated_at']}. Nothing in this file is an approval: the register "
           f"was not modified by the audit that produced it.*", "",
           f"* Institutions in Japan: **{package['japan_institutions']}**",
           f"* Affected by the placeholder: **{package['affected_by_placeholder']}**",
           f"* Presentable now (register-derived): **{package['presentable_now']}**",
           f"* Bangladesh eligibility verified anywhere: **{package['eligibility_verified_anywhere']}**",
           f"* Admissions pages re-read live and confirmed: **{package['live_admissions_confirmed']}**",
           "",
           "## Cause", "", package["cause"], "",
           "## Fix", "", package["fix"], "",
           "## What remains", "", package["what_remains"], "",
           "## Institution by institution", "",
           "| # | Institution | Placeholder row | Derived state | Presentable | Bangladesh eligibility "
           "| Live admissions re-read |",
           "|---|---|---|---|---|---|---|"]
    for row in package["institutions"]:
        inst = row["institution"]
        placeholder = (f"{row['placeholder']['claim_id']} (no source)"
                       if row["placeholder"] else "—")
        eligibility = row["bangladesh_eligibility"]
        elig = f"{eligibility['status']} ({'verified' if eligibility['verified'] else 'not verified'})"
        live = row["live_check"]
        live_text = (f"HTTP {live.get('status')} ✓" if live.get("ok")
                     else (live.get("error") or "not read"))
        out.append(f"| {inst['id']} | {inst['name']} | {placeholder} | "
                   f"{row['derivation']['state']}"
                   f"{' / ' + row['derivation']['reason'] if row['derivation']['reason'] else ''} | "
                   f"{'yes' if row['presentable'] else 'no'} | {elig} | {live_text} |")
    out.append("")
    out.append("### Evidence per institution")
    out.append("")
    for row in package["institutions"]:
        out.append(f"* **{row['institution']['name']}** (#{row['institution']['id']}) — verified "
                   f"fields: {', '.join(row['core_verified_fields']) or 'none'}")
        if row["live_check"].get("excerpt"):
            out.append(f"  * re-read {row['live_check']['final_url']}: "
                       f"“{row['live_check']['excerpt'][:240]}”")
        elif row["live_check"].get("error"):
            out.append(f"  * re-read failed: {row['live_check']['error']}")
    out.append("")
    return "\n".join(out)


def main() -> None:
    args = sys.argv[1:]
    json_path = Path(args[args.index("--json") + 1]) if "--json" in args else Path(
        "/home/user/audit-reports/campaign27-japan-recovery.json")
    md_path = Path(args[args.index("--md") + 1]) if "--md" in args else Path(
        "/home/user/audit-reports/campaign27-japan-catalogue-recovery.md")
    db = SessionLocal()
    try:
        package = audit(db)
    finally:
        db.close()
    json_path.parent.mkdir(parents=True, exist_ok=True)
    json_path.write_text(json.dumps(package, indent=2, ensure_ascii=False))
    md_path.write_text(markdown(package))
    print(f"wrote {md_path}")
    print(f"wrote {json_path}")
    print(f"affected={package['affected_by_placeholder']} presentable={package['presentable_now']} "
          f"live_confirmed={package['live_admissions_confirmed']}")


if __name__ == "__main__":
    main()
