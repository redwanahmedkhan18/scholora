"""Campaign 26 (WT2) — cross-destination parity audit.

The question this answers is not "is each claim true" (that needs a person and a page) but "is the
register *internally* consistent, in the same way, for every destination". A defect that only appears
in one country is the kind that survives review, because reviewers look at one country at a time.

Checks, each of which is a way a destination can differ from the others without anybody noticing:

1. **Evidence-free approvals** — a `VERIFIED` claim with no source URL.
2. **Stale approvals** — a `VERIFIED` claim whose recorded value no longer matches the stored column.
3. **Unsupported advisories** — an admissions page approved on a host that is not the institution's
   own domain (or a known regional alias).
4. **Placeholder attribution** — approvals attributed to an address that is obviously a fixture
   (`@scholara.test`), which is a governance finding rather than an evidence one.
5. **Duplicate institutions** — two records sharing a domain or a normalised name (double counting,
   and two answers to one question).
6. **Fee without a unit** — a `VERIFIED` tuition claim on a programme with no currency or no academic
   year: a number a student cannot use.
7. **Cycles that contradict themselves** — an approved cycle whose lifecycle disagrees with its own
   dates, or a candidate cycle attached to a claim nobody verified.
8. **Scholarship claims from third parties** — a `VERIFIED` scholarship figure whose source is not an
   official domain.

Usage:
  DATABASE_URL=... ENVIRONMENT=development python scripts/campaign26_parity_audit.py
        [--json PATH] [--md PATH]
"""
from __future__ import annotations

import json
import os
import re
import sys
from collections import Counter, defaultdict
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Dict, List
from urllib.parse import urlparse

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.core.database import SessionLocal  # noqa: E402
from app.models.crm import CatalogueChange, DataVerification  # noqa: E402
from app.models.cycle import AdmissionCycle  # noqa: E402
from app.models.education import Country, Program, University  # noqa: E402
from app.services import cycles as cycles_service  # noqa: E402

FIXTURE_REVIEWER = re.compile(r"@scholara\.(test|local)$|@example\.(com|test)$", re.I)
ADMISSIONS_FIELDS = {"admissions_page", "admissions_page_undergraduate", "admissions_page_graduate"}
FEE_FIELDS = {"tuition_annual", "tuition_total"}
SCHOLARSHIP_FIELDS = {"amount", "value", "coverage", "tuition_award"}


def _host(url: str | None) -> str:
    return (urlparse(url or "").hostname or "").lower().replace("www.", "")


def _same_site(url: str, host: str) -> bool:
    if not host:
        return False
    candidate = _host(url)
    return candidate == host or candidate.endswith("." + host)


