"""Find the sentence on an official page that actually supports a claimed figure.

**Why this exists.** The first preparation stored ``text[:600]`` as the "excerpt". On every real
institutional page those 600 characters are the masthead, a cookie banner and a menu, so a reviewer
was handed navigation as if it were evidence: 0 of 73 prepared facts had their supporting sentence
inside the captured excerpt. Traceability was intact — URL, HTTP 200, content and text fingerprints
— but a reviewer still had to open the page and hunt for the number.

**What it does.** Strips the furniture a page wraps around its content (``nav``, ``header``,
``footer``, ``aside``, ``form``, menus, cookie/consent blocks) and returns the *sentence or short
paragraph* containing the claimed value, with enough surrounding text that the quotation cannot
mislead, plus the section it came from.

**What it refuses to do.** It does not paraphrase, summarise or synthesise. If the value is not on
the page it returns ``NOT_FOUND`` with no excerpt; if the value appears only inside navigation or a
cookie banner it returns ``BOILERPLATE_ONLY`` with no excerpt. A missing excerpt is a fact about the
page, and inventing text here would put words in an institution's mouth — the one thing an evidence
pipeline must never do.

Everything is deterministic: the same HTML and value always produce the same excerpt, location and
fingerprint, so a reviewer can re-run it and land on the same sentence.
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from html.parser import HTMLParser
from typing import List, Optional, Sequence, Tuple

#: Containers that never carry admissions content on the pages this platform reads.
SKIP_TAGS = frozenset({
    "script", "style", "noscript", "svg", "head", "title", "meta", "link",
    "nav", "header", "footer", "aside", "form", "iframe", "button", "select",
    "option", "textarea", "input", "menu", "template", "figure", "picture",
})

#: Elements that start a new block of prose.
BLOCK_TAGS = frozenset({
    "p", "li", "div", "section", "article", "td", "th", "dd", "dt", "blockquote",
    "figcaption", "main", "h1", "h2", "h3", "h4", "h5", "h6", "br", "tr",
})

HEADING_TAGS = frozenset({"h1", "h2", "h3", "h4", "h5", "h6"})

#: Void elements: they open and close in one tag, so they must never unbalance the skip stack.
VOID_TAGS = frozenset({"meta", "link", "input", "br", "img", "hr", "source", "area", "base",
                       "col", "embed", "param", "track", "wbr"})

#: Furniture that survives a tag-based strip because it sits in a plain ``div``. These are
#: *phrases*, matched on word boundaries: a bare word like "search" also matches "research" and
#: would discard a genuine requirement paragraph as navigation - measured, not hypothetical.
BOILERPLATE_PHRASES: Tuple[str, ...] = (
    "we use cookies", "accept all", "all rights reserved", "privacy policy", "terms of use",
    "sign in", "sign-in", "log in", "skip to", "skip navigation", "back to top", "follow us",
    "share this", "subscribe to", "newsletter", "enable cookies", "cookie preferences",
    "manage consent", "you are here", "javascript is disabled", "browsealoud",
)

#: Single words that are furniture wherever they appear as words.
BOILERPLATE_WORDS: Tuple[str, ...] = ("cookie", "cookies", "consent", "breadcrumb")

#: Outcomes. A reviewer sees one of these before any text.
EXTRACTED = "EXTRACTED"
NOT_FOUND = "NOT_FOUND"
BOILERPLATE_ONLY = "BOILERPLATE_ONLY"
NO_CONTENT = "NO_CONTENT"

_MIN_BLOCK = 25          # a block shorter than this is a label, not prose
_CONTEXT = 220           # characters of context on each side of the value
_MAX_EXCERPT = 700       # never hand a reviewer an essay


@dataclass
class Block:
    """One run of text, with the heading trail that led to it."""

    text: str
    headings: Tuple[str, ...] = ()
    tag: str = "p"
    order: int = 0
    boilerplate: bool = False


#: Countries that appear as section headings in country-specific requirement tables. A passage under
#: one of these is evidence about *that* country's applicants and nothing else - attributing it to an
#: unscoped or Bangladeshi claim is the single most damaging mistake this pipeline could make.
DEFAULT_COUNTRIES: Tuple[str, ...] = (
    "Bangladesh", "India", "Pakistan", "Nepal", "Sri Lanka", "China", "Nigeria", "Ghana", "Kenya",
    "Malaysia", "Indonesia", "Vietnam", "Thailand", "South Korea", "Korea", "Japan", "Turkey",
    "Iran", "Iraq", "Saudi Arabia", "United Arab Emirates", "Qatar", "Kuwait", "Oman", "Bahrain",
    "Egypt", "Morocco", "South Africa", "Brazil", "Mexico", "Colombia", "United States", "Canada",
    "Australia", "New Zealand", "United Kingdom", "Ireland", "Germany", "France", "Italy", "Spain",
    "Netherlands", "Belgium", "Sweden", "Norway", "Denmark", "Finland", "Poland", "Hungary",
    "Romania", "Bulgaria", "Greece", "Portugal", "Austria", "Switzerland", "Czech Republic",
    "Slovenia", "Slovakia", "Croatia", "Serbia", "Ukraine", "Russia", "Kazakhstan", "Singapore",
    "Hong Kong", "Taiwan", "Philippines", "Myanmar", "Cambodia", "Mongolia", "Jordan", "Lebanon",
    "Israel", "Kazakhstan", "Uzbekistan", "Azerbaijan", "Georgia", "Armenia", "Cyprus", "Malta",
)

BANGLADESH = "Bangladesh"

#: Headings that describe *what* a section is about rather than *who* it is for. Anything else in a
#: heading, on a page built as a country-by-country table, is a scope label.
GENERIC_HEADINGS = frozenset({
    "entry requirements", "english requirements", "english language requirements",
    "undergraduate", "postgraduate", "postgraduate research", "top-up", "foundation",
    "academic requirements", "english language", "admissions", "requirements", "overview",
    "fees", "tuition", "scholarships", "how to apply", "apply", "contact", "country",
    "your country", "international students", "general", "other qualifications", "notes",
    "undergraduate entry requirements", "postgraduate entry requirements", "read more",
})

#: A page is treated as a per-group table when it carries this many short scope labels. Measured on
#: the pages this pipeline reads: ordinary admissions pages carry 3-15 labels ("Admission
#: Requirements", "Language Requirement", ...), while Coventry's country table carries 117. A low
#: threshold turned an ordinary university page into a "sectioned" one and hid its real requirement
#: from the comparison, so the boundary sits well above every ordinary page observed.
_SECTIONED_PAGE_THRESHOLD = 25


@dataclass
class Excerpt:
    """The result of looking for one value on one page."""

    status: str
    excerpt: Optional[str] = None
    location: Optional[str] = None
    offset: Optional[int] = None
    text_hash: Optional[str] = None
    candidates: int = 0
    blocks: int = 0
    detail: Optional[str] = None
    quote: Optional[str] = None
    #: The country whose section the passage sits in, if the page is organised by applicant country.
    scope: Optional[str] = None

    @property
    def found(self) -> bool:
        return self.status == EXTRACTED

    @property
    def reason(self) -> str:
        """A short, stable explanation for a reviewer when there is no excerpt."""
        return self.detail or self.status.lower()

    def as_dict(self) -> dict:
        return {
            "status": self.status, "excerpt": self.excerpt, "location": self.location,
            "offset": self.offset, "text_hash": self.text_hash, "scope": self.scope,
            "candidates": self.candidates, "blocks": self.blocks, "detail": self.detail,
        }


class _Reader(HTMLParser):
    """Walk a page in document order, keeping prose and the heading trail that precedes it."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.blocks: List[Block] = []
        self._skip_stack: List[str] = []
        self._buffer: List[str] = []
        self._headings: List[str] = []
        self._tag_stack: List[str] = []
        self._current_heading: Optional[str] = None

    # -- helpers
    def _flush(self, tag: str = "p") -> None:
        text = re.sub(r"\s+", " ", "".join(self._buffer)).strip()
        self._buffer = []
        if not text:
            return
        self.blocks.append(Block(text=text, headings=tuple(self._headings), tag=tag,
                                 order=len(self.blocks),
                                 boilerplate=_looks_like_boilerplate(text)))

    def _push_heading(self, text: str, level: int) -> None:
        self._headings = self._headings[: max(0, level - 1)]
        while len(self._headings) < level - 1:
            self._headings.append("")
        self._headings.append(text)
        self._headings = [h for h in self._headings if h]

    # -- parser hooks
    def handle_starttag(self, tag: str, attrs) -> None:
        if tag in SKIP_TAGS:
            # ``<meta>`` has no end tag; counting it would leave the rest of the page skipped.
            if tag not in VOID_TAGS:
                self._skip_stack.append(tag)
            return
        if self._skip_stack:
            return
        if tag in BLOCK_TAGS or tag in HEADING_TAGS:
            self._flush(tag)
        if tag in HEADING_TAGS:
            self._current_heading = tag

    def handle_startendtag(self, tag: str, attrs) -> None:
        if tag in BLOCK_TAGS:
            self._flush(tag)

    def handle_endtag(self, tag: str) -> None:
        if tag in SKIP_TAGS:
            if self._skip_stack and self._skip_stack[-1] == tag:
                self._skip_stack.pop()
            elif tag in self._skip_stack:
                # Tolerate sloppy markup that closes a skipped container out of order.
                self._skip_stack.remove(tag)
            return
        if self._skip_stack:
            return
        if tag in HEADING_TAGS and self._current_heading == tag:
            text = re.sub(r"\s+", " ", "".join(self._buffer)).strip()
            if text:
                self._push_heading(text, int(tag[1]))
                self.blocks.append(Block(text=text, headings=tuple(self._headings), tag=tag,
                                         order=len(self.blocks)))
            self._buffer = []
            self._current_heading = None
            return
        if tag in BLOCK_TAGS:
            self._flush(tag)

    def handle_data(self, data: str) -> None:
        if self._skip_stack or not data.strip():
            return
        self._buffer.append(data)

    def close(self) -> None:                      # noqa: D102 - final flush
        super().close()
        self._flush()


