"""Campaign 27 — independent re-read of every queued admissions claim, and the reviewer's package.

The research batch (`campaign27_global_research.py`) decided what to queue. This file re-opens those
pages with a *different* method - it does not import the research module, it does not reuse its
classification, and it asks a narrower question per field:

* is the page still there, on the institution's own domain, and does its own title/first heading state
  the level this claim files it under?
* does it discuss applying at all?

Anything it cannot confirm is reported as such, per claim. Nothing is approved, nothing is written to
the database. The output is (a) a machine-readable check and (b) one markdown package per institution
that a human DATA_MANAGER can read and decide from - the same shape Campaign 26 used for Glasgow.

Usage:
  DATABASE_URL=... ENVIRONMENT=development python scripts/campaign27_independent_evidence_check.py
        [--json PATH] [--packages DIR]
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
from app.services import monitor  # noqa: E402

ADMISSIONS_FIELDS = ("admissions_page", "admissions_page_undergraduate",
                     "admissions_page_graduate", "admissions_page_doctoral")
LEVEL_WORDS = {
    "admissions_page": None,
    "admissions_page_undergraduate": re.compile(r"\bundergraduate\b|\bbachelor", re.I),
    "admissions_page_graduate": re.compile(r"(?<!under)\bgraduate\b|\bpostgraduate\b|\bmaster", re.I),
    "admissions_page_doctoral": re.compile(r"\bphds?\b|\bdoctorate\b|\bdoctoral\b", re.I),
}
APPLY = re.compile(r"admission|apply|application|entry requirement|how to apply", re.I)
TITLE = re.compile(r"<title[^>]*>(.*?)</title>", re.I | re.S)
H1 = re.compile(r"<h1[^>]*>(.*?)</h1>", re.I | re.S)
TAG = re.compile(r"<[^>]+>")


def _host(url: str) -> str:
    return (urlparse(url or "").hostname or "").lower().replace("www.", "")


def _flat(text: str) -> str:
    return " ".join((text or "").replace("\xa0", " ").split())


def _plain(html: str) -> str:
    return _flat(TAG.sub(" ", html or ""))


def check_claim(claim: DataVerification, uni: University) -> Dict[str, Any]:
    field = (claim.field_name or "").strip()
    url = (claim.source_url or claim.field_value or "").strip()
    out: Dict[str, Any] = {"claim_id": int(claim.id), "field": field, "url": url,
                           "stored_status": claim.status, "verdict": None, "reason": "",
                           "checked_at": datetime.now(timezone.utc).isoformat()}
    if not url:
        out.update(verdict="NO_SOURCE_RECORDED", reason="the claim holds no page to read")
        return out
    if not monitor.robots_allowed(url):
        out.update(verdict="ROBOTS_DISALLOWED", reason="robots.txt disallows retrieval")
        return out
    try:
        page = monitor.fetch(url, attempts=1)
    except Exception as exc:                                    # noqa: BLE001
        out.update(verdict="UNREACHABLE", reason=f"{type(exc).__name__}: {exc}"[:160])
        return out
    status = page.get("status") or 0
    final_url = page.get("final_url") or url
    out["http_status"] = status
    out["final_url"] = final_url
    if int(status) >= 400:
        out.update(verdict="UNAVAILABLE", reason=f"HTTP {status}")
        return out
    own = _host(uni.website) or _host(uni.source_url)
    if own and not (_host(final_url) == own or _host(final_url).endswith("." + own)):
        out.update(verdict="OFF_DOMAIN", reason=f"redirected to {_host(final_url)}, not {own}")
        return out
    html = page.get("text") or ""
    body = _plain(html)
    headline = " ".join(_flat(TAG.sub(" ", m.group(1))) for pattern in (TITLE, H1)
                        for m in [pattern.search(html)] if m)
    pattern = LEVEL_WORDS.get(field)
    out["headline"] = headline[:200]
    if pattern is not None and not pattern.search(headline):
        out.update(verdict="LEVEL_NOT_DECLARED",
                   reason=f"the page's own heading does not state the level ({headline[:80]!r})")
        return out
    match = APPLY.search(body)
    if not match:
        out.update(verdict="NOT_AN_ADMISSIONS_PAGE", reason="the page does not discuss applying")
        return out
    out["excerpt"] = body[max(0, match.start() - 120):match.end() + 160]
    out["verdict"] = "SUPPORTED_BY_OFFICIAL_SOURCE"
    out["reason"] = ("the institution's own page states this level and discusses applying"
                     if pattern is not None else "the institution's own page discusses applying")
    return out


def run(db) -> Dict[str, Any]:
    universities = {u.id: u for u in db.query(University).all()}
    countries = {c.id: c for c in db.query(Country).all()}
    claims = (db.query(DataVerification)
              .filter(DataVerification.entity_type == "university",
                      DataVerification.field_name.in_(ADMISSIONS_FIELDS),
                      DataVerification.status == "NEEDS_REVIEW")
              .order_by(DataVerification.entity_id.asc(), DataVerification.id.asc()).all())
    results: List[Dict[str, Any]] = []
    for claim in claims:
        uni = universities.get(claim.entity_id)
        if uni is None:
            continue
        country = countries.get(uni.country_id)
        result = check_claim(claim, uni)
        result["destination"] = country.iso2 if country else "?"
        result["institution"] = {"name": uni.name, "slug": uni.slug}
        results.append(result)
    counts: Dict[str, int] = {}
    for row in results:
        counts[row["verdict"]] = counts.get(row["verdict"], 0) + 1
    return {"generated_at": datetime.now(timezone.utc).isoformat(),
            "checked": len(results), "verdicts": counts, "results": results}


def package_markdown(institution: str, rows: List[Dict[str, Any]]) -> str:
    out = [f"# Campaign 27 review package — {institution}", "",
           "> Nothing in this package is an approval. Each row is a page waiting for a decision by a",
           "> named human `DATA_MANAGER` holding an enrolled second factor. The independent check below",
           "> was made with a different method from the research batch that queued the claim.", ""]
    for row in rows:
        out += [f"### Claim {row['claim_id']} — `{row['field']}`", "",
                f"* **Source:** {row['url']}",
                f"* **Stored status:** `{row['stored_status']}`",
                f"* **Independent verdict:** `{row['verdict']}` — {row['reason']}",
                f"* **HTTP:** {row.get('http_status')} — final URL {row.get('final_url')}"]
        if row.get("headline"):
            out.append(f"* **Page's own heading:** {row['headline']}")
        if row.get("excerpt"):
            out += ["", f"  > {row['excerpt'][:500]}"]
        out += ["", f"* **Reviewer action:** `POST /api/v1/admin/verification/{row['claim_id']}/resolve` "
                    "with `{\"status\": \"VERIFIED\", \"note\": \"…\"}` if the page is what it claims to "
                    "be, or a non-verified status with a note if it is not.", ""]
    return "\n".join(out)


def main() -> None:
    args = sys.argv[1:]
    json_path = Path(args[args.index("--json") + 1]) if "--json" in args else Path(
        "/home/user/audit-reports/campaign27-evidence-check.json")
    packages = Path(args[args.index("--packages") + 1]) if "--packages" in args else Path(
        "/home/user/audit-reports/campaign27-evidence-packages")
    db = SessionLocal()
    try:
        package = run(db)
    finally:
        db.close()
    json_path.parent.mkdir(parents=True, exist_ok=True)
    json_path.write_text(json.dumps(package, indent=2, ensure_ascii=False))
    packages.mkdir(parents=True, exist_ok=True)
    by_institution: Dict[str, List[Dict[str, Any]]] = {}
    for row in package["results"]:
        by_institution.setdefault(row["institution"]["name"], []).append(row)
    for name, rows in by_institution.items():
        slug = rows[0]["institution"]["slug"] or "institution"
        (packages / f"{slug}.md").write_text(package_markdown(name, rows))
    print(f"checked {package['checked']} claims: {package['verdicts']}")
    print(f"wrote {json_path}")
    print(f"wrote {len(by_institution)} package(s) under {packages}")


if __name__ == "__main__":
    main()
