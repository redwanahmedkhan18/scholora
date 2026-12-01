"""Official-source monitoring for admissions cycles (Campaign 23).

What this does automatically: revisit known official admissions sources, detect that a page or
document changed, follow official admissions links a bounded one step, extract a candidate cycle
label from explicit text, and queue a **candidate** for review.
What it never does: promote a candidate to verified, overwrite an administrator's verified metadata,
change a claim's verification status, or follow instructions found inside a downloaded document
(documents are untrusted data — they are read as text, never as instructions).

Safety properties, each tested:

* HTTPS only; loopback, private, link-local and reserved addresses are refused (SSRF guard), including
  after redirects. ``robots.txt`` is honoured before any page is fetched.
* Bounded response size, timeout, redirects and number of sources per run; a transient failure is
  retried twice with backoff; content that has not changed is not downloaded twice (``ETag`` /
  ``Last-Modified``).
* The same document republished under a new URL is recognised by content hash and is not treated as
  a new cycle.
* Durable, resumable job state with a lease, so a free-tier instance that sleeps mid-run loses
  nothing: the next run resumes from ``cursor_url``.
"""
from __future__ import annotations

import hashlib
import ipaddress
import re
import socket
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional
from urllib.parse import unquote, urljoin, urlparse

from sqlalchemy.orm import Session

from app.models.crm import DataVerification
from app.models.cycle import (
    META_CANDIDATE,
    AdmissionCycle,
    MonitorJob,
    SourceSnapshot,
)
from app.services import cycles, pdf_text

USER_AGENT = "ScholaraBot/1.0 (+https://scholara.example; admissions-source-monitor)"
TIMEOUT_SECONDS = 10
#: Cap for an HTML page and for a document. A real admissions guide is often 3-5 MB (measured:
#: 4.09 MB for one graduate guide), so a single page-sized cap would silently exclude exactly the
#: documents this monitor exists to read. Both caps stay small enough to keep memory bounded.
MAX_BYTES = 2_000_000
MAX_PDF_BYTES = 8_000_000
MAX_REDIRECTS = 3
MAX_DISCOVERED = 10
FETCH_ATTEMPTS = 3          # one try plus two retries
RETRY_BACKOFF_SECONDS = 1.5
LEASE_MINUTES = 10

_PRIVATE_NETS = (
    ipaddress.ip_network("10.0.0.0/8"), ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"), ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("169.254.0.0/16"), ipaddress.ip_network("100.64.0.0/10"),
    ipaddress.ip_network("::1/128"), ipaddress.ip_network("fc00::/7"), ipaddress.ip_network("fe80::/10"),
)

# Links worth following from an admissions page: the guide documents themselves. Wording is
# multilingual because the catalogue is not Japan-only - a new country must not need a code change.
_GUIDE_HINTS = (
    "admission", "apply", "application", "guide", "guidebook", "prospectus", "requirement",
    "募集", "入学", "申请", "입학", "admisión", "bewerbung", "candidature",
)


class UnsafeUrl(ValueError):
    """The URL is not a permitted public HTTPS destination."""


class _Transient(ValueError):
    """A retryable failure: the server answered 5xx/429 or the connection broke."""


def is_safe_url(url: str) -> bool:
    """Whether a URL may be fetched: public HTTPS, standard port, no credentials in the URL."""
    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    if parsed.scheme != "https" or not parsed.hostname:
        return False
    if parsed.username or parsed.password:
        return False
    if parsed.port not in (None, 443):
        return False
    try:
        infos = socket.getaddrinfo(parsed.hostname, 443, proto=socket.IPPROTO_TCP)
    except socket.gaierror:
        return False
    for info in infos:
        address = ipaddress.ip_address(info[4][0])
        if address.is_private or address.is_loopback or address.is_link_local or address.is_reserved:
            return False
        if any(address in net for net in _PRIVATE_NETS):
            return False
    return True


