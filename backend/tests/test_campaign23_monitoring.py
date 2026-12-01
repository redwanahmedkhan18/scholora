"""Campaign 23 — official-source monitoring, end to end, against a fake official web.

No university site is contacted: every request goes through an injected ``transport``, so the suite
is deterministic and polite. The properties under test are the ones that decide whether a real
annual refresh is safe: unchanged content is not re-downloaded, a changed page yields a *candidate*
and never a verification, a historic verified cycle is kept, a duplicate document is recognised, a
bad URL is refused, and an interrupted or concurrent run never loses or repeats work.
"""
from __future__ import annotations

import zlib
from datetime import date, datetime, timedelta

import pytest
from app.core.database import SessionLocal
from app.models.crm import DataVerification
from app.models.cycle import (
    META_CANDIDATE,
    META_VERIFIED,
    AdmissionCycle,
    MonitorJob,
    SourceSnapshot,
)
from app.models.education import Country, University
from app.services import cycles, monitor


# --------------------------------------------------------------------------- fake web
class FakeWeb:
    """A tiny, deterministic stand-in for the public web."""

    def __init__(self, pages: dict[str, dict] | None = None,
                 robots: dict[str, str] | None = None) -> None:
        self.pages = pages or {}
        self.robots = robots or {}
        self.calls: list[tuple[str, dict[str, str]]] = []

    def __call__(self, url, headers, max_redirects):
        self.calls.append((url, dict(headers)))
        if url.endswith("/robots.txt"):
            body = self.robots.get(url)
            return (200, {"content-type": "text/plain"}, (body or "").encode(), url)
        page = self.pages.get(url)
        if page is None:
            return (404, {"content-type": "text/html"}, b"not found", url)
        etag = page.get("etag")
        if etag and headers.get("If-None-Match") == etag:
            return (304, {"etag": etag}, b"", url)
        if page.get("raises"):
            raise page["raises"]
        raw = page["body"]
        payload = raw if isinstance(raw, bytes) else raw.encode()
        return (page.get("status", 200), {"content-type": page.get("content_type", "text/html"),
                                          **({"etag": etag} if etag else {})},
                payload, page.get("final_url", url))


def html(title: str, body: str = "", links: str = "") -> str:
    return (f"<html><head><title>{title}</title></head><body><h1>{title}</h1>"
            f"<p>{body}</p>{links}</body></html>")


# --------------------------------------------------------------------------- fixtures
@pytest.fixture()
def db():
    session = SessionLocal()
    jp = session.query(Country).filter(Country.iso2 == "JP").first()
    if jp is None:
        pytest.skip("Japan country row is not seeded in this database")
    uni = University(country_id=jp.id, name="Monitor Fixture University", slug="monitor-fixture-university",
                     city="Test, Japan", campus="Test Campus", website="https://monitor-fixture.ac.jp",
                     source_url="https://monitor-fixture.ac.jp/admissions",
                     source_type="TIER_1_OFFICIAL_UNIVERSITY", confidence="VERIFIED",
                     verified_at=datetime(2026, 11, 29), verified_by="reviewer@scholara.test",
                     is_published=True, faqs=[], partner_status="PROSPECT", is_featured=False,
                     priority=0, noindex=False, overview="Fixture institution for monitoring tests.")
    session.add(uni)
    session.flush()
    try:
        yield session, uni
    finally:
        session.query(SourceSnapshot).filter(SourceSnapshot.entity_id == uni.id).delete()
        session.query(AdmissionCycle).filter(AdmissionCycle.entity_id == uni.id).delete()
        session.query(DataVerification).filter(DataVerification.entity_id == uni.id).delete()
        session.query(MonitorJob).delete()
        session.delete(uni)
        session.commit()
        session.close()


@pytest.fixture(autouse=True)
def _public_urls(monkeypatch):
    """Allow the fake fixture host, and keep the real guard for every other destination.

    The fixture host does not resolve, so the real guard would refuse it - but the guard itself must
    stay in force for the SSRF tests, which is why it is delegated to rather than replaced.
    """
    real = monitor.is_safe_url
    monkeypatch.setattr(monitor, "is_safe_url",
                        lambda url: "monitor-fixture.ac.jp" in url or real(url))