def _looks_like_boilerplate(text: str) -> bool:
    """Furniture is recognised by what it says, never by how long it is.

    An earlier version also treated any block under four words as boilerplate, which silently
    discarded real content: on one university page it dropped 90% of the page's text (8241
    characters reduced to 838) because the requirements sat in short list items. Length is a
    *preference* when choosing a passage, not evidence that a passage is furniture.
    """
    lowered = text.lower()
    if any(phrase in lowered for phrase in BOILERPLATE_PHRASES):
        return True
    return any(re.search(rf"\b{re.escape(word)}\b", lowered) for word in BOILERPLATE_WORDS)


def blocks(html: str) -> List[Block]:
    """Prose blocks of a page in document order (navigation and furniture excluded)."""
    if not html:
        return []
    reader = _Reader()
    try:
        reader.feed(html)
        reader.close()
    except Exception:                       # noqa: BLE001 - a broken page must not raise
        return reader.blocks
    return reader.blocks


def text_fingerprint(blocks_: Sequence[Block]) -> Optional[str]:
    """Fingerprint of the *prose* the excerpt was taken from. Reproducible from the same page."""
    text = "\n".join(b.text for b in blocks_ if not b.boilerplate)
    return hashlib.sha256(text.encode("utf-8", "ignore")).hexdigest() if text else None


