"""Campaign 25 — independent evidence audit of every queued field claim.

What this does *not* do: approve anything. It reads each claim's own original source, decides what
that source actually supports, and writes a review package a human DATA_MANAGER can act on. The
audit classifications (SUPPORTED_BY_OFFICIAL_SOURCE, PARTIALLY_SUPPORTED, UNSUPPORTED, …) are this
campaign's reading of the evidence; they are not Scholara's verification statuses and no row is
written back to the database.

Rules it follows, because they are the point of the exercise:

* the source is the one the claim recorded - never a search snippet, a directory or another
  institution's site;
* an inaccessible source is reported as unavailable, and no substitute is offered as if it were the
  original;
* robots.txt is consulted before every fetch;
* a claim is only SUPPORTED when the page states the *exact* thing claimed, not something adjacent.

Usage:
  DATABASE_URL=... ENVIRONMENT=development python scripts/campaign25_claim_audit.py [--json PATH]
        [--packages DIR]
"""
from __future__ import annotations

import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.core.database import SessionLocal  # noqa: E402
from app.models.crm import DataVerification  # noqa: E402
from app.models.education import Country, University  # noqa: E402
from app.services import bangladesh, cycles, monitor  # noqa: E402
from sqlalchemy import select  # noqa: E402

SUPPORTED = "SUPPORTED_BY_OFFICIAL_SOURCE"
PARTIAL = "PARTIALLY_SUPPORTED"
UNSUPPORTED = "UNSUPPORTED"
CONFLICTING = "CONFLICTING_EVIDENCE"
UNAVAILABLE = "SOURCE_UNAVAILABLE"
STALE = "STALE_OR_HISTORICAL"
CLARIFY = "REQUIRES_HUMAN_CLARIFICATION"
RETIRED_OBSERVATION = "RETIRED_OBSERVATION_NOT_A_CLAIM"
SUPERSEDED_DOMAIN = "DOMAIN_SUPERSEDED_REQUIRES_IDENTITY_DECISION"

LEVEL_WORDS = {
    "undergraduate": re.compile(r"undergraduate|bachelor|first degree", re.I),
    "graduate": re.compile(r"postgraduate|graduate|master|doctoral|phd", re.I),
}

ADMISSION_WORDS = re.compile(
    r"admission|apply|application|entry requirement|how to apply|apply now", re.I)

BANGLADESH_WORDS = re.compile(r"bangladesh|hsc|higher secondary|ssc", re.I)


def _host(url: str) -> str:
    return (urlparse(url).hostname or "").lower().replace("www.", "")


def _same_site(url: str, expected: str) -> bool:
    host = _host(url)
    return host == expected or host.endswith("." + expected)


def _flat(value: str) -> str:
    return " ".join((value or "").lower().split())


def _excerpt(text: str, match: re.Match[str], width: int = 180) -> str:
    return " ".join(text[max(0, match.start() - width):match.end() + width].split())


def _fetch(url: str) -> dict:
    """Fetch a claim's own source, refusing where robots.txt disallows it."""
    allowed = monitor.robots_allowed(url)
    if not allowed:
        raise PermissionError("robots.txt disallows automated retrieval for this path")
    return monitor.fetch(url)


_REDIRECT_CACHE: dict[str, str | None] = {}


def _recorded_domain_lands_on(uni: University, host: str) -> bool:
    """Whether the institution's *recorded* domain now redirects to ``host``.

    That is what distinguishes "the catalogue points at the wrong site" from "the institution moved":
    a redirect from the old domain to the new one is evidence of a rename, and the identity decision
    belongs to a reviewer rather than to this audit.
    """
    recorded = uni.website or uni.source_url
    if not recorded:
        return False
    key = recorded
    if key not in _REDIRECT_CACHE:
        try:
            if not monitor.robots_allowed(recorded):
                _REDIRECT_CACHE[key] = None
            else:
                _REDIRECT_CACHE[key] = _host(monitor.fetch(recorded)["final_url"])
        except Exception:                                  # noqa: BLE001
            _REDIRECT_CACHE[key] = None
    return _REDIRECT_CACHE[key] == host