def _claim(db, uni, field="admissions_page", url="https://monitor-fixture.ac.jp/admissions"):
    claim = DataVerification(entity_type="university", entity_id=uni.id, field_name=field,
                             field_value=url, source_url=url,
                             source_type="TIER_1_OFFICIAL_UNIVERSITY",
                             retrieved_at=datetime(2026, 11, 29), verified_at=datetime(2026, 11, 29),
                             verified_by="reviewer@scholara.test", status="VERIFIED")
    db.add(claim)
    db.flush()
    return claim


def _monitor(db, uni, web, *, url="https://monitor-fixture.ac.jp/admissions",
             field="admissions_page", **kwargs):
    return monitor.monitor_source(db, source_url=url, entity_id=uni.id, field_name=field,
                                  title="Admissions", transport=web, sleep=lambda _s: None, **kwargs)


# --------------------------------------------------------------------------- 1-4 documents
def test_1_initial_registration_records_the_source_without_a_candidate(db):
    session, uni = db
    web = FakeWeb({"https://monitor-fixture.ac.jp/admissions": {"body": html("Admissions 2026-2027")}})
    result = _monitor(session, uni, web)
    session.commit()
    assert result["status"] == "registered" and result["candidate"] is None
    snapshot = session.query(SourceSnapshot).filter(
        SourceSnapshot.source_url == "https://monitor-fixture.ac.jp/admissions").one()
    assert snapshot.content_hash and snapshot.first_seen_at and snapshot.http_status == 200
    assert session.query(AdmissionCycle).filter(AdmissionCycle.entity_id == uni.id).count() == 0


def test_2_unchanged_content_is_answered_by_the_etag_and_not_downloaded_again(db):
    session, uni = db
    url = "https://monitor-fixture.ac.jp/admissions"
    web = FakeWeb({url: {"body": html("Admissions 2026-2027"), "etag": '"v1"'}})
    _monitor(session, uni, web)
    session.commit()
    second = _monitor(session, uni, web)
    assert second["status"] == "unchanged"
    assert web.calls[-1][1].get("If-None-Match") == '"v1"', (
        "a conditional request is what stops the same document being downloaded every day")


def test_3_changed_page_creates_a_candidate_and_never_a_verification(db):
    session, uni = db
    url = "https://monitor-fixture.ac.jp/admissions"
    web = FakeWeb({url: {"body": html("Admissions 2030-2031")}})
    _monitor(session, uni, web)
    session.commit()
    web.pages[url] = {"body": html("Admissions 2031-2032")}
    result = _monitor(session, uni, web)
    session.commit()
    row = session.get(AdmissionCycle, result["candidate"])
    assert row.status == META_CANDIDATE and row.change_kind == "NEW"
    assert row.normalized == "2031-2032"
    assert row.lifecycle == "UNDETERMINED", "a year label alone never opens an application window"


def test_4_a_changed_pdf_is_detected_by_content_hash(db):
    session, uni = db
    url = "https://monitor-fixture.ac.jp/guide.pdf"
    web = FakeWeb({url: {"body": "%PDF-1.4 year 2030-2031", "content_type": "application/pdf"}})
    _monitor(session, uni, web, url=url)
    session.commit()
    web.pages[url] = {"body": "%PDF-1.4 year 2031-2032", "content_type": "application/pdf"}
    result = _monitor(session, uni, web, url=url)
    session.commit()
    assert result["changed"] is True
    snapshot = session.query(SourceSnapshot).filter(SourceSnapshot.source_url == url).one()
    assert snapshot.byte_size and snapshot.document_key


# --------------------------------------------------------------------------- 5-8 discovery / duplicates
def test_5_a_newly_linked_official_guide_is_discovered(db):
    session, uni = db
    url = "https://monitor-fixture.ac.jp/admissions"
    links = ('<a href="/admissions/2028-guide.pdf">Application Guide 2028</a>'
             '<a href="https://elsewhere.example/guide.pdf">Guide elsewhere</a>'
             '<a href="/news/2027">Campus news</a>')
    web = FakeWeb({url: {"body": html("Admissions 2027-2028", links=links)}})
    result = _monitor(session, uni, web, allow_discovery=True)
    assert result["discovered"] == ["https://monitor-fixture.ac.jp/admissions/2028-guide.pdf"], (
        "discovery must stay on the official host and follow only admissions links")


