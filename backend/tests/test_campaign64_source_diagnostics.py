"""Campaign 64 — a fetch failure must say *what* failed, without condemning the citation.

Production recorded three `UNREACHABLE` source checks whose notes all read

    could not check: DNS_ERROR        (the reserved placeholder — correct)
    could not check: NETWORK_ERROR    (two real www.uta.edu pages — cause unknown)

That is one word for two very different situations, and it discarded the one piece of evidence the
diagnosis needed: `net_guard` raises `UrlSafetyError(code, detail)` where ``detail`` is the
underlying exception *class name*, and `check_url` dropped it. The next failure could not be
triaged from the record.

Two invariants are protected here:

* **A failure of our access never becomes ``BROKEN``.** The model documents this: BROKEN means the
  server said the page is gone; UNREACHABLE means we could not reach it. Classifying a network
  fault as BROKEN would tell a reviewer to delete perfectly good evidence.
* **The record carries a category, and only the category.** Hostnames and our own error codes may
  appear; URLs with query strings, headers, bodies and credentials may not.
"""
from __future__ import annotations

import ssl

import httpx
import pytest
from app.core import net_guard
from app.services import source_verification as sv


# ------------------------------------------------------------------ helpers
def _raise_on_fetch(monkeypatch, code: str, detail: str = "ConnectError"):
    """Make every fetch fail the way ``net_guard`` would."""
    def fake_fetch(*_a, **_kw):
        raise net_guard.UrlSafetyError(code, detail)
    monkeypatch.setattr(net_guard, "fetch", fake_fetch)


def _mock_fetch(monkeypatch, handler):
    """Run the real fetch through a MockTransport, with DNS stubbed to one public address."""
    real_validate, real_fetch = net_guard.validate_url, net_guard.fetch
    monkeypatch.setattr(
        net_guard, "validate_url",
        lambda url, resolver=None: real_validate(url, resolver=lambda h, p: ["93.184.216.34"]))
    monkeypatch.setattr(
        net_guard, "fetch",
        lambda url, **kw: real_fetch(url, transport=httpx.MockTransport(handler), **kw))


# ------------------------------------------------------- net_guard classification
def test_a_certificate_failure_is_not_reported_as_a_plain_network_error():
    exc = httpx.ConnectError("handshake failed")
    exc.__cause__ = ssl.SSLCertVerificationError("certificate verify failed")
    assert net_guard._connect_failure_code(exc) == "TLS_ERROR"


def test_a_refused_port_is_named_as_such():
    exc = httpx.ConnectError("connection refused")
    exc.__cause__ = ConnectionRefusedError(111, "Connection refused")
    assert net_guard._connect_failure_code(exc) == "CONNECTION_REFUSED"


def test_an_unresolvable_host_at_connect_time_is_a_dns_error():
    import socket
    exc = httpx.ConnectError("name resolution failed")
    exc.__cause__ = socket.gaierror(-2, "Name or service not known")
    assert net_guard._connect_failure_code(exc) == "DNS_ERROR"


def test_an_unidentified_connect_failure_stays_generic():
    """An unknown cause must not be promoted to a diagnosis it cannot support."""
    assert net_guard._connect_failure_code(httpx.ConnectError("?")) == "NETWORK_ERROR"


def test_a_timeout_keeps_its_own_code(monkeypatch):
    _mock_fetch(monkeypatch, lambda request: (_ for _ in ()).throw(
        httpx.ConnectTimeout("timed out", request=request)))
    with pytest.raises(net_guard.UrlSafetyError) as err:
        net_guard.fetch("https://example-university.edu/admissions")
    assert err.value.code == "TIMEOUT"


# ------------------------------------------------ source_verification categories
@pytest.mark.parametrize("code,state,category", [
    ("TIMEOUT", sv.UNREACHABLE, sv.CONNECTION_TIMEOUT),
    ("NETWORK_ERROR", sv.UNREACHABLE, sv.NETWORK_ERROR),
    ("TLS_ERROR", sv.UNREACHABLE, sv.TLS_ERROR),
    ("CONNECTION_REFUSED", sv.UNREACHABLE, sv.CONNECTION_REFUSED),
    ("DNS_ERROR", sv.UNREACHABLE, sv.DNS_FAILURE),
    ("UNSAFE_REDIRECT", sv.BLOCKED, sv.REDIRECT_ERROR),
    ("REDIRECT_LIMIT", sv.BLOCKED, sv.REDIRECT_ERROR),
    ("PRIVATE_ADDRESS", sv.BLOCKED, sv.INVALID_URL),
    ("UNSUPPORTED_SCHEME", sv.BLOCKED, sv.INVALID_URL),
])
def test_each_failure_is_recorded_with_its_own_category(monkeypatch, code, state, category):
    _raise_on_fetch(monkeypatch, code)
    result = sv.check_url("https://www.example-university.edu/admissions")
    assert result["state"] == state
    assert sv.category_for(result["state"], result["note"]) == category
    # The underlying class name is preserved so the next occurrence is triageable.
    assert "ConnectError" in result["note"]


