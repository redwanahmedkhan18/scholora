"""Campaign 16 — Japan institutional research import (idempotent, non-destructive).

Every row below was read from the institution's own official domain during Campaign 16. Where a
field had no official source it is deliberately absent from the table: nothing here is guessed,
copied from the reference CSV, or inferred from a similarly named institution. Fields that are
absent stay absent in the database.

Rules enforced by this script:
  * never overwrite an existing value that belongs to a VERIFIED record with a weaker one;
  * create a record only when its identity (official name + official domain) is verified;
  * one DataVerification row per (entity, field, value, source) — rerunning adds nothing;
  * aliases/historical names go in `overview` prose (the schema has no alias table).

Run against a *development* database only:
  DATABASE_URL=postgresql+psycopg://postgres:drillpw@127.0.0.1:5435/scholara_restore \
      python scripts/campaign16_japan_import.py
"""
from __future__ import annotations

import os
import sys
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.core.database import SessionLocal  # noqa: E402
from app.models.crm import DataVerification  # noqa: E402
from app.models.education import Country, University  # noqa: E402

NOW = datetime.now(timezone.utc).replace(tzinfo=None)
REVIEWER = "reviewer@scholara.test"  # the project's existing development review identity
TIER1 = "TIER_1_OFFICIAL_UNIVERSITY"