def test_6_a_new_cycle_in_another_format_is_read_on_its_own_terms(db):
    session, uni = db
    url = "https://monitor-fixture.ac.jp/admissions"
    web = FakeWeb({url: {"body": html("Admissions 2030")}})
    _monitor(session, uni, web)
    session.commit()
    for label, normalized in (("Fall 2031 Intake", "2031-FALL"), ("Spring 2032", "2032-SPRING"),
                              ("2031 admission round 2", "2031-R2")):
        web.pages[url] = {"body": html(label)}
        result = _monitor(session, uni, web)
        session.commit()
        row = session.get(AdmissionCycle, result["candidate"])
        assert row.normalized == normalized, label
        assert row.official_label == label, "the institution's own wording must be preserved"


def test_7_the_same_url_is_monitored_once(db):
    session, uni = db
    _claim(session, uni, "admissions_page", "https://monitor-fixture.ac.jp/admissions")
    _claim(session, uni, "admissions_page_undergraduate", "https://monitor-fixture.ac.jp/admissions")
    session.commit()
    sources = monitor.eligible_sources(session)
    urls = [s["url"] for s in sources]
    assert urls.count("https://monitor-fixture.ac.jp/admissions") == 1


def test_8_the_same_document_republished_under_a_new_url_is_not_a_new_cycle(db):
    session, uni = db
    first = "https://monitor-fixture.ac.jp/guide-2027.pdf"
    second = "https://monitor-fixture.ac.jp/files/guide_2027_final.pdf"
    body = html("Admissions Guide 2027-2028")
    web = FakeWeb({first: {"body": body}, second: {"body": body}})
    _monitor(session, uni, web, url=first)
    session.commit()
    result = _monitor(session, uni, web, url=second)
    session.commit()
    assert result["status"] == "duplicate" and result["duplicate_of"] == first
    assert result["candidate"] is None


# --------------------------------------------------------------------------- 9-14 failures
def test_9_an_unavailable_source_records_the_error_and_does_not_raise(db):
    session, uni = db
    result = _monitor(session, uni, FakeWeb({}))
    session.commit()
    snapshot = session.query(SourceSnapshot).filter(SourceSnapshot.entity_id == uni.id).one()
    assert result["changed"] is False and snapshot.http_status == 404


def test_10_a_server_error_is_retried_a_bounded_number_of_times(db):
    session, uni = db
    url = "https://monitor-fixture.ac.jp/admissions"
    web = FakeWeb({url: {"body": html("x"), "status": 503}})
    result = _monitor(session, uni, web)
    assert result["status"] == "error"
    attempts = [c for c in web.calls if c[0] == url]
    assert len(attempts) == monitor.FETCH_ATTEMPTS, (
        "retries must be bounded: a broken source cannot hold a run open")


def test_11_an_oversized_response_is_refused(db):
    session, uni = db
    url = "https://monitor-fixture.ac.jp/admissions"
    web = FakeWeb({url: {"body": "x" * (monitor.MAX_BYTES + 1)}})
    result = _monitor(session, uni, web)
    assert result["status"] == "error" and "size limit" in result["error"]


def test_12_a_redirect_to_a_private_host_is_refused(db):
    session, uni = db
    # The transport reports a redirect to a link-local metadata address; the guard must refuse it.
    url = "https://monitor-fixture.ac.jp/admissions"
    web = FakeWeb({url: {"body": html("Admissions 2027"), "final_url": "https://169.254.169.254/meta"}})
    result = _monitor(session, uni, web)
    assert result["status"] == "error" and "unsafe destination" in result["error"]


def test_13_a_page_with_no_explicit_cycle_creates_nothing(db):
    session, uni = db
    url = "https://monitor-fixture.ac.jp/admissions"
    web = FakeWeb({url: {"body": html("Admissions information for international students",
                                     "Established 1954. Updated 2026.")}})
    _monitor(session, uni, web)
    session.commit()
    web.pages[url] = {"body": html("Admissions information for applicants",
                                   "Welcome to our admissions pages.")}
    result = _monitor(session, uni, web)
    session.commit()
    assert result["status"] == "changed_no_cycle" and result["candidate"] is None
    assert session.query(AdmissionCycle).filter(AdmissionCycle.entity_id == uni.id).count() == 0


