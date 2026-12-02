"""Campaign 38 — the reconciliation content hash must be reproducible across rebuilds.

WT1 found that ``content_hash`` changed between independent rebuilds of the same versioned CSVs
(three rebuilds → three hashes, identical classifications) because each candidate carries the
source database's auto-increment ``source_claim_id`` and import-time ``retrieved_at`` /
``verified_at`` / ``review_due_at``. ``stable_hash`` hashes the classification over a projection
that drops exactly those build-time fields, so logically-identical corpora hash equally.

These tests pin that property without a database: they build a representative manifest, mutate only
the build-time fields, and assert the stable hash is unchanged — while a genuine logical change still
changes it. A final test proves two independent synthetic corpora (different row ids and timestamps,
same content) reconcile to the same stable hash.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from app.core.database import Base
from app.models.crm import DataVerification
from app.models.education import Country, Program, University
from app.services import reconciliation
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker


def _mk(tmp_path, name):
    engine = create_engine(f"sqlite:///{tmp_path/name}")
    Base.metadata.create_all(engine)
    return engine, sessionmaker(bind=engine, autoflush=False)()


def _seed_corpus(db, *, stamp: datetime, tag: str):
    """Two logically-identical corpora whose *build-time* fields differ (ids, timestamps)."""
    country = Country(name="United States", slug="united-states", iso2="US", iso_code="US",
                      kind="COUNTRY", is_study_destination=True)
    db.add(country)
    db.flush()
    uni = University(name="Example University", slug="example-university", country_id=country.id,
                     is_published=True)
    db.add(uni)
    db.flush()
    prog = Program(name="MSc Computer Science", slug="msc-computer-science",
                   university_id=uni.id, degree_level="MASTERS", is_published=True)
    db.add(prog)
    db.flush()
    db.add(DataVerification(
        entity_type="program_requirement", entity_id=prog.id, field_name="ielts_overall",
        field_value="6.5", source_url="https://example.ac.uk/admissions",
        source_type="TIER_1_OFFICIAL_UNIVERSITY", retrieved_at=stamp, verified_at=stamp,
        status="NEEDS_REVIEW",
    ))
    db.commit()


def _manifest(tmp_path, tag, stamp):
    _e, source = _mk(tmp_path, f"src-{tag}.db")
    _e2, target = _mk(tmp_path, f"tgt-{tag}.db")
    _seed_corpus(source, stamp=stamp, tag=tag)
    # Target holds nothing, so the claim is classified the same way regardless of ids/timestamps.
    return reconciliation.build_manifest(source_db=source, target_db=target,
                                         source_label="sqlite", target_label="sqlite",
                                         now=datetime(2026, 12, 2, tzinfo=timezone.utc))


def test_the_stable_hash_ignores_build_time_fields(tmp_path):
    """Same logical content, different source_claim_id and retrieved_at → identical stable_hash."""
    early = _manifest(tmp_path, "a", datetime(2026, 1, 1, tzinfo=timezone.utc))
    late = _manifest(tmp_path, "b", datetime(2026, 9, 9, tzinfo=timezone.utc))
    assert early["stable_hash"] == late["stable_hash"]
    # The legacy content_hash is expected to differ — it still hashes the volatile fields.
    assert early["content_hash"] != late["content_hash"]


def test_the_stable_hash_changes_when_the_classification_changes(tmp_path):
    """A genuine logical change (a different claim field) must change the stable hash."""
    base = _manifest(tmp_path, "one", datetime(2026, 1, 1, tzinfo=timezone.utc))
    tampered = dict(base)
    tampered["candidates"] = [dict(c) for c in base["candidates"]]
    tampered["candidates"][0]["field_name"] = "tuition_annual"
    assert reconciliation.stable_hash(tampered) != base["stable_hash"]


def test_stable_projection_drops_exactly_the_volatile_fields(tmp_path):
    manifest = _manifest(tmp_path, "proj", datetime(2026, 3, 3, tzinfo=timezone.utc))
    projection = reconciliation.stable_projection(manifest)
    for candidate in projection["candidates"]:
        for field in reconciliation._VOLATILE_CANDIDATE_FIELDS:
            assert field not in candidate, field
    assert "content_hash" not in projection and "generated_at" not in projection \
        and "stable_hash" not in projection


def test_two_independent_corpora_hash_equally(tmp_path):
    """The end-to-end property: two separate builds (different ids and clocks) agree."""
    first = _manifest(tmp_path, "x", datetime(2026, 2, 2, tzinfo=timezone.utc))
    second = _manifest(tmp_path, "y", datetime(2026, 11, 11, tzinfo=timezone.utc)
                       + timedelta(minutes=7))
    assert first["stable_hash"] == second["stable_hash"]
    assert first["counts_by_classification"] == second["counts_by_classification"]
