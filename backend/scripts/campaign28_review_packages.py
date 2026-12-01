"""Campaign 28 — one decision package per institution, built from the review inventory.

Each package is written for the person who will actually decide: what is claimed, what the page says
now, why the proposed classification is the proposed one, what could go wrong, and the exact call. The
proposal is this campaign's reading of the evidence - it is **not** an approval, and every package says
so in its first paragraph.

The curated disagreements (the two US level cases and the Australian recruitment page) carry an explicit
rationale, because those are the ones where an automated reading and a careful reading part company.

Usage:
  python scripts/campaign28_review_packages.py [--inventory PATH] [--out DIR]
"""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

INVENTORY = Path("/home/user/audit-reports/campaign28-review-inventory.json")
OUT_DIR = Path("/home/user/audit-reports/campaign28-nonjapan-review-packages")

#: The curated readings live in one module so the packages, the queue and the conflict register
#: cannot disagree about the same claim (Campaign 28, WT2 finding W1).
from campaign28_curated import CURATED  # noqa: E402


def _package_markdown(institution: Dict[str, Any], rows: List[Dict[str, Any]]) -> str:
    name = institution["institution"]["name"]
    out = [f"# Campaign 28 review package — {name}", "",
           "> **Nothing in this package is an approval.** Each claim below is `NEEDS_REVIEW` (or "
           "`CONFLICTING`/`OUTDATED`) until a named human `DATA_MANAGER` - holding an enrolled second "
           "factor and a password that is not one of the published demonstration passwords - records a "
           "decision through the review API. The proposals are this campaign's reading of the page.",
           "",
           f"* Institution record: #{institution['institution']['id']} "
           f"(`{institution['institution']['slug']}`)",
           f"* Destination: `{institution['destination']}`",
           f"* Recorded website: {institution['institution']['website'] or '(none)'}",
           f"* Register-derived state: `{institution['derived_state']}`"
           + (f" ({institution['reason']})" if institution.get("reason") else ""),
           f"* Claims pending at this institution: {institution['pending_claims']}",
           f"* Generated: {datetime.now(timezone.utc).isoformat()}", ""]
    for row in rows:
        curated = CURATED.get(row["claim_id"], {})
        out += [f"## Claim {row['claim_id']} — `{row['field']}`"
                + (f" (level: {row['level']})" if row.get("level") else ""), "",
                f"* **Recorded value:** `{row['value']}`",
                f"* **Source:** {row['source_url'] or '(none recorded)'}",
                f"* **Source type:** `{row['source_type']}`",
                f"* **Retrieved:** {row['retrieved_at']}"]
        if row.get("live"):
            out.append(f"* **Live now:** HTTP {row['live'].get('status')} — "
                       f"{row['live'].get('title') or '(no title)'}")
        out.append(f"* **Stored status:** `{row['status']}`")
        if row.get("passage"):
            out += ["", f"  > {row['passage'][:520]}"]
        out += ["", f"* **Automated reading:** `{row['reading']}`"
                    + (f" — {row['reason']}" if row.get("reason") else ""),
                f"* **Proposed decision:** {curated.get('proposal') or row['recommendation']}"]
        if curated.get("rationale"):
            out.append(f"* **Why:** {curated['rationale']}")
        if row.get("scope_note"):
            out.append(f"* **Scope:** {row['scope_note']}")
        if curated.get("ambiguity"):
            out.append(f"* **What remains ambiguous:** {curated['ambiguity']}")
        if curated.get("risk"):
            out.append(f"* **If this is wrong:** {curated['risk']}")
        proposal = (curated.get("proposal") or row["recommendation"]).upper()
        if "WITHDRAW" in proposal:
            action = ("`POST /api/v1/admin/verification/" + str(row["claim_id"]) +
                      "/withdraw` with `{\"reason\": \"...\"}`")
        else:
            action = ("`POST /api/v1/admin/verification/" + str(row["claim_id"]) +
                      "/resolve` with `{\"status\": \"VERIFIED\", \"note\": \"...\"}`")
        out += ["", f"* **Action:** {action}", ""]
    out += ["## After the decisions", "",
            "Nothing has to be run: the institution's state is re-derived from the register when it is "
            "next read. `scripts/campaign27_coverage_matrix.py` will then count only what a reviewer "
            "actually decided.", ""]
    return "\n".join(out)


def main() -> None:
    args = sys.argv[1:]
    inventory = Path(args[args.index("--inventory") + 1]) if "--inventory" in args else INVENTORY
    out_dir = Path(args[args.index("--out") + 1]) if "--out" in args else OUT_DIR
    package = json.loads(inventory.read_text())
    institutions = {inst["institution"]["id"]: inst for inst in package["institutions"]}
    by_institution: Dict[int, List[Dict[str, Any]]] = {}
    for row in package["claims"]:
        if row["destination"] == "JP" or row["entity_type"] != "university":
            continue
        by_institution.setdefault(row["entity_id"], []).append(row)
    out_dir.mkdir(parents=True, exist_ok=True)
    for entity_id, rows in sorted(by_institution.items()):
        inst = institutions.get(entity_id)
        if inst is None:
            continue
        path = out_dir / f"{inst['institution']['slug']}.md"
        path.write_text(_package_markdown(inst, sorted(rows, key=lambda r: r["claim_id"])))
    print(f"wrote {len(by_institution)} non-Japanese review package(s) to {out_dir}")


if __name__ == "__main__":
    main()