def _classify(claim, page: dict | None, expected_host: str, uni: University,
              error: str | None) -> tuple[str, str, str]:
    """(classification, evidence excerpt, reasoning) for one claim."""
    if page is None:
        return UNAVAILABLE, "", f"the source could not be read: {error}"

    final = page["final_url"]
    status = page["status"]
    if status >= 400:
        kind = "bot protection" if status == 403 else "an HTTP error"
        return UNAVAILABLE, "", f"the source answered HTTP {status} ({kind})"

    if not _same_site(final, expected_host):
        # A recorded domain that now redirects to the institution's *current* domain is a rename, not
        # a bad source. It is still a human decision: whether the catalogue row is the campus or the
        # group that now owns the domain cannot be settled by reading a redirect.
        if _host(claim.source_url) == expected_host or _recorded_domain_lands_on(uni, _host(final)):
            return SUPERSEDED_DOMAIN, "", (
                f"the recorded domain ({expected_host}) now redirects to {_host(final)}; the source "
                f"is still the institution's, but the catalogue's identity and domain need a "
                f"decision (the new site may describe a group rather than this campus)")
        return CLARIFY, "", (
            f"the source resolves to a different host ({_host(final)}), which is not the "
            f"institution's own domain ({expected_host})")

    headline, body = cycles.html_bands(page["text"])
    text = f"{headline} {body}"
    field = (claim.field_name or "").lower()
    value = (claim.field_value or "").strip()

    if field == "website":
        if _host(value) != _host(final):
            return UNSUPPORTED, "", f"the recorded domain ({_host(value)}) is not the served domain ({_host(final)})"
        if not re.search(rf"\b{re.escape(_flat(uni.name).split()[0])}\b", _flat(text)):
            return PARTIAL, "", "the page does not print the institution's name"
        return SUPPORTED, " ".join(text[:200].split()), (
            "the recorded address is the institution's own site; the page identifies the institution")

    if field == "official_name":
        if _flat(uni.name) in _flat(text):
            return SUPPORTED, _excerpt_text(text, _flat(uni.name)), \
                "the page states the official name verbatim"
        return UNSUPPORTED, "", "the page does not state this name"

    if field in ("admissions_page", "admissions_page_undergraduate", "admissions_page_graduate"):
        path = urlparse(final).path or "/"
        if path.rstrip("/") in ("", "/en"):
            return UNSUPPORTED, "", "the address is a site root, not an admissions page"
        if not ADMISSION_WORDS.search(text):
            return UNSUPPORTED, "", "the page carries no admissions wording"
        level = field.rsplit("_", 1)[-1] if field != "admissions_page" else None
        if level in LEVEL_WORDS:
            if not LEVEL_WORDS[level].search(f"{path} {headline}"):
                return PARTIAL, _first_admission_line(text), (
                    f"the page is an admissions page but nothing on it or in its address marks it "
                    f"as {level}-specific")
            return SUPPORTED, _first_admission_line(text), \
                f"an official {level} admissions page for this institution"
        return SUPPORTED, _first_admission_line(text), "an official admissions page on the institution's own site"

    if field == bangladesh.FIELD:
        if not ADMISSION_WORDS.search(text):
            return UNSUPPORTED, "", "the page carries no admissions wording"
        if BANGLADESH_WORDS.search(text):
            return CLARIFY, _first_bangladesh_line(text), (
                "the page mentions Bangladesh/HSC, so the absence the claim asserts is no longer "
                "the whole story: a reviewer must decide what it says")
        return PARTIAL, _first_admission_line(text), (
            "the page confirms international admissions are open and says nothing about Bangladesh - "
            "which is what the claim asserts, but the claim is an *absence*, not a fact about "
            "Bangladeshi qualifications")

    if field == "established_year":
        year = re.sub(r"\D", "", str(value))
        if not year:
            return UNSUPPORTED, "", "the recorded value is not a year"
        if re.search(rf"\b{year}\b", text):
            match = re.search(rf"\b{year}\b", text)
            return SUPPORTED, _excerpt(text, match), \
                f"the page states {year}"
        return UNSUPPORTED, "", f"the page does not state {year}"

    if field == "city":
        # The city has to appear where the institution gives its own location, not merely anywhere
        # on the page: a campus named after a city would otherwise "prove" the wrong thing.
        locality = re.search(
            rf"(?i)\b{re.escape(value)}\b[\s,]*(?:[A-Z]{{1,2}}\d[\w\s]*?(?:,\s*)?)?"
            rf"(?:[A-Z][a-z]+)?", text)
        address = re.search(rf"(?i)\b{re.escape(value)}\b\s*,", text)
        if address:
            return SUPPORTED, _excerpt(text, address), (
                f"the page gives {value!r} as the institution's own locality")
        if locality:
            return PARTIAL, _excerpt(text, locality), (
                f"{value!r} appears on the page but not as part of a stated address")
        return UNSUPPORTED, "", f"the page does not state {value!r}"

    if field == "ielts_overall":
        if _host(claim.source_url) != expected_host:
            return CLARIFY, "", (
                "recorded from a third-party aggregator, not the institution's own site: it cannot "
                "support a verified claim whatever its value")
        score = str(value).strip()
        match = re.search(rf"IELTS[^.]{{0,120}}?{re.escape(score)}", text, re.I)
        if match:
            return SUPPORTED, _excerpt(text, match), (
                f"the institution's own page states an IELTS minimum of {score}")
        return PARTIAL, _first_admission_line(text), (
            f"the page is an official admissions page but the value {score} was not found next to "
            f"'IELTS'")

    if field == "institution_type":
        word = str(value).strip().lower()
        if re.search(rf"\b{re.escape(word)}\b", text, re.I):
            match = re.search(rf"\b{re.escape(word)}\b", text, re.I)
            return SUPPORTED, _excerpt(text, match), (
                f"the page describes the institution as {value!r}; whether the stored column agrees "
                f"is a separate data question")
        return UNSUPPORTED, "", f"the page does not describe the institution as {value!r}"

    return CLARIFY, "", "this claim type has no automated check; read it by hand"


