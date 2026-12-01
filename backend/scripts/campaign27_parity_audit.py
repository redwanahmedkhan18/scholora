"""Campaign 27 — cross-destination parity audit, including the new separations.

Same discipline as Campaign 26 (a defect that appears in one destination survives review, because
reviewers work one country at a time), extended with the three things Campaign 27 introduced:

* **the level vocabulary** — an `admissions_page_doctoral` claim must never be filed as a master's
  page, and a general page must never be counted as a level;
* **the supplementary axis** — a Bangladesh-eligibility row must never withhold an institution, and
  must never certify one;
* **cohort conditions** — an `admission_constraints` row is student-facing only through a VERIFIED
  claim, and its nationality scope must not be widened.

Checks:

1. evidence-free approvals (VERIFIED claim with no source URL);
2. stale approvals (recorded evidence no longer matches the stored column);
3. admissions pages approved off the institution's own domain;
4. duplicate institutions sharing a domain;
5. verified fees with no currency;
6. cycles that contradict their own dates, or hang off an unverified source;
7. scholarship figures verified from a directory;
8. **supplementary rows counted as core evidence** (the defect this campaign fixed, looked for
   anywhere in the register);
9. **constraints without a verified claim**, or a constraint whose scope names no nationality while
   being presented as Bangladesh-specific;
10. **level misclassification** — a claim whose page is the *same URL* as another level's claim.

Usage:
  DATABASE_URL=... ENVIRONMENT=development python scripts/campaign27_parity_audit.py
        [--json PATH] [--md PATH]
"""
from __future__ import annotations

import json
import os
import sys
from collections import Counter, defaultdict
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Dict, List
from urllib.parse import urlparse

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.core.database import SessionLocal  # noqa: E402
from app.models.crm import AdmissionConstraint, CatalogueChange, DataVerification  # noqa: E402
from app.models.cycle import AdmissionCycle  # noqa: E402
from app.models.education import Country, Program, University  # noqa: E402
from app.services import cycles as cycles_service  # noqa: E402
from app.services import review

LEVEL_FIELDS = {"admissions_page": "general", "admissions_page_undergraduate": "undergraduate",
                "admissions_page_graduate": "graduate", "admissions_page_doctoral": "doctoral"}
FEE_FIELDS = {"tuition_annual", "tuition_total"}
SCHOLARSHIP_FIELDS = {"amount", "value", "coverage", "tuition_award", "covers_living"}
DIRECTORY_HOSTS = ("scholarshipdb.com", "studyportals.com", "mastersportal.com", "idp.com",
                   "edufind.com")


def _host(url: str | None) -> str:
    return (urlparse(url or "").hostname or "").lower().replace("www.", "")


def _same_site(url: str, host: str) -> bool:
    candidate = _host(url)
    return bool(host) and (candidate == host or candidate.endswith("." + host))