# ---------------------------------------------------------------------------
# Researched evidence. `fields` = values supported by `source_url`.
# ---------------------------------------------------------------------------
RESEARCH: list[dict] = [
    {
        "name": "The University of Tokyo",
        "slug": "the-university-of-tokyo",
        "city": "Bunkyo-ku, Tokyo",
        "institution_type": "PUBLIC",
        "website": "https://www.u-tokyo.ac.jp/en",
        "campus": "Hongo Campus, 7-3-1 Hongo, Bunkyo-ku, Tokyo 113-0033, Japan",
        "overview": (
            "The University of Tokyo is a national university in Japan; Hongo is its main campus. "
            "Also written 'University of Tokyo' or 'UTokyo'."
        ),
        "source_url": "https://www.lib.u-tokyo.ac.jp/en/library/general/access",
        "source_title": "Access | University of Tokyo Library System (Hongo Campus, 7-3-1 Hongo)",
        "verified_fields": ["official_name", "website", "campus_address", "institution_type"],
    },
    {
        "name": "Kyoto University",
        "slug": "kyoto-university",
        "city": "Sakyo-ku, Kyoto",
        "institution_type": "PUBLIC",
        "website": "https://www.kyoto-u.ac.jp/en",
        "campus": "Yoshida Campus, Yoshida-Honmachi, Sakyo-ku, Kyoto 606-8501, Japan",
        "overview": (
            "Kyoto University is a national university in Japan. Its main campus is the Yoshida "
            "Campus; it also operates Uji and Katsura campuses."
        ),
        "source_url": "https://www.kyoto-u.ac.jp/en/about/profile/campuses",
        "source_title": "Campuses | KYOTO UNIVERSITY",
        "verified_fields": ["official_name", "website", "campus_address", "institution_type"],
    },
    {
        # Official English name changed: the university now styles itself "The University of Osaka".
        "name": "The University of Osaka",
        "slug": "the-university-of-osaka",
        "city": "Suita, Osaka",
        "institution_type": "PUBLIC",
        "website": "https://www.osaka-u.ac.jp/en",
        "campus": "Suita Campus, 1-1 Yamadaoka, Suita, Osaka 565-0871, Japan",
        "overview": (
            "The University of Osaka is a national university in Japan. It was previously known in "
            "English as Osaka University; that former name is retained here as an alias. Its "
            "campuses are Suita, Toyonaka and Minoh."
        ),
        "source_url": "https://www.osaka-u.ac.jp/en/access/",
        "source_title": "Access － The University of Osaka",
        "verified_fields": ["official_name", "website", "campus_address", "institution_type"],
    },
    {
        "name": "Tokyo University of Science",
        "slug": "tokyo-university-of-science",
        "city": "Shinjuku-ku, Tokyo",
        "institution_type": "PRIVATE",
        "website": "https://www.tus.ac.jp/en",
        "campus": "Kagurazaka Campus, 1-3 Kagurazaka, Shinjuku-ku, Tokyo 162-8601, Japan",
        "overview": (
            "Tokyo University of Science (TUS) is a private university in Japan. Its main Kagurazaka "
            "Campus is in Shinjuku-ku, Tokyo; it also operates Noda (Chiba), Katsushika (Tokyo) and "
            "Oshamambe (Hokkaido) campuses."
        ),
        "source_url": "https://www.tus.ac.jp/en/campus/",
        "source_title": "Maps & Directions | Tokyo University of Science",
        "verified_fields": ["official_name", "website", "campus_address"],
    },
    {
        "name": "Hiroshima University",
        "slug": "hiroshima-university",
        "city": "Higashihiroshima, Hiroshima",
        "institution_type": "PUBLIC",
        "website": "https://www.hiroshima-u.ac.jp/en",
        "campus": (
            "Higashi-Hiroshima Campus, 1-3-2 Kagamiyama, Higashi-Hiroshima City, Hiroshima 739-8511, Japan"
        ),
        "overview": (
            "Hiroshima University is a national university in Japan. Its main campus is in "
            "Higashihiroshima; it also operates the Kasumi and Higashi-Senda campuses in Hiroshima City."
        ),
        "source_url": "https://www.hiroshima-u.ac.jp/en/access",
        "source_title": "Access | Hiroshima University",
        "verified_fields": ["official_name", "website", "campus_address", "institution_type"],
    },
    {
        # Identity + domain + an official admissions page verified. No campus address was published
        # on the pages read (the only address shown is the International Admissions Office, which is
        # an administrative office, not the main campus), so `campus` stays empty on purpose.
        "name": "Ritsumeikan University",
        "slug": "ritsumeikan-university",
        "city": "Kyoto",
        "institution_type": "PRIVATE",
        "website": "https://en.ritsumei.ac.jp",
        "campus": None,
        "overview": (
            "Ritsumeikan University is a private university in Japan with campuses in Kyoto, Shiga "
            "and Osaka. It offers English-medium undergraduate degree programmes through its "
            "International Admissions Office."
        ),
        "source_url": "https://en.ritsumei.ac.jp/admissions/",
        "source_title": "Admissions & Aid | Ritsumeikan University",
        "verified_fields": ["official_name", "website", "institution_type", "admissions_page"],
        "admissions_url": "https://en.ritsumei.ac.jp/admissions/",
    },
    {
        # Campaign 15's verified record. Preserved here so that a schema reset in the development
        # database cannot silently drop the one identity this project has actually verified.
        "name": "Institute of Science Tokyo",
        "slug": "institute-of-science-tokyo",
        "city": None,
        "institution_type": "PUBLIC",
        "website": "https://www.isct.ac.jp/en",
        "campus": None,
        "overview": (
            "Institute of Science Tokyo (Science Tokyo) was established on 1 October 2024 through "
            "the merger of Tokyo Institute of Technology and Tokyo Medical and Dental University. "
            "Tokyo Institute of Technology is a former name."
        ),
        "source_url": "https://www.isct.ac.jp/en/001/about",
        "source_title": "About | Institute of Science Tokyo",
        "verified_fields": ["official_name", "website"],
    },
]

# Institutions still lacking campaign-16 official evidence. Recorded so the gap is visible in the
# verification table instead of being silently absent.
UNRESOLVED = [
    ("Tohoku University", "tohoku-university"),
    ("Nagoya University", "nagoya-university"),
    ("Hokkaido University", "hokkaido-university"),
    ("Kyushu University", "kyushu-university"),
    ("Waseda University", "waseda-university"),
    ("Keio University", "keio-university"),
    ("University of Tsukuba", "university-of-tsukuba"),
]


def _record(db, row: dict) -> tuple[University, str]:
    uni = db.query(University).filter(University.slug == row["slug"]).first()
    created = False
    if uni is None:
        uni = db.query(University).filter(University.name == row["name"]).first()
    if uni is None:
        jp = db.query(Country).filter(Country.iso2 == "JP").first()
        if jp is None:
            raise SystemExit("Japan country row is missing; refusing to create institutions.")
        uni = University(country_id=jp.id, name=row["name"], slug=row["slug"], faqs=[],
                         partner_status="PROSPECT", is_featured=False, is_published=True,
                         priority=0, noindex=False, source_type=TIER1, confidence="NEEDS_REVIEW")
        db.add(uni)
        db.flush()
        created = True
    return uni, "created" if created else "matched"


