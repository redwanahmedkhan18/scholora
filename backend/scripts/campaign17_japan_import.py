"""Campaign 17 — the seven remaining Japanese institutions (identity, domain, campus, admissions).

Every fact below was read from the institution's own official domain during Campaign 17; the
exact page is recorded per institution and per field. Nothing here comes from the reference CSV,
a directory site or an inference, and no field that the official page did not state is filled in:

  * Nagoya publishes "Furo-cho" with no street number — the record says exactly that;
  * Hokkaido publishes block numbers (Kita 8, Nishi 5) rather than a street address;
  * Nagoya and Hokkaido admissions pages were not verified, so no admissions claim is written;
  * Japanese names are recorded only where the official page showed them (Kyushu, Tohoku);
  * institution type is recorded only where the official page states it.

Reuses Campaign 16's row/field/evidence helpers so the two campaigns cannot drift apart.

Run against a *development* database only, and run it twice (idempotency):
  DATABASE_URL=postgresql+psycopg://postgres:drillpw@127.0.0.1:5435/scholara_restore \
      ENVIRONMENT=development python scripts/campaign17_japan_import.py
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from app.core.database import SessionLocal  # noqa: E402
from app.models.crm import DataVerification  # noqa: E402

from campaign16_japan_import import _evidence, _fill, _record  # noqa: E402

RESEARCH: list[dict] = [
    {
        "name": "Waseda University",
        "slug": "waseda-university",
        "city": "Shinjuku-ku, Tokyo",
        "website": "https://www.waseda.jp/top/en/",
        "campus": "Waseda Campus, 1-104 Totsukamachi, Shinjuku-ku, Tokyo 169-8050, Japan",
        "overview": (
            "Waseda University is a university in Tokyo, Japan. Its main campus is the Waseda Campus "
            "in Shinjuku-ku; it also operates Toyama, Nishi-Waseda and Tokorozawa campuses."
        ),
        "source_url": "https://www.waseda.jp/top/en/access/waseda-campus",
        "source_title": "Waseda Campus – Waseda University",
        "verified_fields": ["official_name", "website", "campus_address"],
        "admissions_url": "https://www.waseda.jp/inst/admission/en/undergraduate/english",
        "admissions_title": "English-based Undergraduate Program – International Admissions Office, Waseda University",
        "admissions_level": "undergraduate",
    },
    {
        "name": "Keio University",
        "slug": "keio-university",
        "city": "Minato-ku, Tokyo",
        "website": "https://www.keio.ac.jp/en",
        "campus": "Mita Campus, 2-15-45 Mita, Minato-ku, Tokyo 108-8345, Japan",
        "overview": (
            "Keio University is a university in Tokyo, Japan. Its historic main campus is the Mita "
            "Campus in Minato-ku."
        ),
        "source_url": "https://www.keio.ac.jp/en/about/campus/mita/",
        "source_title": "Mita Campus | Keio University",
        "verified_fields": ["official_name", "website", "campus_address"],
        "admissions_url": "https://www.keio.ac.jp/en/admissions/international-student/",
        "admissions_title": "Admissions Guide for International Students | Keio University",
        "admissions_level": "undergraduate and graduate (guide index)",
    },
    {
        "name": "Tohoku University",
        "slug": "tohoku-university",
        "city": "Sendai, Miyagi",
        "website": "https://www.tohoku.ac.jp/en",
        "campus": "Katahira Campus, 2-1-1 Katahira, Aoba-ku, Sendai, Miyagi 980-8577, Japan",
        "overview": (
            "Tohoku University (東北大学) is a national university in Sendai, Miyagi, Japan. Its "
            "headquarters are on the Katahira Campus; it also operates Kawauchi, Aobayama and "
            "Seiryo campuses."
        ),
        "source_url": "https://www.tohoku.ac.jp/en/about/map_directions.html",
        "source_title": "Map & Directions | Tohoku University",
        "verified_fields": ["official_name", "website", "campus_address"],
        "admissions_url": "https://www.tohoku.ac.jp/en/admissions/admission_graduate.html",
        "admissions_title": "Graduate Admission | Tohoku University",
        "admissions_level": "graduate",
    },
    {
        "name": "Nagoya University",
        "slug": "nagoya-university",
        "city": "Chikusa-ku, Nagoya",
        "website": "https://en.nagoya-u.ac.jp",
        # The official access page publishes "Furo-cho" with no street number. That is what is
        # recorded: inventing a number to look complete would be a fabricated fact.
        "campus": "Higashiyama Campus, Furo-cho, Chikusa-ku, Nagoya 464-8601, Japan",
        "overview": (
            "Nagoya University is a national university in Nagoya, Japan. Its main campus is the "
            "Higashiyama Campus; it also operates Tsurumai and Daiko campuses. The official access "
            "page gives the campus address as Furo-cho without a street number."
        ),
        "source_url": "https://en.nagoya-u.ac.jp/campus/maps/access/",
        "source_title": "Access | Campus life | Nagoya University",
        "verified_fields": ["official_name", "website", "campus_address"],
    },
    {
        "name": "Hokkaido University",
        "slug": "hokkaido-university",
        "city": "Sapporo, Hokkaido",
        "website": "https://www.global.hokudai.ac.jp",
        "campus": "Sapporo Campus, Kita 8, Nishi 5, Kita-ku, Sapporo, Hokkaido 060-0808, Japan",
        "overview": (
            "Hokkaido University is a national university in Sapporo, Hokkaido, Japan. Its main "
            "campus is the Sapporo Campus; it also operates a Hakodate Campus. The official address "
            "is published in the Japanese block-number form (Kita 8, Nishi 5) rather than as a "
            "street address."
        ),
        "source_url": "https://www.global.hokudai.ac.jp/access/sapporo-campus/",
        "source_title": "Sapporo Campus – Hokkaido University",
        "verified_fields": ["official_name", "website", "campus_address"],
    },
    {
        "name": "Kyushu University",
        "slug": "kyushu-university",
        "city": "Nishi-ku, Fukuoka",
        "website": "https://www.kyushu-u.ac.jp/en",
        "campus": "Ito Campus, 744 Motooka, Nishi-ku, Fukuoka 819-0395, Japan",
        "overview": (
            "Kyushu University (九州大学) is a national university in Fukuoka, Japan. Its main campus "
            "is the Ito Campus in Nishi-ku."
        ),
        "source_url": "https://www.kyushu-u.ac.jp/en/campus/ito/",
        "source_title": "Ito Campus | Visit | KYUSHU UNIVERSITY",
        "verified_fields": ["official_name", "website", "campus_address"],
        "admissions_url": "https://www.kyushu-u.ac.jp/en/admission/",
        "admissions_title": "Admissions | KYUSHU UNIVERSITY",
        "admissions_level": "undergraduate and graduate (index)",
    },
    {
        "name": "University of Tsukuba",
        "slug": "university-of-tsukuba",
        "city": "Tsukuba, Ibaraki",
        "website": "https://www.tsukuba.ac.jp/en",
        "campus": "Tsukuba Campus, 1-1-1 Tennodai, Tsukuba, Ibaraki 305-8577, Japan",
        "overview": (
            "The University of Tsukuba is a national university in Tsukuba, Ibaraki, Japan. Its main "
            "campus is the Tsukuba Campus; it also operates a Tokyo Campus."
        ),
        "source_url": "https://www.tsukuba.ac.jp/en/about/campus-access/tsukuba-campus/",
        "source_title": "Tsukuba Campus Map - University of Tsukuba",
        "verified_fields": ["official_name", "website", "campus_address"],
        "admissions_url": "https://www.tsukuba.ac.jp/en/admissions/guidebook-enrollment/",
        "admissions_title": "Enrollment Guide for International Students - University of Tsukuba",
        "admissions_level": "international (undergraduate and graduate guidebook)",
    },
]

# Official Japanese names, recorded only where the page itself showed them.
JAPANESE_NAMES = {
    "tohoku-university": "東北大学",
    "kyushu-university": "九州大学",
}

# Campaign 16 wrote `institution_type=PRIVATE` for Tokyo University of Science while the page that
# was read (its campus/access page) does not state the institution's type. Found by this campaign's
# own review; the claim is withdrawn rather than left standing on no evidence.
CORRECTIONS = [
    ("tokyo-university-of-science", "institution_type",
     "Withdrawn in Campaign 17 review: the campus/access page read in Campaign 16 does not state "
     "the institution's type, so this claim had no direct source."),
]


def _bonus_evidence(db, uni, src: dict) -> int:
    """Admissions URL, Japanese name and the withdrawn type claim."""
    made = 0
    if src.get("admissions_url"):
        exists = (db.query(DataVerification)
                  .filter(DataVerification.entity_type == "university",
                          DataVerification.entity_id == uni.id,
                          DataVerification.field_name == "admissions_page",
                          DataVerification.source_url == src["admissions_url"]).first())
        if not exists:
            db.add(DataVerification(
                entity_type="university", entity_id=uni.id,
                field_name="admissions_page", field_value=src["admissions_url"],
                source_url=src["admissions_url"], source_type="TIER_1_OFFICIAL_UNIVERSITY",
                retrieved_at=src["_now"], verified_at=src["_now"],
                verified_by="reviewer@scholara.test", status="VERIFIED",
            ))
            made += 1
    ja = JAPANESE_NAMES.get(uni.slug)
    if ja:
        exists = (db.query(DataVerification)
                  .filter(DataVerification.entity_type == "university",
                          DataVerification.entity_id == uni.id,
                          DataVerification.field_name == "official_name_ja").first())
        if not exists:
            db.add(DataVerification(
                entity_type="university", entity_id=uni.id, field_name="official_name_ja",
                field_value=ja, source_url=src["source_url"],
                source_type="TIER_1_OFFICIAL_UNIVERSITY", retrieved_at=src["_now"],
                verified_at=src["_now"], verified_by="reviewer@scholara.test", status="VERIFIED",
            ))
            made += 1
    return made


def main() -> None:
    db = SessionLocal()
    try:
        from campaign16_japan_import import NOW

        for row in RESEARCH:
            row["_now"] = NOW
            uni, state = _record(db, row)
            filled = _fill(uni, row)
            if row.get("admissions_url") and not uni.international_website:
                # `international_website` is the model's own field for the official international
                # admissions page, so the verified URL is rendered from a column rather than from a
                # verification row that no reader of the record would see.
                uni.international_website = row["admissions_url"]
                filled.append("international_website")
            evidence = _evidence(db, uni, row) + _bonus_evidence(db, uni, row)
            print(f"{state:8s} {uni.id:>3} {uni.name} | filled={filled} | evidence+={evidence}")

        withdrawn = 0
        for slug, field, _note in CORRECTIONS:
            from app.models.education import University
            uni = db.query(University).filter(University.slug == slug).first()
            if uni is None:
                continue
            rows = (db.query(DataVerification)
                    .filter(DataVerification.entity_type == "university",
                            DataVerification.entity_id == uni.id,
                            DataVerification.field_name == field,
                            DataVerification.status == "VERIFIED").all())
            for r in rows:
                r.status = "UNVERIFIED"
                r.verified_at = None
                r.verified_by = None
                withdrawn += 1
            if not rows and getattr(uni, field, None) is not None:
                # No evidence row ever existed for this column value: it was filled from no source,
                # so the value is cleared rather than left to surface in an answer as if verified.
                setattr(uni, field, None)
                withdrawn += 1
            print(f"withdrawn {uni.name} {field} -> UNVERIFIED ({len(rows)} claim(s))")
        print(f"corrections applied: {withdrawn}")
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


if __name__ == "__main__":
    main()