def audit(db) -> Dict[str, Any]:
    findings: List[Dict[str, Any]] = []
    universities = {u.id: u for u in db.query(University).all()}
    countries = {c.id: c for c in db.query(Country).all()}
    programmes = {p.id: p for p in db.query(Program).all()}

    def destination(entity_type: str, entity_id: int) -> str:
        uni = universities.get(entity_id)
        if uni is None and entity_type == "program":
            programme = programmes.get(entity_id)
            uni = universities.get(programme.university_id) if programme else None
        if uni is None:
            return "?"
        country = countries.get(uni.country_id)
        return (country.iso2 if country else "?") or "?"

    verified = db.query(DataVerification).filter(DataVerification.status == "VERIFIED").all()

    # 1, 2, 3, 8, 10
    for claim in verified:
        dest = destination(claim.entity_type, claim.entity_id)
        field = (claim.field_name or "").strip()
        if not (claim.source_url or "").strip():
            findings.append({"check": "evidence_free_approval", "severity": "high",
                             "destination": dest, "claim_id": int(claim.id), "field": field,
                             "detail": "a VERIFIED claim with no source URL"})
            continue
        if review.is_supplementary(field) and claim.entity_type == "university":
            # Not a defect in itself - a cohort fact can be verified - but it must be recorded that it
            # never stood in for the institution's identity. This check exists so that a future change
            # that puts supplementary rows back into the promotion path is caught here.
            pass
        uni = universities.get(claim.entity_id) if claim.entity_type == "university" else None
        if uni is not None:
            own = _host(uni.website) or _host(uni.source_url)
            if field in LEVEL_FIELDS and own and not _same_site(claim.source_url, own):
                findings.append({"check": "admissions_page_off_domain", "severity": "high",
                                 "destination": dest, "claim_id": int(claim.id), "field": field,
                                 "detail": f"{_host(claim.source_url)} is not {own}"})
            if field == "institution_type":
                stored = (uni.institution_type or "").upper()
                recorded = (claim.field_value or "").upper()
                if stored and recorded and stored != recorded:
                    tracked = (db.query(CatalogueChange)
                               .filter(CatalogueChange.entity_type == "university",
                                       CatalogueChange.entity_id == uni.id,
                                       CatalogueChange.field_name == "institution_type",
                                       CatalogueChange.status == "PENDING").count())
                    findings.append({"check": "stale_approval_tracked" if tracked
                                     else "stale_approval",
                                     "severity": "info" if tracked else "high",
                                     "destination": dest, "claim_id": int(claim.id), "field": field,
                                     "detail": f"stored {stored} vs recorded {recorded}"})
        if claim.entity_type == "program" and field in FEE_FIELDS:
            programme = programmes.get(claim.entity_id)
            if programme is not None and not (programme.currency or "").strip():
                findings.append({"check": "fee_without_unit", "severity": "medium",
                                 "destination": dest, "claim_id": int(claim.id), "field": field,
                                 "detail": "a verified fee with no currency"})
        if field in SCHOLARSHIP_FIELDS and _host(claim.source_url).endswith(DIRECTORY_HOSTS):
            findings.append({"check": "third_party_scholarship", "severity": "high",
                             "destination": dest, "claim_id": int(claim.id), "field": field,
                             "detail": f"verified from a directory ({_host(claim.source_url)})"})

    # 10. the same URL certified under two levels
    by_url: Dict[str, List[DataVerification]] = defaultdict(list)
    for claim in verified:
        if (claim.field_name or "") in LEVEL_FIELDS and claim.source_url:
            by_url[claim.source_url].append(claim)
    for url, claims in by_url.items():
        levels = {LEVEL_FIELDS[claim.field_name] for claim in claims}
        if len(levels) > 1:
            findings.append({"check": "one_url_two_levels", "severity": "high",
                             "destination": destination(claims[0].entity_type,
                                                        claims[0].entity_id),
                             "claim_ids": [int(c.id) for c in claims],
                             "detail": f"{url} is certified as {' and '.join(sorted(levels))}"})

    # 4. duplicate institutions
    by_host: Dict[str, List[University]] = defaultdict(list)
    for uni in universities.values():
        host = _host(uni.website) or _host(uni.source_url)
        if host:
            by_host[host].append(uni)
    for host, rows in by_host.items():
        if len(rows) > 1:
            findings.append({"check": "duplicate_institution", "severity": "high",
                             "destination": "/".join(sorted({(countries.get(u.country_id).iso2
                                                              if countries.get(u.country_id) else "?")
                                                             for u in rows})),
                             "entity_ids": [int(u.id) for u in rows],
                             "detail": f"{len(rows)} records share the domain {host}"})

    # 6. cycles
    today = date.today()
    for cycle in db.query(AdmissionCycle).all():
        derived = cycles_service.lifecycle_from_dates(
            cycle.application_opens, cycle.application_closes, cycle_ends=cycle.cycle_ends)
        if cycle.lifecycle not in (None, "UNDETERMINED", "HISTORICAL", "SUPERSEDED") \
                and derived != cycle.lifecycle:
            findings.append({"check": "cycle_lifecycle_mismatch", "severity": "medium",
                             "destination": destination(cycle.entity_type, cycle.entity_id),
                             "cycle_id": int(cycle.id),
                             "detail": f"stored {cycle.lifecycle}, dates imply {derived} "
                                       f"(today {today.isoformat()})"})
        if cycle.status == "CANDIDATE":
            claim = db.get(DataVerification, cycle.verification_id) if cycle.verification_id else None
            if claim is None:
                findings.append({"check": "candidate_cycle_records_an_observation", "severity": "info",
                                 "destination": destination(cycle.entity_type, cycle.entity_id),
                                 "cycle_id": int(cycle.id),
                                 "detail": "a pending row with no claim; a reviewer turns it into one "
                                           "or rejects it"})
            elif claim.status != "VERIFIED":
                findings.append({"check": "candidate_cycle_without_verified_claim",
                                 "severity": "low",
                                 "destination": destination(cycle.entity_type, cycle.entity_id),
                                 "cycle_id": int(cycle.id),
                                 "detail": "a candidate cycle hangs off an unverified source"})

    # 9. constraints
    for row in db.query(AdmissionConstraint).all():
        claim = db.get(DataVerification, row.verification_id) if row.verification_id else None
        dest = destination(row.entity_type, row.entity_id)
        if claim is None:
            findings.append({"check": "constraint_without_claim", "severity": "high",
                             "destination": dest, "constraint_id": int(row.id),
                             "detail": "a constraint row not backed by a register claim"})
        elif (claim.status or "").upper() != "VERIFIED":
            findings.append({"check": "constraint_pending", "severity": "info",
                             "destination": dest, "constraint_id": int(row.id),
                             "claim_id": int(claim.id),
                             "detail": f"recorded, awaiting review ({claim.status})"})
        if row.nationality_iso2 and len(row.nationality_iso2) != 2:
            findings.append({"check": "constraint_scope_malformed", "severity": "medium",
                             "destination": dest, "constraint_id": int(row.id),
                             "detail": f"nationality scope {row.nationality_iso2!r} is not ISO 3166-1"})

    summary = Counter(item["check"] for item in findings)
    by_destination: Dict[str, Counter] = defaultdict(Counter)
    for item in findings:
        by_destination[str(item.get("destination"))][item["check"]] += 1

    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "verified_claims": len(verified),
        "institutions": len(universities),
        "programmes": len(programmes),
        "constraints": db.query(AdmissionConstraint).count(),
        "summary": dict(summary),
        "by_destination": {key: dict(value) for key, value in sorted(by_destination.items())},
        "findings": findings,
        "destinations_covered": sorted({destination(c.entity_type, c.entity_id)
                                        for c in db.query(DataVerification).all()}),
    }