def _excerpt_text(text: str, needle: str, width: int = 160) -> str:
    index = _flat(text).find(needle)
    if index < 0:
        return ""
    flat = _flat(text)
    return " ".join(flat[max(0, index - width):index + len(needle) + width].split())


def _first_admission_line(text: str) -> str:
    for sentence in re.split(r"(?<=[.!?])\s+", text):
        if ADMISSION_WORDS.search(sentence) and 20 <= len(sentence) <= 400:
            return " ".join(sentence.split())
    match = ADMISSION_WORDS.search(text)
    return _excerpt(text, match) if match else ""


def _first_bangladesh_line(text: str) -> str:
    match = BANGLADESH_WORDS.search(text)
    return _excerpt(text, match) if match else ""


def audit(db) -> list[dict]:
    claims = list(db.scalars(
        select(DataVerification)
        .where(DataVerification.verified_by.is_(None), DataVerification.source_url.is_not(None))
        .order_by(DataVerification.entity_id, DataVerification.field_name)))
    results = []
    for claim in claims:
        uni = db.get(University, claim.entity_id)
        if uni is None:
            continue
        country = db.get(Country, uni.country_id)
        region = db.get(Country, uni.region_id) if uni.region_id else None
        expected_host = _host(uni.website or uni.source_url or claim.source_url)
        record = {
            "claim_id": claim.id, "institution_id": uni.id, "institution": uni.name,
            "institution_slug": uni.slug, "destination": country.name if country else None,
            "region": region.name if region else None, "field": claim.field_name,
            "recorded_value": claim.field_value, "source_url": claim.source_url,
            "source_type": claim.source_type,
            "retrieved_at": claim.retrieved_at.isoformat() if claim.retrieved_at else None,
            "status": claim.status, "audited_at": datetime.now(timezone.utc).isoformat(),
        }
        if (claim.status or "").upper() == "RETIRED":
            # Not evidence: the row records an absence a research batch observed. It is listed so the
            # inventory is complete, but there is nothing for a reviewer to approve.
            record.update({
                "classification": RETIRED_OBSERVATION, "evidence_excerpt": "",
                "reason": ("retired: records an observed absence rather than a claim about the "
                           "institution; kept for the audit trail, excluded from the register"),
                "http_status": None, "final_url": None, "page_title": None, "accessible": False})
            results.append(record)
            print(f"{claim.id:>4} {uni.name[:28]:<28} {claim.field_name[:30]:<30} {RETIRED_OBSERVATION}")
            continue
        page, error = None, None
        try:
            page = _fetch(claim.source_url)
        except Exception as exc:                        # noqa: BLE001 - a source problem is a finding
            error = f"{type(exc).__name__}: {exc}"
        classification, excerpt, reason = _classify(claim, page, expected_host, uni, error)
        record.update({
            "classification": classification, "evidence_excerpt": excerpt, "reason": reason,
            "http_status": page["status"] if page else None,
            "final_url": page["final_url"] if page else None,
            "page_title": (cycles.html_bands(page["text"])[0][:160] if page else None),
            "accessible": page is not None and page["status"] < 400,
        })
        results.append(record)
        print(f"{claim.id:>4} {uni.name[:28]:<28} {claim.field_name[:30]:<30} {classification}")
    return results


