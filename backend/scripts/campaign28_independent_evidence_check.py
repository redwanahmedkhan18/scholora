"""Campaign 28 (WT2) — an independent second reading of every open claim's source.

WT1 read each source with `app.services.monitor.fetch`, classified it with one set of rules, and produced
the inventory. This script deliberately shares **none** of that machinery: its own HTTP client
(`httpx`), its own robots gate (`urllib.robotparser`), its own HTML-to-text reduction (`html.parser`), and
its own rules. It then asks one question about each claim:

    does my reading agree with WT1's reading?

Agreement is not proof, and disagreement is not error - but a classifier that agrees with itself is not
evidence, and a disagreement is exactly where a reviewer should look first. Nothing here decides anything;
it writes `campaign28-independent-evidence-check.json` and a markdown table.

Usage:
  python scripts/campaign28_independent_evidence_check.py [--inventory PATH] [--out DIR] [--limit N]
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse
from urllib.robotparser import RobotFileParser

import httpx
from app.core.database import SessionLocal
from app.models.crm import DataVerification

INVENTORY = Path("/home/user/audit-reports/campaign28-review-inventory.json")
OUT_DIR = Path("/home/user/audit-reports")
UA = "ScholaraIndependentCheck/1.0 (+https://scholara.example.edu/bot)"
MAX_BYTES = 2 * 1024 * 1024
TIMEOUT = 20.0

#: Hosts that are never official sources, whatever a row says.
NON_OFFICIAL = ("example.com", "example.org", "example.net")

#: Word-boundary patterns, because "undergraduate" *contains* "graduate": a substring test classified
#: every undergraduate page as graduate and reported eight correct rows as mislabelled (Campaign 28,
#: WT2 - the second defect in this script, found by disbelieving its own output).
LEVEL_WORDS = {
    "undergraduate": re.compile(r"\b(undergraduate|undergrad|bachelor|first[- ]year|freshman)\b", re.I),
    "graduate": re.compile(r"\b(graduate|masters?|postgraduate|post-graduate)\b", re.I),
    "doctoral": re.compile(r"\b(doctoral|doctorate|ph\.?d)\b", re.I),
}


class _Text(HTMLParser):
    """Strip tags and collect the title and the first heading, which is how a page declares itself."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.chunks: List[str] = []
        self.title = ""
        self.headings: List[str] = []
        self._in: Optional[str] = None
        self._skip = 0

    def handle_starttag(self, tag: str, attrs) -> None:
        if tag in ("script", "style", "noscript"):
            self._skip += 1
        elif tag == "title":
            self._in = "title"
        elif tag in ("h1", "h2"):
            self._in = tag
            self.headings.append("")

    def handle_endtag(self, tag: str) -> None:
        if tag in ("script", "style", "noscript") and self._skip:
            self._skip -= 1
        elif tag in ("title", "h1", "h2"):
            self._in = None

    def handle_data(self, data: str) -> None:
        if self._skip:
            return
        self.chunks.append(data)
        if self._in == "title":
            self.title += data
        elif self._in in ("h1", "h2") and self.headings:
            self.headings[-1] += data

    @property
    def text(self) -> str:
        return " ".join(" ".join(self.chunks).split())


def robots_ok(url: str) -> bool:
    """Standard-library robots check, independent of the application's own gate.

    `RobotFileParser.read()` sets `disallow_all` whenever fetching robots.txt raises — including a 403,
    which is what a CDN returns to a plain urllib request. That made this script report "robots
    disallowed" for two sites whose robots.txt plainly allows the paths (SRH and Griffith), i.e. it
    refused evidence the site had published. RFC 9309 says a 4xx robots.txt means no restrictions, a
    5xx means treat the site as unavailable, so the file is fetched explicitly here and the two cases
    are told apart (Campaign 28, WT2 - a defect in this script, not in the application).
    """
    parsed = urlparse(url)
    robots_url = f"{parsed.scheme}://{parsed.netloc}/robots.txt"
    try:
        request = urllib.request.Request(robots_url, headers={"User-Agent": UA})
        with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
            body = response.read(512_000).decode("utf-8", errors="replace")
            code = response.status
    except urllib.error.HTTPError as exc:
        if 400 <= exc.code < 500 and exc.code != 429:
            return True
        return False
    except Exception:                                          # noqa: BLE001 - unreachable robots
        return True
    if code >= 500:
        return False
    parser = RobotFileParser()
    parser.parse(body.splitlines())
    try:
        return parser.can_fetch(UA, url)
    except Exception:                                          # noqa: BLE001
        return True


