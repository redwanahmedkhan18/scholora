"""Campaign 23 — year-independent admissions-cycle metadata, lifecycle and monitoring.

The property under test is not "2026-2027 works". It is that **no code path knows what year it is**:
adding a cycle for any future year needs no edit, older cycles are never overwritten, an academic-year
label never becomes an application window, and a machine-discovered candidate is never student-facing.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta

import pytest
from app.core.database import SessionLocal
from app.models.crm import DataVerification
from app.models.cycle import META_CANDIDATE, META_VERIFIED, AdmissionCycle
from app.models.education import Country, University
from app.services import cycles, monitor


# ---------------------------------------------------------------- extraction / normalization
@pytest.mark.parametrize("label,normalized,fmt", [
    ("2026-2027", "2026-2027", "ACADEMIC_YEAR"),
    ("2027-2028 Admissions Guide", "2027-2028", "ACADEMIC_YEAR"),
    ("2027", "2027", "YEAR"),
    ("Fall 2027 Intake", "2027-FALL", "SEASON"),
    ("Spring 2028", "2028-SPRING", "SEASON"),
    ("2027 Admission Round 2", "2027-R2", "ROUND"),
    ("September 2027 Entry", "2027-09", "MONTH_INTAKE"),
    # Far beyond anything that existed when this code was written: proves the model is not tied to a
    # particular year and needs no annual edit.
    ("2035-2036 Academic Year", "2035-2036", "ACADEMIC_YEAR"),
    ("Fall 2040", "2040-FALL", "SEASON"),
    # No upper bound on the calendar: a cycle published centuries from now needs no code change.
    ("3100-3101 Academic Year", "3100-3101", "ACADEMIC_YEAR"),
])
def test_cycle_formats_are_read_without_year_constants(label, normalized, fmt):
    reading = cycles.normalize_label(label)
    assert reading["normalized"] == normalized
    assert reading["format"] == fmt


def test_a_non_consecutive_range_is_not_forced_into_an_academic_year():
    reading = cycles.normalize_label("2027-2030 plan")
    assert reading["normalized"] is None and reading["format"] == "AMBIGUOUS_RANGE"


def test_a_label_without_a_year_stays_undetermined():
    assert cycles.extract_cycle("Admissions information for international students") is None
    assert cycles.normalize_label("")["normalized"] is None


def test_the_official_wording_is_preserved_with_an_evidence_excerpt():
    reading = cycles.extract_cycle("Admissions Guide for International Applicants 2026-2027 edition")
    assert reading["official_label"] == "2026-2027"
    assert "2026-2027" in reading["evidence_excerpt"]


# ---------------------------------------------------------------- lifecycle
def test_lifecycle_comes_from_dates_only():
    today = date(2031, 5, 1)
    assert cycles.lifecycle_from_dates(date(2031, 1, 1), date(2031, 6, 1), today=today) == "OPEN"
    assert cycles.lifecycle_from_dates(date(2032, 1, 1), date(2032, 6, 1), today=today) == "UPCOMING"
    assert cycles.lifecycle_from_dates(date(2030, 1, 1), date(2030, 6, 1), today=today) == "CLOSED"


def test_an_academic_year_alone_never_opens_an_application_window():
    assert cycles.lifecycle_from_dates() == "UNDETERMINED"
    assert cycles.lifecycle_from_dates(explicitly_historical=True) == "HISTORICAL"


# ---------------------------------------------------------------- coexistence, no hardcoded years
@pytest.fixture()
def db():
    session = SessionLocal()
    jp = session.query(Country).filter(Country.iso2 == "JP").first()
    if jp is None:
        pytest.skip("Japan country row is not seeded in this database")
    uni = University(country_id=jp.id, name="Cycle Test University", slug="cycle-test-university",
                     city="Test, Japan", campus="Test Campus", website="https://cycle-test.ac.jp",
                     source_url="https://cycle-test.ac.jp/admissions", source_type="TIER_1_OFFICIAL_UNIVERSITY",
                     confidence="VERIFIED", verified_at=datetime(2026, 11, 29),
                     verified_by="reviewer@scholara.test", is_published=True, faqs=[],
                     partner_status="PROSPECT", is_featured=False, priority=0, noindex=False,
                     overview="Fixture institution for cycle tests.")
    session.add(uni)
    session.flush()
    try:
        yield session, uni
    finally:
        session.query(AdmissionCycle).filter(AdmissionCycle.entity_id == uni.id).delete()
        session.query(DataVerification).filter(DataVerification.entity_id == uni.id).delete()
        session.delete(uni)
        session.commit()
        session.close()


def _claim(db, uni, url="https://cycle-test.ac.jp/guide.pdf"):
    claim = DataVerification(entity_type="university", entity_id=uni.id,
                             field_name="admissions_page_graduate", field_value=url, source_url=url,
                             source_type="TIER_1_OFFICIAL_UNIVERSITY",
                             retrieved_at=datetime(2026, 11, 29), verified_at=datetime(2026, 11, 29),
                             verified_by="reviewer@scholara.test", status="VERIFIED")
    db.add(claim)
    db.flush()
    return claim


def _cycle(db, uni, claim, label, status=META_VERIFIED):
    reading = cycles.normalize_label(label)
    row = AdmissionCycle(verification_id=claim.id, entity_type="university", entity_id=uni.id,
                         field_name="admissions_page_graduate", official_label=label,
                         normalized=reading["normalized"], cycle_format=reading["format"],
                         start_year=reading["start_year"], end_year=reading["end_year"],
                         status=status, lifecycle="UNDETERMINED",
                         source_url="https://cycle-test.ac.jp/guide.pdf")
    db.add(row)
    db.flush()
    return row


def test_cycles_coexist_and_are_never_overwritten(db):
    session, uni = db
    claim = _claim(session, uni)
    for label in ("2025-2026", "2026-2027", "2027-2028", "2028-2029"):
        _cycle(session, uni, claim, label)
    session.commit()
    labels = [r.official_label for r in session.query(AdmissionCycle)
              .filter(AdmissionCycle.entity_id == uni.id).all()]
    assert sorted(labels) == ["2025-2026", "2026-2027", "2027-2028", "2028-2029"]


def test_the_latest_verified_cycle_is_found_without_a_hardcoded_year(db):
    session, uni = db
    claim = _claim(session, uni)
    rows = [_cycle(session, uni, claim, label) for label in ("2041-2042", "2039-2040", "2040-2041")]
    session.commit()
    readings = [cycles.normalize_label(r.official_label) | {"official_label": r.official_label}
                for r in rows]
    assert cycles.latest(readings)["official_label"] == "2041-2042"


def test_a_candidate_cycle_is_not_student_facing(db):
    from app.services import admissions

    session, uni = db
    claim = _claim(session, uni)
    _cycle(session, uni, claim, "2033-2034", status=META_CANDIDATE)
    session.commit()
    links = admissions.admissions_links(session, uni.id)
    graduate = [item for item in links if item["level"] == "graduate"]
    assert graduate and graduate[0]["cycle"] is None, (
        "a machine-discovered candidate must never appear as verified cycle metadata")


def test_a_verified_cycle_is_attached_to_its_level(db):
    from app.services import admissions

    session, uni = db
    claim = _claim(session, uni)
    _cycle(session, uni, claim, "2034-2035")
    session.commit()
    graduate = [i for i in admissions.admissions_links(session, uni.id) if i["level"] == "graduate"][0]
    assert graduate["cycle"]["label"] == "2034-2035"
    assert graduate["cycle"]["normalized"] == "2034-2035"


# ---------------------------------------------------------------- monitoring
def test_ssrf_guard_refuses_internal_destinations():
    for url in ("http://www.example.ac.jp/admissions",          # not https
                "https://127.0.0.1/admissions",                  # loopback
                "https://localhost/admissions",                  # loopback by name
                "https://169.254.169.254/latest/meta-data",      # link-local metadata
                "https://user:pw@www.example.ac.jp/x",           # credentials in URL
                "https://www.example.ac.jp:8443/x"):             # non-standard port
        assert monitor.is_safe_url(url) is False


def _transport(body: str, status=200, etag='"v1"'):
    def call(url, headers, max_redirects):
        return status, {"content-type": "text/html", "etag": etag}, body.encode(), url
    return call


def test_monitoring_creates_a_candidate_only_after_a_real_change(db, monkeypatch):
    session, uni = db
    monkeypatch.setattr(monitor, "is_safe_url", lambda url: True)
    url = "https://cycle-test.ac.jp/admissions"

    first = monitor.monitor_source(session, source_url=url, entity_id=uni.id,
                                   field_name="admissions_page", title="Admissions",
                                   transport=_transport("Admissions for 2030-2031 entry"))
    assert first["status"] == "registered" and first["candidate"] is None
    session.commit()

    same = monitor.monitor_source(session, source_url=url, entity_id=uni.id,
                                  field_name="admissions_page", title="Admissions",
                                  transport=_transport("Admissions for 2030-2031 entry"))
    assert same["status"] == "unchanged"

    changed = monitor.monitor_source(session, source_url=url, entity_id=uni.id,
                                     field_name="admissions_page", title="Admissions",
                                     transport=_transport("Admissions for 2031-2032 entry"))
    assert changed["changed"] is True and changed["candidate"]
    row = session.get(AdmissionCycle, changed["candidate"])
    assert row.status == META_CANDIDATE and row.normalized == "2031-2032"
    assert row.lifecycle == "UNDETERMINED", "a year label must not open an application window"


def test_monitoring_never_touches_verified_metadata(db, monkeypatch):
    session, uni = db
    monkeypatch.setattr(monitor, "is_safe_url", lambda url: True)
    claim = _claim(session, uni)
    verified = _cycle(session, uni, claim, "2029-2030")
    url = "https://cycle-test.ac.jp/guide.pdf"
    # First visit registers the document; only a subsequent real change may queue a candidate.
    monitor.monitor_source(session, source_url=url, entity_id=uni.id,
                           field_name="admissions_page_graduate", title="Guide",
                           transport=_transport("Guide for 2029-2030"))
    session.commit()
    monitor.monitor_source(session, source_url=url, entity_id=uni.id,
                           field_name="admissions_page_graduate", title="Guide",
                           transport=_transport("Guide for 2030-2031"))
    session.commit()
    session.refresh(verified)
    assert verified.status == META_VERIFIED and verified.official_label == "2029-2030"
    assert session.query(AdmissionCycle).filter(AdmissionCycle.entity_id == uni.id,
                                                AdmissionCycle.status == META_CANDIDATE).count() == 1


def test_a_job_holds_a_lease_and_resumes_after_a_restart(db, monkeypatch):
    session, uni = db
    monkeypatch.setattr(monitor, "is_safe_url", lambda url: True)
    sources = [{"url": f"https://cycle-test.ac.jp/s{i}", "entity_id": uni.id,
                "field_name": "admissions_page", "title": "Admissions"} for i in range(3)]

    first = monitor.run_monitor(session, sources=sources, limit=2,
                                transport=_transport("Admissions 2036-2037"))
    session.commit()
    assert first["checked"] == 2 and first["remaining"] == 1 and first["status"] == "QUEUED"

    # Simulate a restart mid-run: the job is still RUNNING with a live lease.
    from app.models.cycle import MonitorJob

    job = session.get(MonitorJob, first["job_id"])
    job.status, job.lease_until = "RUNNING", datetime.utcnow() + timedelta(minutes=5)
    session.commit()
    assert monitor.run_monitor(session, sources=sources, transport=_transport("x"))["status"] == "already_running"

    # An expired lease makes the same job resumable from its cursor.
    job.lease_until = datetime.utcnow() - timedelta(minutes=1)
    session.commit()
    resumed = monitor.run_monitor(session, sources=sources, limit=5,
                                  transport=_transport("Admissions 2036-2037"))
    assert resumed["status"] == "DONE" and resumed["checked"] == 1


# ------------------------------------------------------------ extraction detail (Campaign 23)
@pytest.mark.parametrize("label", [
    "2026-2027", "2027", "Fall 2027", "Spring 2028", "September 2027 intake",
    "2027 admission round 2", "2027/2028 academic year", "2035-2036", "2050-2051", "2099",
])
def test_any_published_cycle_format_is_recognised(label):
    """Formats are read on their own terms; nothing here knows which year it is."""
    reading = cycles.normalize_label(label)
    assert reading["normalized"], label


def test_an_institution_specific_label_is_preserved_but_not_forced_into_a_year():
    reading = cycles.normalize_label("Autumn Term, First Round (Institution Calendar)")
    assert reading["normalized"] is None
    extracted = cycles.extract_cycle(
        "Admissions cycle: Autumn Term, First Round (Institution Calendar)")
    assert extracted["official_label"] == "Autumn Term, First Round (Institution Calendar)", (
        "the official wording is preserved verbatim")
    assert extracted["normalized"] is None and extracted["format"] == "UNRECOGNISED"
    # Without an explicit label there is nothing to preserve, and nothing is guessed.
    assert cycles.extract_cycle("Admissions guide - Autumn Term, First Round") is None


def test_contradictory_years_are_flagged_instead_of_one_being_chosen():
    reading = cycles.extract_cycle("Admissions guides 2027-2028 and 2028-2029")
    assert reading["conflict"] is True
    assert reading["normalized"] is None and reading["format"] == "CONFLICT"
    assert reading["alternatives"] == ["2028-2029"]


def test_a_bare_year_without_admissions_wording_is_not_a_cycle():
    assert cycles.extract_cycle("About the university. Established 1954. Updated 2026.") is None


def test_html_title_and_headings_outrank_body_text():
    headline, body = cycles.html_bands(
        "<html><head><title>2027-2028 Admissions Guide</title></head>"
        "<body><h1>2027-2028 Admissions Guide</h1><p>An earlier 2026-2027 edition is archived.</p>"
        "</body></html>")
    reading = cycles.extract_cycle(headline, body)
    assert reading["official_label"] == "2027-2028" and reading["conflict"] is False


def test_an_application_window_is_read_only_from_stated_dates():
    window = cycles.application_window("Application period: 1 November 2031 - 15 January 2032.")
    assert (window["application_opens"], window["application_closes"]) == (
        date(2031, 11, 1), date(2032, 1, 15))
    assert cycles.application_window("2027-2028 academic year")["application_closes"] is None
    assert cycles.application_window("Deadline for applications: 15 January 2032")["application_closes"] \
        == date(2032, 1, 15)


def test_a_publication_year_is_never_taken_as_the_admission_cycle():
    headline, body = cycles.html_bands(
        "<title>Published November 2026</title><p>Admissions guide, 2027 entry.</p>")
    reading = cycles.extract_cycle(headline, body)
    assert reading["normalized"] == "2027", "the publication year must not become the cycle"


def test_lifecycle_is_derived_from_dates_not_from_the_label():
    today = date(2032, 3, 1)
    assert cycles.lifecycle_from_dates(date(2032, 1, 1), date(2032, 6, 1), today=today) == "OPEN"
    assert cycles.lifecycle_from_dates(None, None, today=today) == "UNDETERMINED"
    assert cycles.lifecycle_from_dates(None, None, today=today, explicitly_historical=True) == "HISTORICAL"


def test_the_newest_cycle_is_found_by_structure_across_far_future_years():
    readings = [cycles.normalize_label(label) | {"official_label": label}
                for label in ("2098-2099", "2099-2100", "Fall 2100", "2099")]
    assert cycles.latest(readings)["official_label"] == "2100-FALL" or \
        cycles.latest(readings)["official_label"] == "Fall 2100"


# ------------------------------------------------------------ data model detail (Campaign 23)
def test_every_supported_format_coexists_for_one_institution(db):
    session, uni = db
    claim = _claim(session, uni)
    labels = ("2025-2026", "2026-2027", "2027-2028", "2028-2029", "Fall 2027", "Spring 2028",
              "2027 admission round 1", "2027 admission round 2")
    for label in labels:
        _cycle(session, uni, claim, label)
    session.commit()
    stored = [row.official_label for row in session.query(AdmissionCycle)
              .filter(AdmissionCycle.entity_id == uni.id)]
    assert sorted(stored) == sorted(labels), "eight cycles of different formats must all be stored"


def test_a_shared_masters_doctoral_guide_is_one_cycle_row_not_two(db):
    session, uni = db
    claim = _claim(session, uni)          # one claim, field_name admissions_page_graduate
    _cycle(session, uni, claim, "2027")
    session.commit()
    rows = session.query(AdmissionCycle).filter(AdmissionCycle.verification_id == claim.id).all()
    assert len(rows) == 1, "a shared guide is one source and therefore one cycle"


def test_a_stored_open_without_dates_is_not_presented_as_open(db):
    from app.services import admissions

    session, uni = db
    claim = _claim(session, uni)
    row = _cycle(session, uni, claim, "2027-2028")
    row.lifecycle = "OPEN"                 # stale flag from an older run
    session.commit()
    assert admissions.resolve_lifecycle(row) == "UNDETERMINED"


def test_application_dates_are_presented_by_lifecycle_and_not_by_year(db):
    from app.services import admissions

    session, uni = db
    claim = _claim(session, uni)
    row = _cycle(session, uni, claim, "2027-2028")
    row.application_opens, row.application_closes = date(2027, 11, 1), date(2028, 1, 15)
    session.commit()
    assert admissions.resolve_lifecycle(row, today=date(2027, 12, 1)) == "OPEN"
    assert admissions.resolve_lifecycle(row, today=date(2028, 2, 1)) == "CLOSED"
    assert admissions.resolve_lifecycle(row, today=date(2027, 1, 1)) == "UPCOMING"


def test_a_historical_guide_stays_retrievable_but_is_labelled(db):
    from app.services import admissions

    session, uni = db
    claim = _claim(session, uni)
    old = _cycle(session, uni, claim, "2025-2026")
    old.lifecycle = "HISTORICAL"
    new = _cycle(session, uni, claim, "2026-2027")
    session.commit()
    cycles_payload = admissions.institution_cycles(session, uni.id)
    assert [c["label"] for c in cycles_payload] == ["2026-2027", "2025-2026"]
    assert cycles_payload[1]["lifecycle"] == "HISTORICAL"
    assert new.status == META_VERIFIED


def test_a_cycle_from_a_far_future_year_needs_no_code_change(db):
    """The point of the model: an institution publishing in 2099 is stored like any other year."""
    from app.services import admissions

    session, uni = db
    claim = _claim(session, uni)
    _cycle(session, uni, claim, "2099-2100")
    session.commit()
    payload = admissions.institution_cycles(session, uni.id)
    assert payload[0]["label"] == "2099-2100" and payload[0]["start_year"] == 2099
    graduate = [i for i in admissions.admissions_links(session, uni.id) if i["level"] == "graduate"][0]
    assert graduate["cycle"]["label"] == "2099-2100"


# ------------------------------------------------------------ indexing (Campaign 23)
def test_the_index_carries_verified_cycles_and_never_a_candidate(db):
    """Rebuilding the corpus must include an approved cycle and exclude an unapproved one."""
    from app.models.crm import KnowledgeChunk
    from app.services import retrieval
    from sqlalchemy import select

    session, uni = db
    # Indexing reads every university, so the fixture must be published with a usable record.
    uni.source_type = "TIER_1_OFFICIAL_UNIVERSITY"
    claim = _claim(session, uni)
    _cycle(session, uni, claim, "2027-2028")
    _cycle(session, uni, claim, "2031-2032", status=META_CANDIDATE)
    session.commit()

    try:
        counts = retrieval.rebuild_index(session, embed=False)
        chunk = session.scalars(
            select(KnowledgeChunk).where(KnowledgeChunk.entity_id == uni.id,
                                         KnowledgeChunk.entity_type == "university")).one()
        assert "2027-2028" in chunk.content
        assert "2031-2032" not in chunk.content, (
            "a machine-discovered candidate must never become corpus text")
        assert counts["admissions_cycles_indexed"] >= 1
    finally:
        # Leave a coherent corpus behind for the rest of the session, as the other index tests do.
        session.query(KnowledgeChunk).delete()
        session.commit()
        retrieval.rebuild_index(session, embed=False)
