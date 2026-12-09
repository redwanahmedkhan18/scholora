"""
Source-centric verification.

Two jobs live here, and the split between them is the important part.

A machine can establish whether a citation still *resolves*. It cannot establish whether
the page says what we claim it says. So this module does the first job honestly and
refuses to pretend it has done the second: reachability never changes a record's
confidence, and only a named human calling `verify_source` can move anything to VERIFIED.

The grouping matters too. The platform holds thousands of field-level claims drawn from a
few dozen pages. Presented field by field the backlog is hopeless; presented page by page
a verifier opens one university fee page and confirms every figure that cites it in a
single action. `source_queue` builds that page-level view.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional
from urllib.parse import urlsplit

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core import net_guard
from app.models.crm import DataVerification, SourceCheck

log = logging.getLogger(__name__)

# State vocabulary. UNREACHABLE is not a synonym for BROKEN - see the model docstring.
OK, BROKEN, BLOCKED, UNREACHABLE, UNCHECKED = (
    "OK", "BROKEN", "BLOCKED", "UNREACHABLE", "UNCHECKED")
STATES = (OK, BROKEN, BLOCKED, UNREACHABLE, UNCHECKED)

# Only these say the page is actually gone. Everything else is a statement about our
# access, not about the citation. This distinction was not academic: the "la Caixa"
# Foundation fellowship page - a correct, current, manually verified citation - answers
# 403 to an unrecognised user-agent. Classifying that as BROKEN would have told a
# verifier to go and remove perfectly good data, and at scale it would have condemned
# every well-defended institutional site on the platform.
_GONE = {404, 410}
# Refused, not absent: authentication walls, bot protection, rate limits.
_REFUSED = {401, 403, 406, 429}


def _classify(status: int) -> tuple[str, str]:
    if status < 400:
        return OK, ""
    if status in _GONE:
        return BROKEN, f"page not found ({status})"
    if status in _REFUSED:
        return BLOCKED, (f"the site refused an automated request ({status}); "
                         f"this says nothing about the page - open it by hand")
    if status >= 500:
        return UNREACHABLE, f"server error ({status}); try again later"
    return BLOCKED, f"unexpected response ({status}); check by hand"

_TIMEOUT_SECONDS = 12.0
_CONNECT_TIMEOUT_SECONDS = 6.0
_SAFETY_CODES_UNREACHABLE = {"DNS_ERROR", "NETWORK_ERROR", "TIMEOUT", "TLS_ERROR",
                            "CONNECTION_REFUSED"}

# --------------------------------------------------------------- failure categories
#: The machine-readable reason a check ended the way it did, recorded as a prefix in
#: ``SourceCheck.note``. ``state`` answers "may we trust this citation?" and stays the coarse
#: three-way vocabulary the model documents; the category answers "what exactly happened?", which
#: is what an operator needs to fix a fetch without condemning a good citation.
#:
#: The distinction that matters: ``UNREACHABLE`` means *our access* failed and says nothing about
#: the page, while ``RESERVED_PLACEHOLDER`` says the citation itself cannot ever resolve. Before
#: this, a documentation placeholder and a production egress failure both read "could not check:
#: DNS_ERROR", and the operator had no way to tell which of the two they were looking at.
SUCCESS = "SUCCESS"
DNS_FAILURE = "DNS_FAILURE"
CONNECTION_TIMEOUT = "CONNECTION_TIMEOUT"
CONNECTION_REFUSED = "CONNECTION_REFUSED"
TLS_ERROR = "TLS_ERROR"
HTTP_ERROR = "HTTP_ERROR"
REDIRECT_ERROR = "REDIRECT_ERROR"
NETWORK_ERROR = "NETWORK_ERROR"
CONTENT_EXTRACTION_ERROR = "CONTENT_EXTRACTION_ERROR"
INVALID_URL = "INVALID_URL"
RESERVED_PLACEHOLDER = "RESERVED_PLACEHOLDER"

CATEGORIES = (SUCCESS, DNS_FAILURE, CONNECTION_TIMEOUT, CONNECTION_REFUSED, TLS_ERROR,
              HTTP_ERROR, REDIRECT_ERROR, NETWORK_ERROR, CONTENT_EXTRACTION_ERROR,
              INVALID_URL, RESERVED_PLACEHOLDER)

#: ``net_guard`` error code -> category.
_CODE_TO_CATEGORY = {
    "DNS_ERROR": DNS_FAILURE,
    "TIMEOUT": CONNECTION_TIMEOUT,
    "CONNECTION_REFUSED": CONNECTION_REFUSED,
    "TLS_ERROR": TLS_ERROR,
    "NETWORK_ERROR": NETWORK_ERROR,
    "UNSAFE_REDIRECT": REDIRECT_ERROR,
    "REDIRECT_LIMIT": REDIRECT_ERROR,
    "INVALID_URL": INVALID_URL,
    "UNSUPPORTED_SCHEME": INVALID_URL,
    "INVALID_PORT": INVALID_URL,
    "DISALLOWED_PORT": INVALID_URL,
    "CREDENTIALS_IN_URL": INVALID_URL,
    "BLOCKED_HOST": INVALID_URL,
    "PRIVATE_ADDRESS": INVALID_URL,
    "INVALID_METHOD": INVALID_URL,
    # Our own read limits, not the network's fault: the page answered and we declined to read it
    # in full. Calling this NETWORK_ERROR sent an operator to check connectivity for a 200.
    "RESPONSE_TOO_LARGE": CONTENT_EXTRACTION_ERROR,
    "CONTENT_TYPE": CONTENT_EXTRACTION_ERROR,
}

#: Hosts reserved for documentation and testing (RFC 2606/6761). A citation pointing at one of
#: these is bad *data*, not a network problem: it can never resolve, anywhere, for anybody.
_RESERVED_HOSTS = frozenset({"example.com", "example.net", "example.org", "example.edu",
                             "localhost", "test", "invalid"})
_RESERVED_SUFFIXES = (".example", ".example.com", ".example.net", ".example.org",
                      ".test", ".invalid", ".localhost")


def is_reserved_placeholder(url: str) -> bool:
    """Whether ``url`` points at a documentation/test domain that can never resolve."""
    try:
        host = (urlsplit(url).hostname or "").lower().rstrip(".")
    except ValueError:
        return False
    if not host:
        return False
    return host in _RESERVED_HOSTS or host.endswith(_RESERVED_SUFFIXES)


def category_for(state: str, note: Optional[str] = None) -> str:
    """The category recorded on a check row, or the one implied by its state.

    Older rows predate the prefix, so the state is the fallback instead of inventing precision.
    """
    text = (note or "").strip()
    head = text.split(":", 1)[0].strip().upper()
    if head in CATEGORIES:
        return head
    return SUCCESS if state == OK else NETWORK_ERROR


# --------------------------------------------------------------------- checking
def check_url(url: str, client: Optional[object] = None) -> Dict[str, Any]:
    """
    Resolve one citation URL through the W11 URL guard. Never raises.

    A HEAD is tried first because it is cheap, then a GET, because a surprising number of
    institutional sites reject HEAD with 403/405 while serving GET perfectly well. Calling
    such a page "broken" on the strength of a HEAD would be wrong.

    A URL refused by the safety policy (private address, metadata host, unsafe redirect,
    credentials, bad scheme) is reported as BLOCKED with a reason, not UNREACHABLE: the
    citation may be real, but this process must not fetch it.
    """
    _ = client
    try:
        if is_reserved_placeholder(url):
            host = (urlsplit(url).hostname or "").lower()
            # Worded as "could not check" on purpose: nothing was fetched, and callers already
            # rely on that phrase to mean "this says nothing about the page". The category prefix
            # adds *why* - a reserved documentation domain is bad data, not a network fault.
            return {"state": UNREACHABLE, "http_status": None, "final_url": None,
                    "note": (f"{RESERVED_PLACEHOLDER}: could not check: {host} is reserved for "
                             f"documentation (RFC 2606); this citation is a placeholder, not a "
                             f"live source")[:300]}
        response = net_guard.fetch(
            url, method="HEAD", timeout=_TIMEOUT_SECONDS,
            connect_timeout=_CONNECT_TIMEOUT_SECONDS, max_bytes=4096,
        )
        if response.status_code in (403, 404, 405, 501):
            response = net_guard.fetch(
                url, method="GET", timeout=_TIMEOUT_SECONDS,
                connect_timeout=_CONNECT_TIMEOUT_SECONDS, max_bytes=4096,
            )

        status = response.status_code
        state, note = _classify(status)
        # ``note`` may be empty for a clean 2xx, so build the prefix from the category rather
        # than assuming the human text exists.
        category = HTTP_ERROR if status >= 400 else SUCCESS
        note_text = f"{category}: {note}".strip() if note else ""
        if response.url.rstrip("/") != url.rstrip("/"):
            note_text = (note_text + "; redirected").strip("; ")
        return {"state": state, "http_status": status,
                "final_url": response.url[:600], "note": note_text[:300]}

    except net_guard.UrlSafetyError as exc:
        category = _CODE_TO_CATEGORY.get(exc.code, NETWORK_ERROR)
        # ``exc.detail`` is a exception *class name* (never a URL, body or header), and keeping it
        # is what turns "NETWORK_ERROR" into "TLS_ERROR (SSLCertVerificationError)" for whoever
        # reads the next failure.
        detail = f" ({exc.detail})" if getattr(exc, "detail", "") else ""
        if exc.code in _SAFETY_CODES_UNREACHABLE:
            return {"state": UNREACHABLE, "http_status": None, "final_url": None,
                    "note": f"{category}: could not check: {exc.code}{detail}"[:300]}
        return {"state": BLOCKED, "http_status": None, "final_url": None,
                "note": (f"{category}: blocked by URL safety policy: {exc.code}{detail}; "
                         f"check it by hand")[:300]}
    except Exception as exc:                                            # noqa: BLE001
        return {"state": UNREACHABLE, "http_status": None, "final_url": None,
                "note": f"{NETWORK_ERROR}: could not check: {type(exc).__name__}"[:300]}


def sweep(db: Session, limit: int = 100, only_unchecked: bool = False) -> Dict[str, Any]:
    """Check the distinct citation URLs in use and record what came back."""
    stmt = (select(DataVerification.source_url, func.count())
            .where(DataVerification.source_url.is_not(None))
            .group_by(DataVerification.source_url)
            .order_by(func.count().desc()))
    urls = [(u, n) for u, n in db.execute(stmt).all() if u]

    existing = {c.url: c for c in db.execute(select(SourceCheck)).scalars().all()}
    if only_unchecked:
        urls = [(u, n) for u, n in urls if u not in existing or existing[u].state == UNCHECKED]
    urls = urls[:limit]

    tally = {OK: 0, BROKEN: 0, BLOCKED: 0, UNREACHABLE: 0}
    for url, _count in urls:
        outcome = check_url(url)
        record = existing.get(url)
        if record is None:
            # Two sweeps can overlap (a second worker, a redelivered task, a rolling deploy). Both
            # see no row for a URL and both insert one; the unique index then rejects the loser
            # and the whole task fails. A savepoint makes the loser adopt the winner's row
            # instead, which is the outcome the second sweep wanted anyway: update what exists.
            try:
                with db.begin_nested():
                    record = SourceCheck(url=url[:600])
                    db.add(record)
                    db.flush()
            except IntegrityError:
                record = db.scalar(select(SourceCheck).where(SourceCheck.url == url[:600]))
                if record is None:            # the row vanished between the two statements
                    continue
            existing[url] = record
        record.state = outcome["state"]
        record.http_status = outcome["http_status"]
        record.final_url = outcome["final_url"]
        record.note = outcome["note"] or None
        record.checked_at = datetime.now(timezone.utc)
        tally[outcome["state"]] = tally.get(outcome["state"], 0) + 1

    db.commit()
    return {"checked": len(urls), **tally,
            "note": "BROKEN means the page is genuinely gone (404/410). BLOCKED means the "
                    "site refused an automated request and the citation may be perfectly "
                    "good. UNREACHABLE means the check itself could not run."}


# ------------------------------------------------------------------ the worklist
def source_queue(db: Session, state: Optional[str] = None,
                 limit: int = 100) -> List[Dict[str, Any]]:
    """
    The verification backlog grouped by the page a human would actually open.

    Each entry says: this URL supports N field claims across these entities, M of them
    still unverified, and here is what we know about whether the page is still live.
    """
    rows = db.execute(
        select(DataVerification.source_url,
               func.count().label("claims"),
               func.count(func.nullif(DataVerification.status, "VERIFIED")).label("pending"),
               func.min(DataVerification.retrieved_at).label("oldest"))
        .where(DataVerification.source_url.is_not(None))
        .group_by(DataVerification.source_url)
        .order_by(func.count().desc())
        .limit(limit)
    ).all()

    checks = {c.url: c for c in db.execute(select(SourceCheck)).scalars().all()}

    out: List[Dict[str, Any]] = []
    for url, claims, pending, oldest in rows:
        if not url:
            # The query filters source_url IS NOT NULL, but the column is nullable and
            # a None here would collapse every null row onto one "check" key.
            continue
        check = checks.get(url)
        if state and (check.state if check else UNCHECKED) != state:
            continue
        entities = db.execute(
            select(DataVerification.entity_type, func.count())
            .where(DataVerification.source_url == url)
            .group_by(DataVerification.entity_type)
        ).all()
        out.append({
            "source_url": url,
            "claims": claims,
            "pending": pending,
            "verified": claims - pending,
            "oldest_retrieved_at": oldest.isoformat() if oldest else None,
            "entities": {t: n for t, n in entities},
            "link_state": check.state if check else UNCHECKED,
            "http_status": check.http_status if check else None,
            "final_url": check.final_url if check else None,
            "checked_at": check.checked_at.isoformat() if check and check.checked_at else None,
            "note": check.note if check else None,
        })
    return out


def verify_source(db: Session, *, source_url: str, verifier: str, actor_email: str,
                  actor_name: Optional[str] = None,
                  fields: Optional[List[int]] = None,
                  note: str = "") -> Dict[str, Any]:
    """
    Record that a named human opened this page and confirmed the claims citing it.

    The whole provenance model rests on a person being answerable for the word VERIFIED, so
    attribution is not a form field - it is the account that made the decision (F-2).

    This used to take the reviewer's name from the request body and store it verbatim, which meant
    any review-rank caller could put a colleague's name on a decision that colleague never made:
    the register named a reviewer who had not seen the page. Two things follow and are enforced
    here rather than in the router:

    * **The decision belongs to the signed-in account.** ``verifier`` is still required - there is
      no system default, and an automated job can never reach VERIFIED - but it must be the acting
      account's own name or address, and ``verified_by`` records the account, not the typed text.
    * **It obeys the review workflow's other rules.** The uploader of a record may not confirm it,
      and the entity's derived trust state is refreshed for every entity touched, so a page-level
      confirmation can neither self-certify an import nor leave the record's state stale.
    """
    verifier = (verifier or "").strip()
    if not verifier:
        raise ValueError("a verifier name is required - VERIFIED must be attributable")
    actor = (actor_email or "").strip()
    if not actor:
        raise ValueError("a signed-in reviewer is required - VERIFIED must be attributable")
    accepted = {actor.lower()}
    if actor_name:
        accepted.add(actor_name.strip().lower())
    if verifier.lower() not in accepted:
        raise ValueError(
            "VERIFIED is recorded against the account that made the decision; enter your own "
            "name, or sign in as the reviewer whose name you are using"
        )

    stmt = select(DataVerification).where(DataVerification.source_url == source_url)
    if fields:
        stmt = stmt.where(DataVerification.id.in_(fields))
    records = db.execute(stmt).scalars().all()
    if not records:
        raise ValueError("no claims cite that source URL")

    # Refuse the whole batch before changing any of it: the uploader of a record may not confirm
    # its own data, and a half-applied batch would leave some fields certified and others not.
    from app.services import importer
    for record in records:
        if importer.batches_uploaded_by(db, entity_type=record.entity_type,
                                        entity_id=record.entity_id, email=actor):
            raise ValueError(
                "one of these records was uploaded by the same account; a second reviewer must "
                "approve it"
            )

    now = datetime.now(timezone.utc)
    touched: set[tuple[str, int]] = set()
    for record in records:
        record.status = "VERIFIED"
        record.verified_at = now
        record.verified_by = actor[:160]
        if record.entity_id is not None:
            touched.add((record.entity_type, record.entity_id))

    # A register mutation refreshes the entity it describes, in this transaction. Necessary because
    # the entity's state is *derived*: without it a page-level confirmation would leave a fully
    # verified record unverified, and callers would learn to "fix" that by writing confidence
    # directly - the bypass this campaign exists to close.
    from app.services import review
    db.flush()
    states = {f"{etype}:{eid}": review.refresh_entity_state(db, etype, eid, actor)
              for etype, eid in sorted(touched)}

    db.commit()
    return {"source_url": source_url, "verified": len(records), "verified_by": actor,
            "verified_at": now.isoformat(), "note": note, "entity_states": states}