def fetch(url: str) -> Dict[str, Any]:
    """One polite GET. Returns the final URL, status, title, headings and text; never raises."""
    if not robots_ok(url):
        return {"url": url, "status": None, "robots": "DISALLOWED", "text": "", "title": "", "headings": []}
    try:
        with httpx.Client(follow_redirects=True, timeout=TIMEOUT, headers={"User-Agent": UA}) as client:
            response = client.get(url)
            raw = response.content[:MAX_BYTES]
        body = raw.decode(response.encoding or "utf-8", errors="replace")
        parser = _Text()
        try:
            parser.feed(body)
        except Exception:                                      # noqa: BLE001
            pass
        return {"url": url, "final_url": str(response.url), "status": response.status_code,
                "robots": "ALLOWED", "title": parser.title.strip()[:200],
                "headings": [h.strip()[:160] for h in parser.headings[:4] if h.strip()],
                "text": parser.text[:200_000]}
    except Exception as exc:                                   # noqa: BLE001
        return {"url": url, "status": None, "robots": "ALLOWED", "error": type(exc).__name__,
                "text": "", "title": "", "headings": []}


def host(url: str) -> str:
    try:
        return (urlparse(url).hostname or "").lower().removeprefix("www.")
    except Exception:                                          # noqa: BLE001
        return ""


def _level_in(text: str) -> Optional[str]:
    for level in ("undergraduate", "doctoral", "graduate"):
        if LEVEL_WORDS[level].search(text or ""):
            return level
    return None


def declared_level(title: str, headings: List[str]) -> Optional[str]:
    """The level the page states about itself: its own title first, then its first heading.

    Not "the first level word anywhere in the headline block": a navigation bar on an undergraduate
    page carries a "Graduate" link, and reading the whole block made seven correct rows look
    mislabelled. The title is what the page says it is; the h1 is the fallback when the title is
    generic ("Admissions"); everything else is noise for this question.
    """
    return _level_in(title) or _level_in(headings[0] if headings else "")


def contains_number(text: str, value: str) -> bool:
    if not value:
        return False
    return re.search(r"(?<![\d.])" + re.escape(value) + r"(?![\d])", text) is not None


APPLY_WORDS = re.compile(r"\b(apply|application|applying|entry requirement|admission requirement|"
                         r"deadline|how to apply|personal statement|transcript)\b", re.I)
EMPLOYER_WORDS = re.compile(r"\b(employer|recruit(?:ing|ment|er)?|hire|hiring|agent|partner with|"
                            r"talent|job|career fair|internship placement)\b", re.I)


def scope_signal(text: str) -> Dict[str, int]:
    """How much of a page is about applying, and how much about employing.

    A keyword classifier can only answer "does this page serve?". It cannot tell "graduate
    admissions" from "recruiting graduates", which is exactly the RMIT case - so the counts are
    reported as *signals for a human*, never as a verdict.
    """
    body = text or ""
    return {"apply": len(APPLY_WORDS.findall(body)), "employer": len(EMPLOYER_WORDS.findall(body))}


