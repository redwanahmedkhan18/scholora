"""A bounded, dependency-free reader for the text of an official PDF (Campaign 23).

Admissions guides are published as PDFs, and a guide's own first page is where the institution states
the cycle ("Admissions Guide for International Applicants 2027-2028"). Without reading it, cycle
detection would depend on the URL or the filename - exactly what the campaign forbids.

This is deliberately small and conservative:

* only the standard library (``zlib``), so no paid service and no new dependency;
* uncompressed and FlateDecode streams only - a PDF that uses another filter yields no text rather
  than a guess;
* a hard cap on streams, bytes and output, so a hostile document cannot exhaust the worker;
* text is returned as plain data. Nothing in a downloaded document is ever treated as an
  instruction - it is parsed as a string and nothing else.
"""
from __future__ import annotations

import re
import zlib

MAX_STREAMS = 400
MAX_STREAM_BYTES = 2_000_000
MAX_OUTPUT = 20_000

_STREAM = re.compile(rb"stream\r?\n(.*?)\r?\nendstream", re.DOTALL)
# Text-showing operators: (literal) Tj and [(part) -20 (part)] TJ.
_TEXT_OP = re.compile(rb"\((?:\\.|[^\\()])*\)\s*Tj|\[(?:[^\[\]]|\\.)*\]\s*TJ")
_LITERAL = re.compile(rb"\((?:\\.|[^\\()])*\)")
_ESCAPE = re.compile(rb"\\([nrtbf()\\]|[0-7]{1,3})")


def _unescape(raw: bytes) -> str:
    out = raw[1:-1]
    out = _ESCAPE.sub(lambda m: _escape_char(m.group(1)), out)
    try:
        return out.decode("utf-8", errors="replace")
    except Exception:                       # noqa: BLE001 - never fail on a hostile document
        return out.decode("latin-1", errors="replace")


def _escape_char(token: bytes) -> bytes:
    special = {b"n": b"\n", b"r": b"\r", b"t": b"\t", b"b": b"\b", b"f": b"\f",
               b"(": b"(", b")": b")", b"\\": b"\\"}
    if token in special:
        return special[token]
    try:
        return bytes([int(token, 8)])
    except ValueError:
        return b""


def extract_text(data: bytes, *, limit: int = MAX_OUTPUT) -> str:
    """The visible text of a PDF, best effort, never raising. Empty when unreadable."""
    if not data or b"%PDF" not in data[:1024]:
        return ""
    pieces: list[str] = []
    total = 0
    for index, raw in enumerate(_STREAM.finditer(data)):
        if index >= MAX_STREAMS or total >= limit:
            break
        stream = raw.group(1)
        if len(stream) > MAX_STREAM_BYTES:
            continue
        content = _decompress(stream)
        if not content:
            continue
        for group in _TEXT_OP.findall(content):
            text = "".join(_unescape(lit) for lit in _LITERAL.findall(group))
            if not text.strip():
                continue
            pieces.append(text)
            total += len(text)
            if total >= limit:
                break
    return " ".join(" ".join(pieces).split())[:limit]


def _decompress(stream: bytes) -> bytes:
    if b"Tj" not in stream and b"TJ" not in stream:
        # Try the compressed form first: most real documents never store text uncompressed.
        try:
            inflated = zlib.decompress(stream)
        except zlib.error:
            return b""
        return inflated if (b"Tj" in inflated or b"TJ" in inflated) else b""
    return stream