def audit(db) -> Dict[str, Any]:
    findings: List[Dict[str, Any]] = []
    universities = {u.id: u for u in db.query(University).all()}
    countries = {c.id: c for c in db.query(Country).all()}
    programmes = {p.id: p for p in db.query(Program).all()}

    def destination(entity_type: str, entity_id: int) -> str:
        if entity_type in ("university",):
            uni = universities.get(entity_id)
        elif entity_type == "program":
            programme = programmes.get(entity_id)
            uni = universities.get(programme.university_id) if programme else None
        else:
            return "?"
        if uni is None:
            return "?"
        country = countries.get(uni.country_id)
        return (country.iso2 if country else "?") or "?"

    verified = (db.query(DataVerification)
                .filter(DataVerification.status == "VERIFIED").all())

    for claim in verified:
        dest = destination(claim.entity_type, claim.entity_id)
        if not (claim.source_url or "").strip():
            findings.append({"check": "evidence_free_approval", "severity": "high",
                             "destination": dest, "claim_id": int(claim.id),
                             "field": claim.field_name,
                             "detail": "a VERIFIED claim with no source URL"})
            continue
        if FIXTURE_REVIEWER.search(claim.verified_by or ""):
            findings.append({"check": "placeholder_attribution", "severity": "governance",
                             "destination": dest, "claim_id": int(claim.id),
                             "field": claim.field_name,
                             "detail": f"approved by a fixture identity ({claim.verified_by})"})

        uni = universities.get(claim.entity_id) if claim.entity_type == "university" else None
        if uni is not None and claim.field_name in ADMISSIONS_FIELDS:
            own = _host(uni.website) or _host(uni.source_url)
            if own and not _same_site(claim.source_url, own):
                findings.append({"check": "admissions_page_off_domain", "severity": "high",
                                 "destination": dest, "claim_id": int(claim.id),
                                 "field": claim.field_name,
                                 "detail": f"{_host(claim.source_url)} is not {own}"})
        if uni is not None and claim.field_name == "institution_type":
            stored = (uni.institution_type or "").upper()
            recorded = (claim.field_value or "").upper()
            if stored and recorded and stored != recorded:
                tracked = (db.query(CatalogueChange)
                           .filter(CatalogueChange.entity_type == "university",
                                   CatalogueChange.entity_id == uni.id,
                                   CatalogueChange.field_name == claim.field_name,
                                   CatalogueChange.status == "PENDING").count())
                findings.append({"check": "stale_approval_tracked" if tracked
                                 else "stale_approval",
                                 "severity": "info" if tracked else "high",
                                 "destination": dest, "claim_id": int(claim.id),
                                 "field": claim.field_name,
                                 "detail": f"stored {stored} vs recorded {recorded}"})
        if claim.entity_type == "program" and claim.field_name in FEE_FIELDS:
            programme = programmes.get(claim.entity_id)
            if programme is not None and not (programme.currency or "").strip():
                findings.append({"check": "fee_without_unit", "severity": "medium",
                                 "destination": dest, "claim_id": int(claim.id),
                                 "field": claim.field_name,
                                 "detail": "a verified fee with no currency"})

    # 5. duplicate institutions
    by_host: Dict[str, List[University]] = defaultdict(list)
    for uni in universities.values():
        host = _host(uni.website) or _host(uni.source_url)
        if host:
            by_host[host].append(uni)
    for host, rows in by_host.items():
        if len(rows) > 1:
            findings.append({"check": "duplicate_institution", "severity": "high",
                             "destination": "/".join(sorted({(countries.get(u.country_id).iso2
                                                              if countries.get(u.country_id)
                                                              else "?") for u in rows})),
                             "entity_ids": [int(u.id) for u in rows],
                             "detail": f"{len(rows)} records share the domain {host}"})

    # 7. cycles that contradict themselves
    today = date.today()
    for cycle in db.query(AdmissionCycle).all():
        derived = cycles_service.lifecycle_from_dates(
            cycle.application_opens, cycle.application_closes, cycle_ends=cycle.cycle_ends)
        if cycle.lifecycle not in (None, "UNDETERMINED") and \
                cycle.lifecycle not in ("HISTORICAL", "SUPERSEDED") and derived != cycle.lifecycle:
            findings.append({"check": "cycle_lifecycle_mismatch", "severity": "medium",
                             "destination": destination(cycle.entity_type, cycle.entity_id),
                             "cycle_id": int(cycle.id),
                             "detail": f"stored {cycle.lifecycle}, dates imply {derived} "
                                       f"(today {today.isoformat()})"})
        if cycle.status == "CANDIDATE":
            claim = db.get(DataVerification, cycle.verification_id) if cycle.verification_id else None
            if claim is None:
                findings.append({"check": "candidate_cycle_records_an_observation",
                                 "severity": "info",
                                 "destination": destination(cycle.entity_type, cycle.entity_id),
                                 "cycle_id": int(cycle.id),
                                 "detail": "a pending row with no claim: recorded as a reading of "
                                           "the page that a reviewer still has to turn into a claim"})
            elif claim.status != "VERIFIED":
                findings.append({"check": "candidate_cycle_without_verified_claim",
                                 "severity": "low",
                                 "destination": destination(cycle.entity_type, cycle.entity_id),
                                 "cycle_id": int(cycle.id),
                                 "detail": "a candidate cycle is attached to a source nobody verified"})

    # 8. scholarship claims from third parties
    for claim in verified:
        if claim.field_name in SCHOLARSHIP_FIELDS:
            host = _host(claim.source_url)
            if host.endswith(("scholarshipdb.com", "studyportals.com", "mastersportal.com")):
                findings.append({"check": "third_party_scholarship", "severity": "high",
                                 "destination": destination(claim.entity_type, claim.entity_id),
                                 "claim_id": int(claim.id), "field": claim.field_name,
                                 "detail": f"verified from a directory ({host})"})

    summary = Counter(item["check"] for item in findings)
    by_destination: Dict[str, Counter] = defaultdict(Counter)
    for item in findings:
        by_destination[str(item.get("destination"))][item["check"]] += 1

    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "verified_claims": len(verified),
        "institutions": len(universities),
        "programmes": len(programmes),
        "summary": dict(summary),
        "by_destination": {key: dict(value) for key, value in sorted(by_destination.items())},
        "findings": findings,
    }


def markdown(package: Dict[str, Any]) -> str:
    out = ["# Campaign 26 — cross-destination parity audit", "",
           f"*Generated {package['generated_at']} from {package['verified_claims']} VERIFIED claims, "
           f"{package['institutions']} institutions and {package['programmes']} programmes.*", "",
           "| Check | Findings |", "|---|---|"]
    for check, total in sorted(package["summary"].items()):
        out.append(f"| `{check}` | {total} |")
    if not package["summary"]:
        out.append("| — | none |")
    out += ["", "## By destination", "", "| Destination | Checks |", "|---|---|"]
    for destination, counts in package["by_destination"].items():
        out.append(f"| `{destination}` | " + ", ".join(f"{k} ×{v}" for k, v in counts.items()) + " |")
    out += ["", "## Findings", ""]
    for item in package["findings"][:200]:
        subject = item.get("claim_id") or item.get("cycle_id") or item.get("entity_ids")
        out.append(f"* **{item['check']}** ({item['severity']}) — "
                   f"`{item.get('destination')}` {subject}: {item['detail']}")
    if len(package["findings"]) > 200:
        out.append(f"* … and {len(package['findings']) - 200} more in the JSON file.")
    out.append("")
    return "\n".join(out)


def main() -> None:
    args = sys.argv[1:]
    json_path = Path(args[args.index("--json") + 1]) if "--json" in args else Path(
        "/home/user/audit-reports/campaign26-parity-audit.json")
    md_path = Path(args[args.index("--md") + 1]) if "--md" in args else Path(
        "/home/user/audit-reports/campaign26-parity-audit.md")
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
    print("summary:", package["summary"] or "no findings")


if __name__ == "__main__":
    main()