def classify(claim: DataVerification, page: Dict[str, Any], expected_level: Optional[str]) -> Tuple[str, str]:
    """This script's own verdict, written without consulting WT1's classifier."""
    url = claim.source_url or ""
    field = claim.field_name or ""
    if not url:
        return "NO_SOURCE", "the claim records no source URL"
    parsed_host = host(url)
    if any(parsed_host.endswith(bad) for bad in NON_OFFICIAL):
        return "NON_OFFICIAL_SOURCE", f"{parsed_host} is not an official publisher"
    if page.get("robots") == "DISALLOWED":
        return "ROBOTS_DISALLOWED", "robots.txt disallows this agent"
    status = page.get("status")
    if status is None:
        return "UNREACHABLE", page.get("error") or "no response"
    if status >= 400:
        return "HTTP_ERROR", f"HTTP {status}"
    text = page.get("text") or ""
    level = declared_level(page.get("title") or "", page.get("headings") or [])
    if field.startswith("admissions_page") and expected_level and level and level != expected_level:
        return "LEVEL_MISMATCH", f"the page declares '{level}', the claim is filed as '{expected_level}'"
    if field in ("ielts_overall", "toefl_ibt", "pte_academic", "tuition_annual"):
        return ("VALUE_PRESENT" if contains_number(text, str(claim.field_value or ""))
                else "VALUE_ABSENT", f"looked for {claim.field_value}")
    if field == "website":
        return ("SAME_HOST" if host(page.get("final_url") or url) == parsed_host
                else "MOVED", f"resolves to {host(page.get('final_url') or url)}")
    needle = str(claim.field_value or "").strip().lower()
    if needle and needle in text.lower():
        return "VALUE_PRESENT", "the recorded value appears in the page text"
    if field in ("admissions_page", "admissions_page_undergraduate", "admissions_page_graduate",
                 "admissions_page_doctoral"):
        # A page that never mentions applying is not an admissions route, however often its
        # navigation bar links "Admission". Measured cases: Cyberjaya's progress-report form and
        # Nagoya's doctoral-education-consortium research page (Campaign 28, WT2 finding E1).
        # An honorary-degree page or a plain degree catalogue is not a route a student applies through
        # (Campaign 29 finding: Nicosia's "Honorary PhDs" and "Bachelor/Master Degrees" pages).
        head = f"{page.get('title') or ''} {' '.join(page.get('headings') or [])}"
        if (re.search(r"\bhonorary\b|\b(bachelor|master)\s+degrees?\b", head, re.I)
                and not re.search(r"how to apply|apply now|application process", text, re.I)):
            return "NON_ROUTE_PAGE", "the page is an honorary-degree or degree-catalogue page, not an admissions route"
        if scope_signal(text)["apply"] == 0:
            return "NO_APPLY_VOCAB", "the page never mentions applying"
        return "PAGE_SERVES", f"page answers {status} and no contradicting statement was found"
    return "INCONCLUSIVE", "the value does not appear verbatim; a reviewer must read the page"