def _value_pattern(value: str) -> str:
    """Match a claimed value as a token, not as a fragment of a longer number.

    ``6`` must not match inside ``6.5`` or ``16000``; ``6.5`` must not match inside ``16.5``.
    """
    escaped = re.escape(value.strip())
    # Reject a fragment of a longer number ("6" inside "16000", "6.5" inside "16.5") while still
    # matching a value the sentence ends on ("...an overall score of 7.5.").
    return rf"(?<![\d.,]){escaped}(?!\d)(?!\.\d)"


def _sentence_around(text: str, start: int, end: int, context: int = _CONTEXT) -> str:
    """The sentence containing the value, widened to neighbouring sentences then bounded."""
    lo = max(0, start - context)
    hi = min(len(text), end + context)
    if lo > 0:
        boundary = max(text.rfind(". ", lo, start), text.rfind("\n", lo, start))
        if boundary != -1:
            lo = boundary + 1
    if hi < len(text):
        boundary = text.find(". ", end, hi)
        if boundary != -1:
            hi = boundary + 1
    quote = text[lo:hi].strip()
    if len(quote) > _MAX_EXCERPT:
        half = (_MAX_EXCERPT - (end - start)) // 2
        lo = max(0, start - half)
        hi = min(len(text), end + half)
        quote = text[lo:hi].strip()
    return quote


