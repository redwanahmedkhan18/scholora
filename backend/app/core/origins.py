"""One canonical-origin policy for the whole application.

A canonical origin is exactly ``scheme://host[:port]`` and nothing else — no path, no query,
no fragment, no credentials. The frontend resolver (``frontend/config/api-base.js``), the seed
and the admin settings API all defer to this module, so "canonical URL" means the same thing at
every boundary instead of being re-interpreted by each caller.

WHY THIS EXISTS
---------------
The value used to travel as a free-form string. ``site_url`` was not on the settings API's
URL-field list at all, so any string reached the database; and the model carried
``default="http://localhost:3000"``, so a *fresh* deployment that never set ``PUBLIC_SITE_URL``
seeded a localhost canonical origin and published it on every page — 209 sitemap entries, plus
the canonical tag, Open Graph and JSON-LD of every route — while every response still returned
``200``. None of that is visible from the outside, which is why the rule is enforced
mechanically here rather than left to convention and review.

The two rules that matter most:

* an origin that is not absolute ``http(s)``, or that carries anything beyond scheme/host/port,
  is rejected rather than normalised into something plausible;
* a *production* origin must be ``https`` and must not be a loopback address. Localhost stays
  legal for development, where it is the correct answer, and is refused where it becomes a
  published canonical URL.
"""
from __future__ import annotations

from typing import Iterable
from urllib.parse import urlsplit

#: Hostnames that can only ever mean "this machine". Includes the unspecified address, because
#: binding to ``0.0.0.0`` and publishing it as a canonical URL has the same effect as localhost.
LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "0.0.0.0", "::1", "[::1]"})

#: Host suffix that makes an address loopback regardless of the exact octets (127.0.0.0/8).
_LOOPBACK_SUFFIXES: Iterable[str] = ("127.",)

_HTTP_SCHEMES = frozenset({"http", "https"})


def is_loopback_host(host: str) -> bool:
    """True when *host* addresses this machine rather than a public site."""
    name = (host or "").strip().lower().strip("[]")
    if not name:
        return False
    if name in LOOPBACK_HOSTS:
        return True
    return any(name.startswith(prefix) for prefix in _LOOPBACK_SUFFIXES)


def normalize_site_origin(raw: str | None, *, field: str = "Site URL") -> str:
    """Return the canonical form of *raw*, or raise ``ValueError`` with an actionable message.

    The returned value is ``scheme://host[:port]`` with any trailing slash removed. Nothing is
    guessed: a bare hostname, a relative path or an unparseable string is rejected instead of
    being silently upgraded to something the operator did not write.
    """
    text = (raw or "").strip().strip('"').strip("'").strip()
    if not text:
        raise ValueError(f"{field} is not set. Set it to the public origin, e.g. https://example.com.")

    try:
        parts = urlsplit(text)
    except ValueError as exc:  # pragma: no cover - urlsplit rarely raises
        raise ValueError(f"{field} is not a valid URL: {exc}") from exc

    scheme = (parts.scheme or "").lower()
    if scheme not in _HTTP_SCHEMES:
        raise ValueError(
            f"{field} must start with http:// or https:// (got {text!r})."
        )
    if not parts.hostname:
        raise ValueError(f"{field} has no hostname: {text!r}.")
    if parts.username or parts.password:
        raise ValueError(f"{field} must not contain credentials.")
    if parts.query:
        raise ValueError(f"{field} must be an origin only; remove the query string.")
    if parts.fragment:
        raise ValueError(f"{field} must be an origin only; remove the fragment.")
    if parts.path not in ("", "/"):
        raise ValueError(
            f"{field} must be an origin only (scheme, host and optional port). "
            f"Remove the path {parts.path!r}."
        )

    host = parts.hostname.lower()
    port = f":{parts.port}" if parts.port else ""
    return f"{scheme}://{host}{port}"


def require_public_origin(
    raw: str | None, *, environment: str, field: str = "Site URL"
) -> str:
    """``normalize_site_origin`` plus the production rules.

    In production the result must be ``https`` and must not be a loopback address, because
    either would be published as the site's canonical URL. Development keeps accepting
    ``http://localhost:3000``, which is the correct value there and must stay convenient.
    """
    origin = normalize_site_origin(raw, field=field)
    in_production = (environment or "").strip().lower() in {"production", "prod"}

    host = urlsplit(origin).hostname or ""
    if is_loopback_host(host):
        if in_production:
            raise ValueError(
                f"{field} points at loopback ({host}), which would be published as the site's "
                f"canonical URL. Set it to the deployed HTTPS origin."
            )
        return origin
    if in_production and not origin.startswith("https://"):
        raise ValueError(
            f"{field} must use https:// in production; plain http would be published as the "
            f"canonical URL."
        )
    return origin