#: Which WT1 readings each independent verdict is compatible with.
COMPATIBLE = {
    "VALUE_PRESENT": {"SUPPORTED"},
    "PAGE_SERVES": {"SUPPORTED", "SUPPORTED_VIA_REDIRECT"},
    "NO_APPLY_VOCAB": {"NOT_AN_ADMISSIONS_ROUTE", "REQUIRES_HUMAN", "NOT_CONFIRMED"},
    "NON_ROUTE_PAGE": {"NOT_AN_ADMISSIONS_ROUTE", "REQUIRES_HUMAN"},
    "SAME_HOST": {"SUPPORTED", "SUPPORTED_VIA_REDIRECT"},
    "MOVED": {"SUPPORTED_VIA_REDIRECT", "WRONG_DOMAIN"},
    "VALUE_ABSENT": {"NUMBER_NOT_FOUND", "REQUIRES_HUMAN"},
    "LEVEL_MISMATCH": {"REQUIRES_HUMAN", "SUPPORTED", "SUPPORTED_VIA_REDIRECT"},
    "INCONCLUSIVE": {"SUPPORTED", "REQUIRES_HUMAN", "NOT_CONFIRMED"},
    "NON_OFFICIAL_SOURCE": {"BLOCKED", "REQUIRES_HUMAN"},
    "HTTP_ERROR": {"NOT_CONFIRMED", "BLOCKED", "REQUIRES_HUMAN"},
    "UNREACHABLE": {"NOT_CONFIRMED", "BLOCKED", "REQUIRES_HUMAN"},
    "ROBOTS_DISALLOWED": {"BLOCKED", "NOT_CONFIRMED"},
    "NO_SOURCE": {"BLOCKED", "REQUIRES_HUMAN", "NOT_CONFIRMED"},
}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--inventory", default=str(INVENTORY))
    parser.add_argument("--out", default=str(OUT_DIR))
    parser.add_argument("--limit", type=int, default=0)
    args = parser.parse_args()
    inventory = json.loads(Path(args.inventory).read_text())
    rows: List[Dict[str, Any]] = inventory["claims"]
    if args.limit:
        rows = rows[:args.limit]

    db = SessionLocal()
    results: List[Dict[str, Any]] = []
    disagreements = 0
    try:
        for index, row in enumerate(rows, 1):
            claim = db.get(DataVerification, row["claim_id"])
            if claim is None:
                continue
            page = fetch(claim.source_url or "")
            verdict, why = classify(claim, page, row.get("level"))
            signals = scope_signal(page.get("text") or "")
            compatible = verdict in COMPATIBLE.get(verdict, set()) or \
                row["reading"] in COMPATIBLE.get(verdict, set())
            if not compatible:
                disagreements += 1
            results.append({
                "claim_id": row["claim_id"],
                "institution": row["institution"]["name"],
                "destination": row["destination"],
                "field": row["field"],
                "level": row.get("level"),
                "source_url": claim.source_url,
                "wt1_reading": row["reading"],
                "independent_reading": verdict,
                "independent_reason": why,
                "agrees": compatible,
                "status": page.get("status"),
                "final_host": host(page.get("final_url") or claim.source_url or ""),
                "title": (page.get("title") or "")[:120],
                "apply_words": signals["apply"],
                "employer_words": signals["employer"],
                # Reported, not decided: a page about employing graduates looks like a graduate page to
                # every keyword rule, and the only reliable reading of it is a person's.
                "scope_suspect": signals["employer"] > max(6, signals["apply"]),
            })
            print(f"[{index:>2}/{len(rows)}] {row['claim_id']:>3} {verdict:<20} "
                  f"{'ok ' if compatible else 'DIFF'} {row['institution']['name'][:28]}")
    finally:
        db.close()

    payload = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "claims_checked": len(results),
        "disagreements": disagreements,
        "results": results,
    }
    out = Path(args.out)
    (out / "campaign28-independent-evidence-check.json").write_text(json.dumps(payload, indent=1))

    lines = [
        "# Campaign 28 — independent second reading of the open claims", "",
        f"*Generated {payload['generated_at']}; {len(results)} claims re-read with an independent HTTP "
        f"client, parser and rule set. {disagreements} disagree with Campaign 28 WT1.*", "",
        "Agreement between two classifiers written by the same campaign is weak evidence; a "
        "**disagreement** is where a reviewer should look first. Both columns are readings, not "
        "decisions, and neither approves anything.", "",
        "| Claim | Institution | Field | Level | WT1 reading | Independent reading | Agrees |",
        "|---|---|---|---|---|---|---|",
    ]
    order = sorted(results, key=lambda r: (r["agrees"], r["claim_id"]))
    for r in order:
        lines.append(f"| {r['claim_id']} | {r['institution'][:34]} | `{r['field']}` | "
                     f"{r['level'] or '—'} | `{r['wt1_reading']}` | `{r['independent_reading']}` | "
                     f"{'yes' if r['agrees'] else '**NO**'} |")
    suspects = [r for r in results if r.get("scope_suspect")]
    lines += ["## Pages whose vocabulary is about employing graduates, not admitting them", "",
              "A keyword rule cannot separate the two; these counts are why the RMIT row is recommended "
              "for withdrawal rather than approval, and nothing here decides it.", "",
              "| Claim | Institution | apply-terms | employer-terms |", "|---|---|---|---|"]
    for r in sorted(suspects, key=lambda r: -(r["employer_words"])):
        lines.append(f"| {r['claim_id']} | {r['institution'][:34]} | {r['apply_words']} | "
                     f"{r['employer_words']} |")
    lines.append("")
    diffs = [r for r in results if not r["agrees"]]
    lines += ["", "## Disagreements, and what each one means", ""]
    if not diffs:
        lines += ["None: every independent reading falls inside the set that WT1's reading implies.", ""]
    for r in diffs:
        lines += [f"* **{r['claim_id']} {r['institution']} — `{r['field']}`**: WT1 `{r['wt1_reading']}` "
                  f"vs independent `{r['independent_reading']}` ({r['independent_reason']}). "
                  f"Source: {r['source_url']}", ""]
    (out / "campaign28-independent-evidence-check.md").write_text("\n".join(lines) + "\n")
    print(f"\n{len(results)} claims checked, {disagreements} disagreement(s)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