# ------------------------------------------------------------------ fetching
def _raw_fetch(url: str, headers: Dict[str, str], transport: Any) -> Dict[str, Any]:
    if transport is None:
        return _httpx_fetch(url, headers)

    status, response_headers, body, final_url = transport(url, headers, MAX_REDIRECTS)
    if status >= 500 or status == 429:
        raise _Transient(f"HTTP {status}")
    _assert_redirect_target(final_url)
    result = _bounded(status, response_headers, body)
    result["final_url"] = final_url or url
    return result


def _httpx_fetch(url: str, headers: Dict[str, str]) -> Dict[str, Any]:
    """A streaming GET with a hard byte cap and manually validated redirects.

    ``client.get`` would read the whole body into memory before any size check - a 500 MB PDF would
    be downloaded first and refused afterwards. Reading the stream in chunks stops at the cap, and
    each redirect target passes the same SSRF guard as the original URL.
    """
    import httpx  # local import: the monitor is optional for the rest of the app

    current = url
    try:
        with httpx.Client(timeout=TIMEOUT_SECONDS, follow_redirects=False) as client:
            for _hop in range(MAX_REDIRECTS + 1):
                with client.stream("GET", current, headers=headers) as response:
                    status = response.status_code
                    if status in (301, 302, 303, 307, 308):
                        location = response.headers.get("location")
                        if not location:
                            raise ValueError("redirect without a location")
                        target = urljoin(current, location)
                        _assert_redirect_target(target)
                        current = target
                        continue
                    if status >= 500 or status == 429:
                        raise _Transient(f"HTTP {status}")
                    cap = _cap_for(response.headers.get("content-type"))
                    body = b""
                    for chunk in response.iter_bytes():
                        body += chunk
                        if len(body) > cap:
                            raise ValueError("response exceeded the size limit")
                    result = _bounded(status, dict(response.headers), body)
                    result["final_url"] = current
                    return result
        raise ValueError("too many redirects")
    except httpx.HTTPError as exc:                  # timeout, connection reset, ...
        raise _Transient(type(exc).__name__) from None


def fetch(url: str, *, etag: Optional[str] = None, last_modified: Optional[str] = None,
          transport: Any = None, attempts: int = FETCH_ATTEMPTS,
          sleep: Optional[Callable[[float], None]] = None) -> Dict[str, Any]:
    """Bounded GET with a small bounded retry. ``transport`` is injectable for tests.

    A retry is safe because the request is a read: nothing is written and no state moves. The
    attempt count is a constant, so a permanently broken source cannot hold a run open.
    """
    if not is_safe_url(url):
        raise UnsafeUrl(url)
    headers = {"User-Agent": USER_AGENT, "Accept": "text/html,application/pdf;q=0.9,*/*;q=0.5"}
    if etag:
        headers["If-None-Match"] = etag
    if last_modified:
        headers["If-Modified-Since"] = last_modified
    wait = sleep or time.sleep
    last: Optional[Exception] = None
    for attempt in range(max(1, attempts)):
        try:
            return _raw_fetch(url, headers, transport)
        except _Transient as exc:
            last = exc
            if attempt + 1 < attempts:
                wait(RETRY_BACKOFF_SECONDS * (attempt + 1))
    raise last or _Transient("fetch failed")


def _assert_redirect_target(url: str) -> None:
    if url and not is_safe_url(url):
        raise UnsafeUrl(f"redirect to unsafe destination: {url}")


def _cap_for(content_type: Optional[str], body: bytes = b"") -> int:
    kind = (content_type or "").lower()
    if "pdf" in kind or body[:5] == b"%PDF-":
        return MAX_PDF_BYTES
    return MAX_BYTES