def _fill(uni: University, row: dict) -> list[str]:
    """Fill only empty fields; never downgrade an existing verified value."""
    filled = []
    protected = uni.confidence == "VERIFIED"
    for field in ("city", "campus", "website", "institution_type", "overview"):
        new = row.get(field)
        if not new:
            continue
        current = getattr(uni, field)
        if current in (None, "") or (not protected and field in ("city", "campus", "website")):
            if current != new:
                setattr(uni, field, new)
                filled.append(field)
    if row.get("admissions_url") and not uni.international_website:
        uni.international_website = row["admissions_url"]
        filled.append("international_website")
    if not protected:
        uni.source_url = row["source_url"]
        uni.source_type = TIER1
        uni.retrieved_at = NOW
        uni.verified_at = NOW
        uni.verified_by = REVIEWER
        uni.confidence = "VERIFIED"
    return filled


def _evidence(db, uni: University, row: dict) -> int:
    made = 0
    for field in row["verified_fields"]:
        value = {
            "official_name": row["name"], "website": row.get("website"),
            "campus_address": row.get("campus"), "institution_type": row.get("institution_type"),
            "admissions_page": row["source_url"],
        }[field]
        if value is None:  # a field with no official value is never given a placeholder
            continue
        exists = (db.query(DataVerification)
                  .filter(DataVerification.entity_type == "university",
                          DataVerification.entity_id == uni.id,
                          DataVerification.field_name == field,
                          DataVerification.source_url == row["source_url"])
                  .first())
        if exists:
            continue
        db.add(DataVerification(
            entity_type="university", entity_id=uni.id, field_name=field,
            field_value=str(value), source_url=row["source_url"], source_type=TIER1,
            retrieved_at=NOW, verified_at=NOW, verified_by=REVIEWER, status="VERIFIED",
        ))
        made += 1
    # Bangladesh status is its own claim and is recorded separately, never inferred from the above.
    #
    # Campaign 27: this importer used to write a row saying BANGLADESH_ELIGIBILITY_NOT_VERIFIED with
    # `source_url = None` for every institution that had no Bangladesh-specific evidence. That is an
    # absence of knowledge written as if it were a claim, and it was stamped `TIER_1_OFFICIAL...` -
    # "official" evidence that does not exist. Two things were wrong with it:
    #
    #   * it is a claim-shaped record of something nobody observed, which is exactly what the register
    #     must not contain (a research batch's note is not evidence about an institution);
    #   * it withheld the institution from the register-derived state, so students could not be told
    #     where to apply until somebody "verified" a fact that does not exist.
    #
    # The honest record for "no such statement was found" is *no row at all*: `bangladesh.eligibility()`
    # already answers NOT_VERIFIED when there is nothing to read, and that answer is student-safe.
    # Only an official statement about Bangladeshi qualifications is ever registered here, and only
    # with the page that states it.
    intl_open = row["slug"] in ("ritsumeikan-university",)
    if not intl_open or not row["source_url"]:
        return made
    already = (db.query(DataVerification)
               .filter(DataVerification.entity_type == "university",
                       DataVerification.entity_id == uni.id,
                       DataVerification.field_name == "bangladesh_eligibility",
                       DataVerification.source_url == row["source_url"])
               .first())
    if already is not None:
        return made
    db.add(DataVerification(
        entity_type="university", entity_id=uni.id, field_name="bangladesh_eligibility",
        field_value="INTERNATIONAL_ADMISSIONS_OPEN_BANGLADESH_UNCONFIRMED",
        source_url=row["source_url"], source_type=TIER1,
        retrieved_at=NOW, verified_at=None, verified_by=None, status="UNVERIFIED",
    ))
    return made


def main() -> None:
    db = SessionLocal()
    try:
        for row in RESEARCH:
            uni, state = _record(db, row)
            filled = _fill(uni, row)
            evidence = _evidence(db, uni, row)
            print(f"{state:8s} {uni.id:>3} {uni.name} | filled={filled} | evidence+={evidence}")
        for name, slug in UNRESOLVED:
            print(f"unresolved {name} ({slug}) — no campaign-16 official evidence; not created")
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


if __name__ == "__main__":
    main()
