"""Campaign 27 — merge the per-batch research registers into one register for all seventeen destinations.

The research runs were done destination by destination because a blocked site can hold a batch open for
minutes. Each run wrote its own JSON; this merges them by destination code and marks, explicitly, the
destinations that hold no institutions at all - so "not researched" and "researched, nothing found" and
"no institution in the catalogue" stay three different statements.

Usage:
  python scripts/campaign27_merge_research.py OUT.json OUT.md IN1.json IN2.json ...
"""
from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
from pathlib import Path

DESTINATIONS = ["US", "GB", "CA", "AU", "IE", "DE", "HU", "CY", "SA", "NZ", "JP", "MY", "KR", "ES",
                "AE", "FI"]


def _host(url: str) -> str:
    from urllib.parse import urlparse

    return (urlparse(url or "").hostname or "").lower().replace("www.", "")


def main() -> None:
    if len(sys.argv) < 4:
        raise SystemExit("usage: campaign27_merge_research.py OUT.json OUT.md IN1.json [IN2.json ...]")
    out_json, out_md = Path(sys.argv[1]), Path(sys.argv[2])
    inputs = [Path(p) for p in sys.argv[3:]]

    merged: dict[str, dict] = {}
    for path in inputs:
        if not path.exists():
            continue
        package = json.loads(path.read_text())
        for row in package.get("destinations", []):
            code = row.get("destination")
            if not code:
                continue
            existing = merged.get(code)
            # Later runs win per destination, and a run that actually researched institutions beats one
            # that only recorded "no country row".
            if existing is None or (row.get("institutions") and not existing.get("institutions")):
                merged[code] = row

    rows = []
    for code in DESTINATIONS:
        row = merged.get(code)
        if row is None:
            rows.append({"destination": code, "country": None, "institutions": [],
                         "note": "not reached by any research batch in this campaign"})
            continue
        rows.append(row)

    package = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "destinations": rows,
        "total_institutions": sum(len(r.get("institutions", [])) for r in rows),
        "total_claims_queued": sum(len(i.get("claims_created", []))
                                   for r in rows for i in r.get("institutions", [])),
        "scope_note": ("A discovered page is registered as NEEDS_REVIEW, so this register is the "
                       "review queue, not coverage. Pages that answered are listed; pages that were "
                       "refused or unreachable are listed as such, because those are part of the truth."),
    }
    out_json.write_text(json.dumps(package, indent=2, ensure_ascii=False))
    out_md.write_text(markdown(package))
    print(f"wrote {out_md}")
    print(f"wrote {out_json}")
    print(f"institutions={package['total_institutions']} claims_queued={package['total_claims_queued']}")


def markdown(package: dict) -> str:
    out = ["# Campaign 27 — global admissions research register", "",
           f"*Generated {package['generated_at']} from per-destination research runs.*", "",
           package["scope_note"], "", "Levels: `general` = international/unspecified admissions, "
           "`undergraduate`, `master's`, `doctoral` (PhD). A page appears under a level only when the "
           "page itself states that level in its own title or first heading.", ""]
    for row in package["destinations"]:
        out.append(f"## {row.get('country') or row['destination']} (`{row['destination']}`)")
        out.append("")
        if row.get("note") and not row.get("institutions"):
            out.append(f"*{row['note']}*")
            out.append("")
            continue
        if not row.get("institutions"):
            out.append("*No institution of this destination exists in the catalogue, so there is "
                       "nothing to read. This is a gap in the catalogue, not a failed fetch.*")
            out.append("")
            continue
        out.append("| Institution | Homepage | General | Undergraduate | Master's | Doctoral | "
                   "Claims queued |")
        out.append("|---|---|---|---|---|---|---|")
        for record in row["institutions"]:
            inst = record["institution"]
            home = record.get("homepage") or {}
            home_state = (f"HTTP {home.get('status')}" if home.get("status")
                          else (home.get("error") or "not read"))
            cells = []
            for level in ("general", "undergraduate", "graduate", "doctoral"):
                level_row = (record.get("levels") or {}).get(level)
                if not level_row:
                    cells.append("—")
                elif level_row.get("found"):
                    found = level_row["found"]
                    cells.append(f"[{_host(found['url'])}]({found['url']})")
                else:
                    tried = len(level_row.get("attempts") or [])
                    cells.append(f"none confirmed ({tried} tried)" if tried else "no candidate")
            out.append(f"| {inst['name']} | {home_state} | " + " | ".join(cells) + " | "
                       f"{len(record.get('claims_created', []))} |")
        out.append("")
    return "\n".join(out)


if __name__ == "__main__":
    main()