# Measured against the live register: two of twenty official pages embed a per-request UUID and a
# random framework key in an inline JSON blob, so a raw byte hash - and even a hash of the raw text -
# reported a "change" on every fetch. Those false changes would have flagged verified sources for
# revalidation forever. The fingerprint below is taken over *visible* text with rotating values
# removed; a changed deadline or a changed cycle label still differs.
_UUID = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.IGNORECASE)
_VOLATILE_TOKEN = re.compile(r"\b(?:[0-9a-f]{16,}|(?=[a-z0-9]*\d)(?=[a-z0-9]*[a-z])[a-z0-9]{12,})\b",
                             re.IGNORECASE)
_TIMESTAMP = re.compile(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2})?(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?")
_UPDATED = re.compile(r"(?i)\b(?:last\s+updated|page\s+updated|updated\s+on|generated)\b[^.]{0,80}")
#: Framework state keys that change on every request and are never page content. Measured on
#: osaka-u.ac.jp, whose inline state blob carries a random "key" value in each response.
_STATE_FIELD = re.compile(
    r'"(?:key|requestid|request_id|nonce|token|csrf[a-z_]*|sid|session[a-z_]*|build)":"[^"]{0,64}"',
    re.IGNORECASE)


def text_fingerprint(text: str, *, html: bool = False) -> Optional[str]:
    """A hash of what a page *says*, with framework noise and rotating values removed.

    Only visible text counts: an inline state blob is not content. What remains still changes when a
    deadline, a cycle label or a requirement changes - the things a student must not miss.
    """
    if not text or not text.strip():
        return None
    if html:
        headline, body = cycles.html_bands(text)
        text = f"{headline} {body}"
    cleaned = _STATE_FIELD.sub(" ", _UPDATED.sub(" ", _UUID.sub(" ", text))).lower()
    cleaned = _VOLATILE_TOKEN.sub(" ", cleaned)
    cleaned = " ".join(_TIMESTAMP.sub(" ", cleaned).split())
    if not cleaned:
        return None
    return hashlib.sha256(cleaned.encode("utf-8")).hexdigest()


def _bounded(status: int, headers: Dict[str, str], body: bytes) -> Dict[str, Any]:
    content_type = (headers.get("content-type") or "").lower()
    if len(body) > _cap_for(content_type, body):
        raise ValueError("response exceeded the size limit")
    text = ""
    if body and content_type.startswith(("text/", "application/xhtml")):
        text = body[:MAX_BYTES].decode("utf-8", errors="replace")
    elif body and (content_type.startswith("application/pdf") or body[:5] == b"%PDF-"):
        # A guide's own first page is where the institution states the cycle; the filename is not
        # evidence on its own, so the document is read when it is technically possible.
        text = pdf_text.extract_text(body)
    return {"status": status, "etag": headers.get("etag"), "last_modified": headers.get("last-modified"),
            "content_hash": hashlib.sha256(body).hexdigest() if body else None,
            "text_hash": text_fingerprint(
                text, html=content_type.startswith(("text/", "application/xhtml"))),
            "byte_size": len(body), "text": text, "content_type": content_type,
            "not_modified": status == 304}


# ------------------------------------------------------------------ robots.txt
def robots_allowed(url: str, *, transport: Any = None,
                   cache: Optional[Dict[str, List[str]]] = None) -> bool:
    """Whether ``robots.txt`` permits fetching this path for our user agent.

    A missing or unreadable ``robots.txt`` is treated as no restriction (the standard reading), but
    a listed ``Disallow`` is obeyed. Rules are collected per host and cached for the run, so one
    file is fetched once per host rather than once per source.
    """
    parsed = urlparse(url)
    origin = f"{parsed.scheme}://{parsed.netloc}"
    if cache is not None and origin in cache:
        rules: List[str] = cache[origin]
    else:
        fetched: List[str] = []
        try:
            result = fetch(urljoin(origin, "/robots.txt"), transport=transport,
                           attempts=1, sleep=lambda _s: None)
            if result["status"] < 400:
                fetched = _disallow_rules(result["text"])
        except (UnsafeUrl, ValueError):
            fetched = []
        rules = fetched
        if cache is not None:
            cache[origin] = rules
    path = parsed.path or "/"
    return not any(path.startswith(rule) for rule in rules if rule)


def _disallow_rules(text: str) -> List[str]:
    """``Disallow`` paths that apply to a generic crawler (``*`` or a bot-name-less group)."""
    rules: List[str] = []
    applies = False
    for line in (text or "").splitlines():
        line = line.split("#", 1)[0].strip()
        if not line or ":" not in line:
            continue
        key, _, value = line.partition(":")
        key, value = key.strip().lower(), value.strip()
        if key == "user-agent":
            applies = value == "*" or value.lower().startswith("scholara")
        elif key == "disallow" and applies and value:
            rules.append(unquote(value))
    return rules


# ------------------------------------------------------------------ discovery
_HREF = re.compile(r"""(?is)<a\b[^>]*href\s*=\s*["']([^"'#]+)["'][^>]*>(.*?)</a>""")


def discover_guides(base_url: str, html: str, *, limit: int = MAX_DISCOVERED) -> List[str]:
    """Official admissions-guide links on a page, same host only, bounded and de-duplicated.

    Only links whose path or link text names admissions are returned: a campus newsletter is not a
    guide, and following every link on a university site is exactly the uncontrolled crawl this
    campaign forbids.
    """
    parsed = urlparse(base_url)
    out: List[str] = []
    seen: set[str] = set()
    for href, anchor in _HREF.findall((html or "")[:400_000]):
        href = href.strip()
        if href.startswith(("mailto:", "tel:", "javascript:")):
            continue
        target = urljoin(base_url, href)
        target_parsed = urlparse(target)
        if target_parsed.scheme != "https" or target_parsed.netloc != parsed.netloc:
            continue
        haystack = (target_parsed.path + " " + " ".join(anchor.split())).lower()
        if not any(hint in haystack for hint in _GUIDE_HINTS):
            continue
        clean = target.split("#", 1)[0]
        if clean in seen or clean == base_url:
            continue
        seen.add(clean)
        out.append(clean)
        if len(out) >= limit:
            break
    return out


# ------------------------------------------------------------------ one source
def monitor_source(db: Session, *, source_url: str, entity_id: int, field_name: str,
                   title: str = "", transport: Any = None, sleep: Any = None,
                   today: Optional[datetime] = None, allow_discovery: bool = False,
                   robots_cache: Optional[Dict[str, List[str]]] = None) -> Dict[str, Any]:
    """Refresh one official admissions source and queue a candidate when it changed."""
    snapshot = db.query(SourceSnapshot).filter(SourceSnapshot.source_url == source_url).first()
    if snapshot is None:
        snapshot = SourceSnapshot(source_url=source_url, entity_type="university",
                                  entity_id=entity_id, first_seen_at=today)
        db.add(snapshot)
        db.flush()

    now = today or datetime.now(timezone.utc).replace(tzinfo=None)
    if not robots_allowed(source_url, transport=transport, cache=robots_cache):
        snapshot.last_error = "disallowed by robots.txt"
        snapshot.fetched_at = now
        return {"status": "robots_disallowed", "changed": False, "candidate": None,
                "discovered": []}

    try:
        result = fetch(source_url, etag=snapshot.etag, last_modified=snapshot.last_modified,
                       transport=transport, sleep=sleep)
    except (UnsafeUrl, ValueError) as exc:
        snapshot.last_error = str(exc)[:300]
        snapshot.fetched_at = now
        return {"status": "error", "error": str(exc), "changed": False, "candidate": None,
                "discovered": []}

    snapshot.http_status = result["status"]
    snapshot.byte_size = result["byte_size"]
    snapshot.fetched_at = now
    snapshot.first_seen_at = snapshot.first_seen_at or now
    if result["not_modified"]:
        snapshot.last_error = None
        return {"status": "unchanged", "changed": False, "candidate": None, "discovered": []}
    if result["status"] >= 400:
        # Link rot is a monitoring result, not a crash: the source is reachable and answers 404.
        snapshot.last_error = f"HTTP {result['status']}"[:300]
        return {"status": "error", "error": snapshot.last_error, "changed": False,
                "candidate": None, "discovered": []}
    snapshot.last_error = None

    # Compare what the page says when we can read text, and the bytes when we cannot (a PDF, an
    # empty body). Content hash stays the document identity used for duplicate detection.
    new_hash = result["text_hash"] or result["content_hash"]
    had_hash = bool(snapshot.text_hash or snapshot.content_hash)
    previous = snapshot.text_hash or snapshot.content_hash
    changed = had_hash and previous != new_hash

    duplicate = _duplicate_document(db, snapshot, result["content_hash"])
    snapshot.document_key = result["content_hash"][:32] if result["content_hash"] else None
    snapshot.changed = changed
    snapshot.text_hash = result["text_hash"]
    snapshot.content_hash = result["content_hash"]
    snapshot.etag = result["etag"] or snapshot.etag
    snapshot.last_modified = result["last_modified"] or snapshot.last_modified

    headline, body = (cycles.html_bands(result["text"]) if result["text"]
                      else ("", ""))
    discovered = discover_guides(source_url, result["text"]) if (
        allow_discovery and result["text"]) else []

    if duplicate is not None:
        # The same document at a second URL: not a new cycle, and no review task either.
        return {"status": "duplicate", "changed": False, "candidate": None,
                "duplicate_of": duplicate, "discovered": discovered}

    if not changed:
        return {"status": "unchanged" if had_hash else "registered", "changed": False,
                "candidate": None, "discovered": discovered}

    claim = _claim_for(db, entity_id, field_name, source_url)
    reading = cycles.extract_cycle(headline, body)
    window = cycles.application_window(body)
    if not cycles.window_matches_cycle(reading, window):
        # Dates that belong to something else on the page are dropped rather than attached.
        window = {"application_opens": None, "application_closes": None}
    kind = "REVALIDATION" if claim is not None else "NEW"
    candidate = _queue_candidate(db, claim=claim, entity_id=entity_id, field_name=field_name,
                                 source_url=source_url, reading=reading, window=window,
                                 kind=kind, retrieved_at=now)
    if claim is not None:
        # A verified claim is never re-statused by a machine. It is flagged so a reviewer looks
        # again, and the flag is visible to students as "the page changed after it was verified".
        snapshot.revalidation_requested_at = now
    if reading is None:
        return {"status": "changed_no_cycle", "changed": True, "candidate": candidate,
                "revalidation": claim is not None, "discovered": discovered}
    return {"status": "changed", "changed": True, "candidate": candidate,
            "conflict": bool(reading.get("conflict")), "revalidation": claim is not None,
            "discovered": discovered}


def _claim_for(db: Session, entity_id: int, field_name: str, source_url: str) -> Optional[DataVerification]:
    return (db.query(DataVerification)
            .filter(DataVerification.entity_type == "university",
                    DataVerification.entity_id == entity_id,
                    DataVerification.field_name == field_name,
                    DataVerification.source_url == source_url)
            .first())


def _duplicate_document(db: Session, snapshot: SourceSnapshot,
                        content_hash: Optional[str]) -> Optional[str]:
    """The other URL already holding this exact document, when there is one."""
    if not content_hash:
        return None
    other = (db.query(SourceSnapshot)
             .filter(SourceSnapshot.content_hash == content_hash,
                     SourceSnapshot.id != snapshot.id)
             .first())
    return other.source_url if other is not None else None


def _queue_candidate(db: Session, *, claim: Optional[DataVerification], entity_id: int,
                     field_name: str, source_url: str, reading: Optional[Dict[str, Any]],
                     window: Dict[str, Any], kind: str, retrieved_at: datetime) -> Optional[int]:
    """Create or update a CANDIDATE cycle row. Never touches verified metadata."""
    label = (reading or {}).get("official_label") or ""
    if reading and reading.get("conflict"):
        label = " / ".join([label, *reading.get("alternatives", [])])
    if not label.strip():
        # Nothing quotable: the page changed but states no cycle. No row is invented.
        return None
    key = cycles.cycle_key(reading or {}) or label.lower()
    existing = (db.query(AdmissionCycle)
                .filter(AdmissionCycle.entity_type == "university",
                        AdmissionCycle.entity_id == entity_id,
                        AdmissionCycle.field_name == field_name,
                        AdmissionCycle.source_url == source_url,
                        AdmissionCycle.official_label == label)
                .first())
    if existing is not None:
        if existing.status == META_CANDIDATE:
            # Refresh the evidence on an open candidate; a reviewed row is never rewritten.
            existing.retrieved_at = retrieved_at
            existing.evidence_excerpt = (reading or {}).get("evidence_excerpt") or existing.evidence_excerpt
            for field, value in window.items():
                if value:
                    setattr(existing, field, value)
            if not existing.normalized and (reading or {}).get("normalized"):
                existing.normalized = cycles.cycle_key(reading or {}) or key
        return existing.id
    row = AdmissionCycle(
        verification_id=claim.id if claim else None, entity_type="university", entity_id=entity_id,
        field_name=field_name, official_label=label,
        normalized=(reading or {}).get("normalized"), cycle_format=(reading or {}).get("format"),
        start_year=(reading or {}).get("start_year"), end_year=(reading or {}).get("end_year"),
        intake=(reading or {}).get("intake"), round_label=(reading or {}).get("round_label"),
        lifecycle=cycles.lifecycle_from_dates(window.get("application_opens"),
                                              window.get("application_closes")),
        status=META_CANDIDATE, change_kind="CONFLICT" if (reading or {}).get("conflict") else kind,
        evidence_excerpt=(reading or {}).get("evidence_excerpt"), source_url=source_url,
        application_opens=window.get("application_opens"),
        application_closes=window.get("application_closes"), retrieved_at=retrieved_at,
    )
    db.add(row)
    db.flush()
    return row.id


# ------------------------------------------------------------------ eligible sources
def eligible_sources(db: Session, *, limit: int = 200) -> List[Dict[str, Any]]:
    """Verified admissions sources, in a stable order, for monitoring.

    Every country is included by construction: the query is over the verification register, not
    over a list of institutions. A source is eligible because a human verified it, which is why the
    monitor never invents its own starting points.
    """
    rows = (db.query(DataVerification)
            .filter(DataVerification.entity_type == "university",
                    DataVerification.field_name.like("admissions_page%"),
                    DataVerification.status == "VERIFIED",
                    DataVerification.source_url.isnot(None))
            .order_by(DataVerification.entity_id, DataVerification.field_name)
            .limit(limit)
            .all())
    out: List[Dict[str, Any]] = []
    seen: set[str] = set()
    for row in rows:
        url = (row.source_url or "").strip()
        if not url or url in seen:
            continue
        seen.add(url)
        out.append({"url": url, "entity_id": row.entity_id, "field_name": row.field_name,
                    "title": row.field_name.replace("_", " ")})
    return out


# ------------------------------------------------------------------ the job
def run_monitor(db: Session, *, sources: Optional[List[Dict[str, Any]]] = None, limit: int = 5,
                transport: Any = None, sleep: Any = None,
                allow_discovery: bool = False) -> Dict[str, Any]:
    """Resumable bounded monitoring pass with a lease, safe across restarts.

    Work is capped at ``limit`` sources per execution, which is what makes the job safe to run from
    a request handler or a scheduler on a free instance: a pass either finishes inside its budget or
    leaves a cursor behind. Nothing is lost if the process dies mid-run.
    """
    now = datetime.now(timezone.utc)
    naive_now = now.replace(tzinfo=None)
    job = (db.query(MonitorJob)
           .filter(MonitorJob.status.in_(("QUEUED", "RUNNING", "FAILED")))
           .order_by(MonitorJob.id).first())
    if job is None:
        job = MonitorJob(status="QUEUED")
        db.add(job)
        db.flush()
    if job.status == "RUNNING" and job.lease_until and job.lease_until > naive_now:
        return {"status": "already_running", "job_id": job.id, "checked": 0}

    if sources is None:
        sources = eligible_sources(db)
    job.status = "RUNNING"
    job.started_at = job.started_at or naive_now
    job.lease_until = naive_now + timedelta(minutes=LEASE_MINUTES)
    db.flush()

    start = 0
    if job.cursor_url:
        for index, source in enumerate(sources):
            if source["url"] == job.cursor_url:
                start = index + 1
                break

    robots_cache: Dict[str, List[str]] = {}
    checked = changes = candidates = failures = 0
    for source in sources[start:start + limit]:
        try:
            # A savepoint per source: a failure rolls back only that source's writes. A whole-session
            # rollback would discard the snapshots and counters recorded earlier in the same pass,
            # which is exactly the "lose the morning's work" failure a resumable job must not have.
            with db.begin_nested():
                outcome = monitor_source(db, source_url=source["url"], entity_id=source["entity_id"],
                                         field_name=source["field_name"], title=source.get("title", ""),
                                         transport=transport, sleep=sleep, today=naive_now,
                                         allow_discovery=allow_discovery, robots_cache=robots_cache)
        except Exception as exc:                     # noqa: BLE001 - one bad source must not stop the run
            failures += 1
            job.last_error = f"{type(exc).__name__}: {source['url']}"[:300]
            job.sources_checked += 1
            job.cursor_url = source["url"]
            db.flush()
            checked += 1
            continue
        checked += 1
        job.sources_checked += 1
        if outcome["changed"]:
            changes += 1
            job.changes_found += 1
        if outcome.get("candidate"):
            candidates += 1
            job.candidates_created += 1
        if outcome["status"] == "error":
            failures += 1
            job.last_error = str(outcome.get("error"))[:300]
        job.cursor_url = source["url"]
        db.flush()

    remaining = max(0, len(sources[start + checked:]))
    job.status = "QUEUED" if remaining else "DONE"
    job.finished_at = None if remaining else naive_now
    job.lease_until = None
    db.flush()
    return {"status": job.status, "job_id": job.id, "checked": checked, "remaining": remaining,
            "changes": changes, "candidates": candidates, "failures": failures,
            "cursor_url": job.cursor_url}


def summary(db: Session) -> Dict[str, Any]:
    """State of the monitoring subsystem, for the admin surface and for honest reporting."""
    from sqlalchemy import func

    pending = (db.query(func.count(AdmissionCycle.id))
               .filter(AdmissionCycle.status == META_CANDIDATE).scalar() or 0)
    snapshots = db.query(func.count(SourceSnapshot.id)).scalar() or 0
    changed = (db.query(func.count(SourceSnapshot.id))
               .filter(SourceSnapshot.changed.is_(True)).scalar() or 0)
    revalidate = (db.query(func.count(SourceSnapshot.id))
                  .filter(SourceSnapshot.revalidation_requested_at.isnot(None)).scalar() or 0)
    last = db.query(MonitorJob).order_by(MonitorJob.id.desc()).first()
    return {
        "sources_registered": int(snapshots), "sources_flagged_changed": int(changed),
        "revalidation_requested": int(revalidate), "candidates_pending": int(pending),
        "last_job": None if last is None else {
            "id": last.id, "status": last.status, "cursor_url": last.cursor_url,
            "sources_checked": last.sources_checked, "changes_found": last.changes_found,
            "candidates_created": last.candidates_created,
            "started_at": last.started_at.isoformat() if last.started_at else None,
            "finished_at": last.finished_at.isoformat() if last.finished_at else None,
            "lease_until": last.lease_until.isoformat() if last.lease_until else None,
            "last_error": last.last_error,
        },
    }