def markdown_packages(results: list[dict]) -> dict[str, str]:
    """One review package per institution, grouped by field."""
    by_institution: dict[str, list[dict]] = {}
    for row in results:
        by_institution.setdefault(row["institution"], []).append(row)

    packages: dict[str, str] = {}
    for institution, rows in sorted(by_institution.items()):
        first = rows[0]
        lines = [
            f"# Evidence package — {institution}",
            "",
            f"* Institution record: #{first['institution_id']} (`{first['institution_slug']}`)",
            f"* Destination: {first['destination']}"
            + (f" / region: {first['region']}" if first.get("region") else ""),
            f"* Claims in this package: {len(rows)}",
            f"* Audit date: {first['audited_at'][:10]}",
            "",
            "> This package is prepared for a human DATA_MANAGER. Nothing here is an approval: every",
            "> claim remains `NEEDS_REVIEW` until a named reviewer records a decision through",
            "> `POST /api/v1/admin/verification/{id}/resolve`.",
            "",
            "## Claim-by-claim",
            "",
        ]
        for row in rows:
            lines += [
                f"### Claim {row['claim_id']} — `{row['field']}`",
                "",
                f"* **Recorded value:** `{row['recorded_value']}`",
                f"* **Source:** {row['source_url']}",
                f"* **Source type:** `{row['source_type']}`",
                f"* **Retrieved:** {row['retrieved_at']}",
                f"* **Recorded status:** `{row['status']}`",
                f"* **Source reachable:** {'yes' if row['accessible'] else 'no'}"
                + (f" (HTTP {row['http_status']})" if row['http_status'] else ""),
                f"* **Final URL:** {row['final_url'] or '—'}",
                f"* **Audit classification:** `{row['classification']}`",
                f"* **Audit reading:** {row['reason']}",
            ]
            if row["evidence_excerpt"]:
                lines += ["", f"> {row['evidence_excerpt'][:600]}"]
            lines += [
                "",
                f"* **Recommended decision:** {_recommend(row)}",
                f"* **Reviewer action:** `POST /api/v1/admin/verification/{row['claim_id']}/resolve` "
                f'with `{{"status": "<VERIFIED|NEEDS_REVIEW|OUTDATED|CONFLICTING>", "note": "…"}}`',
                "",
            ]
        lines += [
            "## What a decision does to the institution",
            "",
            "The institution's trust state is *derived* from its whole register: it becomes usable",
            "only when every current field row is `VERIFIED` and each verified value still matches",
            "the stored column. Rejecting one field withholds the institution - which is the",
            "intended fail-closed behaviour, not a bug in this package.",
            "",
        ]
        packages[institution] = "\n".join(lines)
    return packages


def _recommend(row: dict) -> str:
    if row["classification"] == SUPPORTED:
        return "**VERIFIED** if the reviewer confirms the quoted passage supports the recorded value."
    if row["classification"] == SUPERSEDED_DOMAIN:
        return ("**No approval yet.** Update the catalogue's identity and domain first (a "
                "`CatalogueChange`, decided by a reviewer), then re-audit; approving the page "
                "against a record that still points at the old domain would certify the wrong identity.")
    if row["classification"] == PARTIAL:
        return ("**NEEDS_REVIEW with a note** unless the reviewer reads the page and finds the "
                "recorded value stated exactly; the audit could only confirm part of it.")
    if row["classification"] in (UNSUPPORTED, CONFLICTING):
        return "**NEEDS_REVIEW (reject) with a note** — the source does not support this value."
    if row["classification"] == UNAVAILABLE:
        return ("**Leave pending.** The source cannot be read from this environment; a reviewer "
                "must open it in a browser before deciding.")
    if row["classification"] == RETIRED_OBSERVATION:
        return ("**No decision needed.** The row is retired: an absence is reported by the "
                "eligibility service as *not verified*, which is the honest default.")
    if row["classification"] == STALE:
        return "**OUTDATED** — the evidence describes a superseded state."
    return "**Reviewer judgement required** — the audit cannot settle this claim."


def main() -> None:
    db = SessionLocal()
    try:
        results = audit(db)
    finally:
        db.close()

    out = Path("/tmp/c25_claim_audit.json")
    if "--json" in sys.argv:
        out = Path(sys.argv[sys.argv.index("--json") + 1])
    out.write_text(json.dumps(results, indent=2), encoding="utf-8")
    print(f"\n{len(results)} claims audited → {out}")

    if "--packages" in sys.argv:
        directory = Path(sys.argv[sys.argv.index("--packages") + 1])
        directory.mkdir(parents=True, exist_ok=True)
        for institution, text in markdown_packages(results).items():
            slug = re.sub(r"[^a-z0-9]+", "-", institution.lower()).strip("-")
            (directory / f"{slug}.md").write_text(text + "\n", encoding="utf-8")
        print(f"packages written to {directory}")

    counts: dict[str, int] = {}
    for row in results:
        counts[row["classification"]] = counts.get(row["classification"], 0) + 1
    print("classifications:", json.dumps(counts, indent=2))


if __name__ == "__main__":
    main()
