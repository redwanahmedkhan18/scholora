"""Campaign 28 (WT2) — apply the corrected "is this an admissions route" rule to the WT1 inventory.

The WT1 inventory was generated before the non-route rule existed, so two claims were recorded as
`SUPPORTED`/`VERIFIED` when the page is not an admissions route:

* claim 140 — Cyberjaya `/forms/postgraduate-by-research-progress-report-2` (a progress-report form);
* claim 139 — Nagoya `/research/organizations/doctoral-education-consortium/` (a research page).

Re-deriving them from the *stored* evidence (no new fetch) and rewriting the three WT1 documents keeps
the queue, the conflict register and the packages consistent. It changes no database row and approves
nothing; the corrected proposal for both is WITHDRAW, which a human still has to decide.
"""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent
BACKEND = SCRIPTS.parent
sys.path.insert(0, str(BACKEND))
sys.path.insert(0, str(SCRIPTS))

OUT = Path("/home/user/audit-reports")
INVENTORY = OUT / "campaign28-review-inventory.json"

CORRECTIONS = {
    140: ("NOT_AN_ADMISSIONS_ROUTE",
          "the page is a postgraduate by-research *progress report form* (/forms/...), not an "
          "admissions route: it is for current candidates, and it contains no applying language",
          "WITHDRAW with a reason"),
    139: ("NOT_AN_ADMISSIONS_ROUTE",
          "the page is a *research* page about a doctoral education consortium "
          "(/research/organizations/...), not an admissions route: it contains no applying language",
          "WITHDRAW with a reason"),
}


def _load(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def main() -> int:
    inventory = _load("campaign28_review_inventory", "campaign28_review_inventory.py")
    packages = _load("campaign28_review_packages", "campaign28_review_packages.py")

    package = json.loads(INVENTORY.read_text())
    changed = 0
    for row in package["claims"]:
        fix = CORRECTIONS.get(row["claim_id"])
        if not fix:
            continue
        reading, reason, recommendation = fix
        if row.get("reading") == reading and row.get("recommendation") == recommendation:
            continue
        row["reading"] = reading
        row["reason"] = reason
        row["recommendation"] = recommendation
        row["scope_note"] = (
            "Campaign 28 WT2 correction: this is not an admissions route; the WT1 keyword "
            "classifier missed it (see campaign28-evidence-quality-findings.md, finding E1).")
        changed += 1

    INVENTORY.write_text(json.dumps(package, indent=1))
    (OUT / "campaign28-global-review-inventory.md").write_text(inventory.inventory_md(package))
    (OUT / "campaign28-evidence-conflict-register.md").write_text(inventory.conflicts_md(package))
    (OUT / "campaign28-human-review-queue.md").write_text(inventory.queue_md(package))
    packages.main()
    print(f"corrected {changed} claim(s); regenerated inventory, conflicts, queue and packages")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
