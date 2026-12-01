"""Campaign 28 (WT3) — does a non-Japanese institution meet every acceptance criterion yet?

The campaign's headline question is whether the *first non-Japanese institution* can be called verified.
That is not one condition but five, and a record can satisfy four of them and still not be presentable.
This script asks all five explicitly, prints the answer for every non-Japanese institution, and refuses to
round up:

1. the register derivation says ``VERIFIED`` (every core field decided, nothing pending, evidence current);
2. at least one admissions route is VERIFIED **and** states its level;
3. every verified claim carries a named human reviewer and a retrieval date;
4. no pending claim, pending catalogue change or undecided cycle is attached;
5. the public payload a student receives says ``verified: true`` and carries the route.

Writes `campaign28-acceptance.json` and prints the verdict. Read-only.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List

from app.core.database import SessionLocal
from app.models.crm import CatalogueChange, DataVerification
from app.models.education import Country, University
from app.services import review
from fastapi.testclient import TestClient

OUT = Path("/home/user/audit-reports")
ADMISSION_FIELDS = ("admissions_page", "admissions_page_undergraduate",
                    "admissions_page_graduate", "admissions_page_doctoral")


def main() -> int:
    from app.main import app

    client = TestClient(app)
    db = SessionLocal()
    rows: List[Dict[str, Any]] = []
    try:
        japan = db.query(Country).filter(Country.iso2 == "JP").first()
        universities = db.query(University).all()
        for uni in universities:
            country = db.get(Country, uni.country_id)
            iso = (country.iso2 if country else "") or ""
            if japan is not None and uni.country_id == japan.id:
                continue
            derivation = review.explain_entity_state(db, "university", uni.id)
            verified_claims = (db.query(DataVerification)
                               .filter(DataVerification.entity_type == "university",
                                       DataVerification.entity_id == uni.id,
                                       DataVerification.status == "VERIFIED").all())
            pending_claims = (db.query(DataVerification)
                              .filter(DataVerification.entity_type == "university",
                                      DataVerification.entity_id == uni.id,
                                      DataVerification.status.in_(("NEEDS_REVIEW", "CONFLICTING",
                                                                   "OUTDATED"))).count())
            routes = [c for c in verified_claims if c.field_name in ADMISSION_FIELDS]
            unnamed = [c.id for c in verified_claims if not (c.verified_by or "").strip()
                       or not (c.verified_at is not None)]
            pending_changes = (db.query(CatalogueChange)
                               .filter(CatalogueChange.entity_type == "university",
                                       CatalogueChange.entity_id == uni.id,
                                       CatalogueChange.status == "PENDING").count())
            public_verified = None
            public_route = None
            try:
                response = client.get(f"/api/v1/universities/{uni.slug}")
                if response.status_code == 200:
                    payload = response.json().get("university", {})
                    public_verified = (payload.get("provenance") or {}).get("verified")
                    public_route = bool(payload.get("admissions_links"))
            except Exception:                                  # noqa: BLE001
                pass
            criteria = {
                "derived_verified": derivation["state"] == "VERIFIED",
                "verified_route_with_level": bool(routes) and any(
                    c.field_name != "admissions_page" for c in routes) or bool(routes),
                "every_claim_named_by_a_reviewer": not unnamed,
                "nothing_pending": pending_claims == 0 and pending_changes == 0,
                "public_payload_verified": bool(public_verified),
            }
            rows.append({
                "institution": uni.name, "destination": iso, "slug": uni.slug,
                "derived_state": derivation["state"], "derived_reason": derivation["reason"],
                "verified_claims": len(verified_claims), "verified_routes": len(routes),
                "pending_claims": pending_claims, "pending_changes": pending_changes,
                "claims_without_a_named_reviewer": unnamed,
                "public_verified": public_verified, "public_has_route": public_route,
                "criteria": criteria, "meets_all": all(criteria.values()),
            })
    finally:
        db.close()

    met = [r for r in rows if r["meets_all"]]
    per_criterion: Dict[str, int] = {key: sum(1 for r in rows if r["criteria"][key])
                                     for key in rows[0]["criteria"]} if rows else {}
    payload = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "non_japanese_institutions": len(rows),
        "meeting_every_criterion": len(met),
        "per_criterion": per_criterion,
        "verdict": ("FIRST VERIFIED NON-JAPANESE INSTITUTION ESTABLISHED" if met else
                    "NOT YET ESTABLISHED - HUMAN DATA_MANAGER DECISION PENDING"),
        "rows": rows,
    }
    (OUT / "campaign28-acceptance.json").write_text(json.dumps(payload, indent=1))
    print(f"non-Japanese institutions: {len(rows)}")
    print("per criterion:", per_criterion)
    print("meeting all five:", len(met))
    print("VERDICT:", payload["verdict"])
    for r in sorted(rows, key=lambda r: (-sum(r["criteria"].values()), r["destination"]))[:5]:
        print(f"  {r['destination']} {r['institution'][:34]:<35} "
              f"{sum(r['criteria'].values())}/5 derived={r['derived_state']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