def test_the_record_never_carries_the_url_or_credentials(monkeypatch):
    _raise_on_fetch(monkeypatch, "NETWORK_ERROR")
    secret_url = "https://user:sup3rs3cret@www.example-university.edu/admissions?token=abc123"
    result = sv.check_url(secret_url)
    blob = f"{result['note']} {result['final_url']}"
    for leaked in ("sup3rs3cret", "token=abc123", "user:"):
        assert leaked not in blob


def test_a_transient_failure_is_never_recorded_as_broken(monkeypatch):
    """The safety property: our access failing says nothing about the citation."""
    for code in ("TIMEOUT", "NETWORK_ERROR", "TLS_ERROR", "CONNECTION_REFUSED", "DNS_ERROR"):
        _raise_on_fetch(monkeypatch, code)
        result = sv.check_url("https://www.example-university.edu/fees")
        assert result["state"] == sv.UNREACHABLE, f"{code} must not become BROKEN"


# ------------------------------------------------------------------ HTTP outcomes
@pytest.mark.parametrize("status,state", [(200, sv.OK), (204, sv.OK), (404, sv.BROKEN),
                                          (500, sv.UNREACHABLE), (403, sv.BLOCKED),
                                          (429, sv.BLOCKED)])
def test_an_http_answer_is_classified_by_what_the_server_said(monkeypatch, status, state):
    _mock_fetch(monkeypatch, lambda request: httpx.Response(status, headers={},
                                                            extensions={"http_version": b"HTTP/1.1"}))
    result = sv.check_url("https://www.example-university.edu/admissions")
    assert result["state"] == state
    expected = sv.SUCCESS if status < 400 else sv.HTTP_ERROR
    assert sv.category_for(result["state"], result["note"]) == expected


def test_a_redirect_to_a_public_page_is_followed(monkeypatch):
    def handler(request):
        if request.url.path == "/admissions":
            return httpx.Response(301, headers={"location": "https://www.uta.edu/admissions-2026"})
        return httpx.Response(200, headers={"content-type": "text/html"})

    _mock_fetch(monkeypatch, handler)
    result = sv.check_url("https://www.uta.edu/admissions")
    assert result["state"] == sv.OK
    assert "redirected" in result["note"]
    assert sv.category_for(result["state"], result["note"]) == sv.SUCCESS


def test_a_redirect_without_a_destination_is_a_redirect_error(monkeypatch):
    _mock_fetch(monkeypatch, lambda request: httpx.Response(302, headers={}))
    result = sv.check_url("https://www.uta.edu/admissions")
    assert result["state"] == sv.BLOCKED
    assert sv.category_for(result["state"], result["note"]) == sv.REDIRECT_ERROR


# ------------------------------------------------------------- placeholder domains
@pytest.mark.parametrize("url", [
    "https://third-party-aggregator.example.com/uta",
    "https://www.example.org/admissions",
    "https://uni.test/apply",
    "https://host.invalid/admissions",
])
def test_a_documentation_domain_is_flagged_as_a_placeholder_not_a_network_fault(monkeypatch, url):
    calls = []
    monkeypatch.setattr(net_guard, "fetch", lambda *a, **kw: calls.append(a) or (_ for _ in ()).throw(
        AssertionError("a reserved domain must not be fetched")))
    result = sv.check_url(url)
    assert not calls, "no request should be attempted for a reserved documentation domain"
    assert sv.category_for(result["state"], result["note"]) == sv.RESERVED_PLACEHOLDER
    assert result["state"] == sv.UNREACHABLE       # we did not check it; it is not BROKEN


def test_a_real_university_host_is_not_mistaken_for_a_placeholder():
    assert sv.is_reserved_placeholder("https://www.uta.edu/admissions") is False
    assert sv.is_reserved_placeholder("https://www.ox.ac.uk/admissions") is False


# ---------------------------------------------------------------- legacy rows
def test_category_for_reads_a_legacy_note_without_a_prefix():
    """Rows written before the prefix existed must not be re-interpreted as SUCCESS."""
    assert sv.category_for(sv.OK, "") == sv.SUCCESS
    assert sv.category_for(sv.UNREACHABLE, "could not check: DNS_ERROR") == sv.NETWORK_ERROR
    assert sv.category_for(sv.UNREACHABLE, "DNS_FAILURE: could not check: DNS_ERROR (gaierror)") \
        == sv.DNS_FAILURE


@pytest.mark.parametrize("code,category", [
    ("RESPONSE_TOO_LARGE", sv.CONTENT_EXTRACTION_ERROR),
    ("CONTENT_TYPE", sv.CONTENT_EXTRACTION_ERROR),
])
def test_our_own_read_limits_are_not_reported_as_network_failures(monkeypatch, code, category):
    """A 200 whose body exceeded our cap is a content decision, not a connectivity fault.

    Seen live: an institutional page answered, the GET body exceeded the 4 KB probe limit, and the
    record read "NETWORK_ERROR" — which sends an operator to check the network for a 200.
    """
    _raise_on_fetch(monkeypatch, code, detail="4096")
    result = sv.check_url("https://www.ox.ac.uk/admissions")
    assert result["state"] == sv.BLOCKED          # we declined to read it; it is not gone
    assert sv.category_for(result["state"], result["note"]) == category