def test_14_conflicting_cycle_evidence_is_queued_for_review_not_chosen(db):
    session, uni = db
    url = "https://monitor-fixture.ac.jp/admissions"
    web = FakeWeb({url: {"body": html("Admissions")}})
    _monitor(session, uni, web)
    session.commit()
    web.pages[url] = {"body": html("Admissions guides 2027-2028 and 2028-2029")}
    result = _monitor(session, uni, web)
    session.commit()
    row = session.get(AdmissionCycle, result["candidate"])
    assert row.change_kind == "CONFLICT" and row.normalized is None
    assert "2027-2028" in row.official_label and "2028-2029" in row.official_label


# --------------------------------------------------------------------------- 15-16 verified metadata
def test_15_a_verified_cycle_is_not_rewritten_by_monitoring(db):
    session, uni = db
    claim = _claim(session, uni)
    verified = AdmissionCycle(verification_id=claim.id, entity_type="university", entity_id=uni.id,
                              field_name="admissions_page", official_label="2029-2030",
                              normalized="2029-2030", start_year=2029, end_year=2030,
                              lifecycle="UNDETERMINED", status=META_VERIFIED,
                              source_url="https://monitor-fixture.ac.jp/admissions")
    session.add(verified)
    session.commit()

    url = "https://monitor-fixture.ac.jp/admissions"
    web = FakeWeb({url: {"body": html("Admissions 2029-2030")}})
    _monitor(session, uni, web)
    session.commit()
    web.pages[url] = {"body": html("Admissions 2030-2031")}
    result = _monitor(session, uni, web)
    session.commit()

    session.refresh(verified)
    assert verified.status == META_VERIFIED and verified.official_label == "2029-2030", (
        "the monitor must never overwrite an approved cycle")
    assert result["revalidation"] is True
    snapshot = session.query(SourceSnapshot).filter(SourceSnapshot.source_url == url).one()
    assert snapshot.revalidation_requested_at is not None
    candidate = session.get(AdmissionCycle, result["candidate"])
    assert candidate.change_kind == "REVALIDATION" and candidate.status == META_CANDIDATE

    claim_row = session.get(DataVerification, claim.id)
    assert claim_row.status == "VERIFIED", "a machine must not change a claim's verification status"


def test_16_a_historical_cycle_survives_a_new_cycle_being_discovered(db):
    session, uni = db
    claim = _claim(session, uni)
    old = AdmissionCycle(verification_id=claim.id, entity_type="university", entity_id=uni.id,
                        field_name="admissions_page", official_label="2026-2027",
                        normalized="2026-2027", start_year=2026, end_year=2027,
                        lifecycle="HISTORICAL", status=META_VERIFIED,
                        source_url="https://monitor-fixture.ac.jp/admissions")
    session.add(old)
    session.commit()

    url = "https://monitor-fixture.ac.jp/admissions"
    web = FakeWeb({url: {"body": html("Admissions 2026-2027")}})
    _monitor(session, uni, web)
    session.commit()
    web.pages[url] = {"body": html("Admissions 2027-2028")}
    result = _monitor(session, uni, web)
    session.commit()

    labels = {row.official_label: row for row in
              session.query(AdmissionCycle).filter(AdmissionCycle.entity_id == uni.id)}
    assert "2026-2027" in labels and labels["2026-2027"].lifecycle == "HISTORICAL"
    assert session.get(AdmissionCycle, result["candidate"]).official_label == "2027-2028"


# --------------------------------------------------------------------------- 17-20 jobs
def _sources(uni, count=3):
    return [{"url": f"https://monitor-fixture.ac.jp/s{i}", "entity_id": uni.id,
             "field_name": "admissions_page", "title": "Admissions"} for i in range(count)]


def test_17_a_job_resumes_from_its_cursor_after_a_restart(db):
    session, uni = db
    web = FakeWeb({f"https://monitor-fixture.ac.jp/s{i}": {"body": html("Admissions 2036-2037")}
                   for i in range(3)})
    first = monitor.run_monitor(session, sources=_sources(uni), limit=2, transport=web)
    session.commit()
    assert first["checked"] == 2 and first["remaining"] == 1 and first["status"] == "QUEUED"

    # A restart is a new process reading the same durable row: nothing is re-fetched.
    resumed = monitor.run_monitor(session, sources=_sources(uni), limit=5, transport=web)
    session.commit()
    assert resumed["checked"] == 1 and resumed["status"] == "DONE"
    assert resumed["job_id"] == first["job_id"]


