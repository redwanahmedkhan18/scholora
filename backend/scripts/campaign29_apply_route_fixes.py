"""Campaign 29 (WT2) — apply the honorary/catalogue non-route rule to the review inventory.

Campaign 28's inventory recommended `VERIFIED` for three Nicosia claims that are not admissions routes:
131 `/bachelor-degrees/` (catalogue), 132 `/master-degrees/` (catalogue) and 133 `/honorary-phds/`
(an honorary award page). Re-deriving them from the stored evidence (no new fetch) and rewriting the
inventory, conflict register, queue and packages keeps the recommendation honest. It changes no database
row and approves nothing; the corrected proposal is WITHDRAW, which a human still decides.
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
    131: ("the page is a bachelor-degree *catalogue* (/bachelor-degrees/), not an admissions route"),
    132: ("the page is a master-degree *catalogue* (/master-degrees/), not an admissions route"),
    133: ("the page is an *honorary* PhD page, which is an award, not doctoral admissions"),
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
        reason = CORRECTIONS.get(row["claim_id"])
        if not reason:
            continue
        row["reading"] = "NOT_AN_ADMISSIONS_ROUTE"
        row["reason"] = reason
        row["recommendation"] = "WITHDRAW with a reason"
        row["scope_note"] = (
            "Campaign 29 WT2 correction: this is not an admissions route "
            "(see campaign29-independent-audit.md, finding E3).")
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