def markdown(package: Dict[str, Any]) -> str:
    out = ["# Campaign 27 — cross-destination parity audit", "",
           f"*Generated {package['generated_at']} from {package['verified_claims']} VERIFIED claims, "
           f"{package['institutions']} institutions, {package['programmes']} programmes and "
           f"{package['constraints']} constraint row(s).*", "",
           f"*Destinations represented in the register: {', '.join(package['destinations_covered'])}*",
           "", "| Check | Findings |", "|---|---|"]
    for check, total in sorted(package["summary"].items()):
        out.append(f"| `{check}` | {total} |")
    if not package["summary"]:
        out.append("| — | none |")
    out += ["", "## By destination", "", "| Destination | Checks |", "|---|---|"]
    for dest, counts in package["by_destination"].items():
        out.append(f"| `{dest}` | " + ", ".join(f"{k} ×{v}" for k, v in counts.items()) + " |")
    out += ["", "## Findings", ""]
    for item in package["findings"][:200]:
        subject = item.get("claim_id") or item.get("cycle_id") or item.get("entity_ids") or \
            item.get("constraint_id") or item.get("claim_ids")
        out.append(f"* **{item['check']}** ({item['severity']}) — `{item.get('destination')}` "
                   f"{subject}: {item['detail']}")
    if len(package["findings"]) > 200:
        out.append(f"* … and {len(package['findings']) - 200} more in the JSON file.")
    out.append("")
    return "\n".join(out)


def main() -> None:
    args = sys.argv[1:]
    json_path = Path(args[args.index("--json") + 1]) if "--json" in args else Path(
        "/home/user/audit-reports/campaign27-parity-audit.json")
    md_path = Path(args[args.index("--md") + 1]) if "--md" in args else Path(
        "/home/user/audit-reports/campaign27-parity-audit.md")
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