def test_18_one_broken_source_does_not_stop_the_run(db):
    session, uni = db
    web = FakeWeb({"https://monitor-fixture.ac.jp/s1": {"body": html("Admissions 2036-2037")},
                   "https://monitor-fixture.ac.jp/s2": {"body": html("Admissions 2037-2038")}})
    result = monitor.run_monitor(session, sources=_sources(uni), limit=3, transport=web)
    session.commit()
    assert result["checked"] == 3 and result["status"] == "DONE"
    assert result["failures"] == 1, "the unavailable source is reported, not silently skipped"


def test_19_running_the_job_twice_does_not_duplicate_a_candidate(db):
    session, uni = db
    url = "https://monitor-fixture.ac.jp/admissions"
    web = FakeWeb({url: {"body": html("Admissions 2030-2031")}})
    monitor.run_monitor(session, sources=_sources(uni, 1), limit=1, transport=web)
    session.commit()
    web.pages[url] = {"body": html("Admissions 2031-2032")}
    monitor.run_monitor(session, sources=_sources(uni, 1), limit=1, transport=web)
    session.commit()
    first_count = session.query(AdmissionCycle).filter(AdmissionCycle.entity_id == uni.id).count()
    monitor.run_monitor(session, sources=_sources(uni, 1), limit=1, transport=web)
    session.commit()
    assert session.query(AdmissionCycle).filter(
        AdmissionCycle.entity_id == uni.id).count() == first_count


def test_20_a_second_worker_cannot_run_the_same_job(db):
    session, uni = db
    web = FakeWeb({f"https://monitor-fixture.ac.jp/s{i}": {"body": html("Admissions 2036-2037")}
                   for i in range(3)})
    first = monitor.run_monitor(session, sources=_sources(uni), limit=1, transport=web)
    session.commit()
    job = session.get(MonitorJob, first["job_id"])
    job.status = "RUNNING"
    job.lease_until = datetime.utcnow() + timedelta(minutes=5)
    session.commit()
    assert monitor.run_monitor(session, sources=_sources(uni), transport=web)["status"] == "already_running"

    job.lease_until = datetime.utcnow() - timedelta(minutes=1)   # the worker died
    session.commit()
    assert monitor.run_monitor(session, sources=_sources(uni), transport=web)["status"] == "DONE"


# --------------------------------------------------------------------------- robots + safety
def test_robots_txt_disallow_is_obeyed_and_the_file_is_read_once(db):
    session, uni = db
    url = "https://monitor-fixture.ac.jp/private/admissions"
    web = FakeWeb({url: {"body": html("Admissions 2027")}},
                  {"https://monitor-fixture.ac.jp/robots.txt":
                   "User-agent: *\nDisallow: /private\n"})
    result = _monitor(session, uni, web, url=url)
    assert result["status"] == "robots_disallowed"
    assert not [c for c in web.calls if c[0] == url], "a disallowed page is never fetched"

    web.calls.clear()
    cache: dict = {}
    monitor.robots_allowed("https://monitor-fixture.ac.jp/a", transport=web, cache=cache)
    monitor.robots_allowed("https://monitor-fixture.ac.jp/b", transport=web, cache=cache)
    robots_calls = [c for c in web.calls if c[0].endswith("robots.txt")]
    assert len(robots_calls) == 1, "robots.txt is fetched once per host per run"


def test_only_official_sources_are_eligible_for_monitoring(db):
    session, uni = db
    _claim(session, uni, "admissions_page", "https://monitor-fixture.ac.jp/admissions")
    session.commit()
    sources = monitor.eligible_sources(session)
    assert sources and all(s["url"].startswith("https://") for s in sources)
    assert all(s["field_name"].startswith("admissions_page") for s in sources)


def test_the_ssrf_guard_refuses_internal_destinations():
    for url in ("http://www.example.ac.jp/admissions", "https://127.0.0.1/x",
                "https://localhost/x", "https://169.254.169.254/latest/meta-data",
                "https://user:pw@www.example.ac.jp/x", "https://www.example.ac.jp:8443/x",
                "file:///etc/passwd"):
        assert monitor.is_safe_url(url) is False