def _is_scope_label(heading: str) -> bool:
    """A short heading that is not a generic admissions heading behaves as a section label."""
    text = (heading or "").strip()
    if not text or text.lower() in GENERIC_HEADINGS:
        return False
    if re.search(r"\d", text) or len(text.split()) > 4:
        return False
    return True


def page_is_sectioned(page: Sequence[Block]) -> bool:
    """True when a page is organised as many small per-group sections (a country table)."""
    labels = {h for b in page for h in b.headings if _is_scope_label(h)}
    return len(labels) >= _SECTIONED_PAGE_THRESHOLD


def section_scope(headings: Sequence[str], countries: Sequence[str],
                  *, sectioned: bool = False) -> Optional[str]:
    """The country a block sits under, when the page groups requirements by applicant country.

    A known country name is reported as itself. An unknown label on a sectioned page is reported as
    ``SECTION:<label>`` rather than as *no scope*: a list of countries will never be complete, and
    "unscoped" would let a passage about one country's applicants support a general claim. Saying
    "this is one section of a per-country table, called Albania" is true and checkable; saying
    nothing is not.
    """
    for heading in reversed(list(headings)):
        lowered = heading.lower()
        for country in countries:
            if re.search(rf"\b{re.escape(country.lower())}\b", lowered):
                return country
    if sectioned:
        for heading in reversed(list(headings)):
            if _is_scope_label(heading):
                return f"SECTION:{heading.strip()}"
    return None


def extract_excerpt(html: str, value: str, *, context: int = _CONTEXT,
                    countries: Sequence[str] = DEFAULT_COUNTRIES) -> Excerpt:
    """Find the passage of ``html`` that supports ``value``.

    Returns ``EXTRACTED`` with a bounded quotation and its section, or an explicit failure
    (``NOT_FOUND`` / ``BOILERPLATE_ONLY`` / ``NO_CONTENT``) with no text at all.
    """
    value = (value or "").strip()
    if not value:
        return Excerpt(status=NO_CONTENT, detail="no value to look for")
    page = blocks(html)
    if not page:
        return Excerpt(status=NO_CONTENT, detail="no prose on the page")
    fingerprint = text_fingerprint(page)
    pattern = re.compile(_value_pattern(value))

    matches: List[Tuple[bool, int, Block, re.Match]] = []
    for block in page:
        if len(block.text) < 3:
            continue
        for match in pattern.finditer(block.text):
            matches.append((block.boilerplate, len(block.text), block, match))

    usable = [(length, block, match) for boiler, length, block, match in matches if not boiler]
    if not usable:
        status = BOILERPLATE_ONLY if matches else NOT_FOUND
        detail = ("the value appears only in navigation or a banner"
                  if matches else f"the page does not state {value}")
        return Excerpt(status=status, text_hash=fingerprint, candidates=len(matches),
                       blocks=len(page), detail=detail)

    # Prefer a passage with enough prose to quote; among those the most specific one; the earliest
    # on a tie. A bare label ("IELTS 6.0") is only used if nothing fuller carries the value.
    usable.sort(key=lambda item: (item[0] < _MIN_BLOCK, item[0], item[1].order))
    _, block, match = usable[0]
    quote = _sentence_around(block.text, match.start(), match.end(), context)
    location = " > ".join(h for h in block.headings if h) or "(no heading)"
    location = f"{location} · block {block.order + 1} of {len(page)}"
    scope = section_scope(block.headings, countries, sectioned=page_is_sectioned(page))
    return Excerpt(status=EXTRACTED, excerpt=quote, location=location, offset=match.start(),
                   text_hash=fingerprint, candidates=len(usable), blocks=len(page),
                   quote=value, scope=scope)