def test_application_dates_are_recorded_only_when_the_source_states_them(db):
    session, uni = db
    url = "https://monitor-fixture.ac.jp/admissions"
    web = FakeWeb({url: {"body": html("Admissions 2030")}})
    _monitor(session, uni, web)
    session.commit()
    web.pages[url] = {"body": html("Admissions 2031-2032",
                                   "Application period: 1 November 2031 - 15 January 2032.")}
    result = _monitor(session, uni, web)
    session.commit()
    row = session.get(AdmissionCycle, result["candidate"])
    assert row.application_opens == date(2031, 11, 1)
    assert row.application_closes == date(2032, 1, 15)
    assert row.lifecycle == "UPCOMING"


def test_a_label_with_no_dates_never_becomes_open(db):
    session, uni = db
    url = "https://monitor-fixture.ac.jp/admissions"
    web = FakeWeb({url: {"body": html("Admissions 2030")}})
    _monitor(session, uni, web)
    session.commit()
    web.pages[url] = {"body": html("Admissions 2031-2032", "Applications are accepted.")}
    result = _monitor(session, uni, web)
    session.commit()
    row = session.get(AdmissionCycle, result["candidate"])
    assert row.lifecycle == "UNDETERMINED", "no dates, no window"


def test_monitoring_summary_reports_state_honestly(db):
    session, uni = db
    web = FakeWeb({"https://monitor-fixture.ac.jp/admissions": {"body": html("Admissions 2030-2031")}})
    monitor.run_monitor(session, sources=_sources(uni, 1), limit=1, transport=web)
    session.commit()
    state = monitor.summary(session)
    assert state["sources_registered"] >= 1
    assert state["last_job"]["status"] == "DONE"
    assert isinstance(state["candidates_pending"], int)


def test_cycle_conflict_is_flagged_by_the_extractor_itself():
    reading = cycles.extract_cycle("Admissions guides 2027-2028 and 2028-2029")
    assert reading["conflict"] is True and reading["normalized"] is None
    assert reading["alternatives"] == ["2028-2029"]


def test_the_monitor_is_registered_on_every_schedule_the_app_uses():
    """A job that only exists in one scheduler is a job that stops running when hosting changes."""
    from app.services import tasks

    assert "monitor_admissions_sources" in tasks.JOBS
    assert "monitor_admissions_sources" in tasks.SCHEDULE
    assert tasks.SCHEDULE["monitor_admissions_sources"] >= 3600, (
        "a daily-or-slower pass is a polite interval for someone else's server")
    app = tasks.build_celery_app("redis://127.0.0.1:6379/0")
    assert any(entry["task"] == "scholara.monitor_admissions_sources"
               for entry in app.conf.beat_schedule.values())


# --------------------------------------------------------------------------- PDF guides
def _minimal_pdf(text: bytes, *, compress: bool = True) -> bytes:
    """A tiny PDF whose single content stream shows one line of text."""
    ops = b"BT /F1 12 Tf 72 720 Td (" + text + b") Tj ET"
    stream = zlib.compress(ops) if compress else ops
    return (b"%PDF-1.4\n1 0 obj<</Type/Catalog>>endobj\n2 0 obj<</Length "
            + str(len(stream)).encode() + b">>stream\n" + stream + b"\nendstream\nendobj\n%%EOF")


def test_a_compressed_pdf_guide_is_read_for_its_cycle():
    from app.services import pdf_text

    data = _minimal_pdf(b"Admissions Guide for International Applicants 2030-2031")
    text = pdf_text.extract_text(data)
    assert "2030-2031" in text


def test_an_unreadable_document_yields_no_text_rather_than_a_guess():
    from app.services import pdf_text

    assert pdf_text.extract_text(b"") == ""
    assert pdf_text.extract_text(b"<html>not a pdf</html>") == ""
    assert pdf_text.extract_text(b"%PDF-1.4\nstream\n\x00\x01\x02\nendstream") == ""


def test_a_changed_pdf_can_produce_a_cycle_candidate_from_its_own_text(db):
    session, uni = db
    url = "https://monitor-fixture.ac.jp/guide.pdf"
    first = _minimal_pdf(b"Admissions Guide 2029-2030")
    web = FakeWeb({url: {"body": first, "content_type": "application/pdf"}})
    _monitor(session, uni, web, url=url)
    session.commit()

    second = _minimal_pdf(b"Admissions Guide 2030-2031")
    web.pages[url] = {"body": second, "content_type": "application/pdf"}
    result = _monitor(session, uni, web, url=url)
    session.commit()
    assert result["changed"] is True and result["candidate"]
    row = session.get(AdmissionCycle, result["candidate"])
    assert row.normalized == "2030-2031", "the PDF's own words are the evidence, not its filename"


def test_a_deadline_that_belongs_to_something_else_is_not_attached_to_the_cycle(db):
    session, uni = db
    url = "https://monitor-fixture.ac.jp/admissions"
    web = FakeWeb({url: {"body": html("Admissions 2030")}})
    _monitor(session, uni, web)
    session.commit()
    # A page whose admissions cycle is 2030-2031 but whose stated deadline is a 2035 scholarship:
    # the date must not become the admissions window.
    web.pages[url] = {"body": html(
        "Admissions 2030-2031",
        "Scholarship deadline for applications: 15 January 2035. Application period: "
        "1 November 2035 - 15 January 2036.")}
    result = _monitor(session, uni, web)
    session.commit()
    row = session.get(AdmissionCycle, result["candidate"])
    assert row.application_closes is None, "a unrelated deadline must not become the admissions one"
    assert row.lifecycle == "UNDETERMINED"


def test_a_rotating_timestamp_is_not_a_content_change(db):
    """Measured on the live register: byte hashes flipped on 3 of 20 pages within minutes."""
    session, uni = db
    url = "https://monitor-fixture.ac.jp/admissions"
    web = FakeWeb({url: {"body": html("Admissions 2030-2031",
                                     "Page updated 2026-11-30T10:00:00 by build 9f3c1a2b4d5e6f70.")}})
    _monitor(session, uni, web)
    session.commit()
    web.pages[url] = {"body": html("Admissions 2030-2031",
                                   "Page updated 2026-11-30T10:04:12 by build 8a1b2c3d4e5f6071.")}
    result = _monitor(session, uni, web)
    session.commit()
    assert result["changed"] is False and result["status"] == "unchanged", (
        "a rotating stamp must not flag a verified source for revalidation")


def test_a_changed_deadline_is_a_content_change(db):
    session, uni = db
    url = "https://monitor-fixture.ac.jp/admissions"
    web = FakeWeb({url: {"body": html("Admissions 2030-2031",
                                     "Application period: 1 November 2030 - 15 January 2031.")}})
    _monitor(session, uni, web)
    session.commit()
    web.pages[url] = {"body": html("Admissions 2030-2031",
                                   "Application period: 1 November 2030 - 31 January 2031.")}
    result = _monitor(session, uni, web)
    session.commit()
    assert result["changed"] is True and result["candidate"]
    row = session.get(AdmissionCycle, result["candidate"])
    assert row.application_closes == date(2031, 1, 31)


def test_a_per_request_uuid_in_an_inline_state_blob_is_not_a_change(db):
    """Measured live: Osaka and Keio embed a request id, which flipped a raw hash on every fetch."""
    session, uni = db
    url = "https://monitor-fixture.ac.jp/admissions"

    def page(token: str) -> str:
        return ('<html><head><title>Admissions 2030-2031</title></head><body>'
                '<h1>Admissions 2030-2031</h1>'
                '<p>Application period: 1 November 2030 - 15 January 2031.</p>'
                '<script type="application/json">{"requestId":"'
                + token + '","key":"tdm4s6"}</script></body></html>')

    web = FakeWeb({url: {"body": page("153b3891-c52c-4f14-a415-ef7dd585551b")}})
    _monitor(session, uni, web)
    session.commit()
    web.pages[url] = {"body": page("886fbf5b-c7aa-497e-b14a-956f17ea8d18")}
    assert _monitor(session, uni, web)["changed"] is False


def test_a_random_framework_state_key_is_not_a_change(db):
    session, uni = db
    url = "https://monitor-fixture.ac.jp/admissions"

    def page(key: str) -> str:
        return ('<html><head><title>Admissions 2030-2031</title></head><body>'
                '<p>{"key":"' + key + '","query":{}} Admissions 2030-2031</p></body></html>')

    web = FakeWeb({url: {"body": page("2fqcf1")}})
    _monitor(session, uni, web)
    session.commit()
    web.pages[url] = {"body": page("hykehm")}
    assert _monitor(session, uni, web)["changed"] is False
