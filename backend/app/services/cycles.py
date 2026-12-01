"""Cycle extraction, normalization and lifecycle derivation (Campaign 23).

Design constraints that shape every function here:

* **No year constants.** Nothing assumes the current, next or any particular academic year. A label
  from 1999 and a label from 2035 take the same path, and adding a new cycle for any year needs no code
  change anywhere.
* **Formats are not forced.** Institutions publish "2026–2027", "2027", "Fall 2027", "Spring 2028",
  "2027 admission round 2", "September 2027 intake", "2027/2028 academic year". Each is recognised on
  its own terms; the official wording is always preserved and normalization is best-effort.
* **No inference.** A missing label stays undetermined. A publication date is never treated as an
  admission cycle. An academic-year label never implies an open window: only stated dates can.
* **Published date is not the admission year.** A document published in 2026 may describe 2027 entry;
  the extractor never assumes otherwise.
"""
from __future__ import annotations

import re
from datetime import date, datetime
from typing import Any, Dict, Optional

# Accepted year range. Deliberately wide and not tied to "now": widening it is a one-line change, but
# the point is that no *cycle* value is ever hardcoded.
#: Any four-digit year a real institution could plausibly publish, not a window that needs
#: widening later. The admission-wording requirement below is what keeps ordinary numbers out.
_YEAR = r"(?:1[89]|2\d|3\d)\d{2}"

_MONTHS = {
    "january": 1, "jan": 1, "february": 2, "feb": 2, "march": 3, "mar": 3, "april": 4, "apr": 4,
    "may": 5, "june": 6, "jun": 6, "july": 7, "jul": 7, "august": 8, "aug": 8,
    "september": 9, "sep": 9, "sept": 9, "october": 10, "oct": 10, "november": 11, "nov": 11,
    "december": 12, "dec": 12,
}

# A bare year is only accepted as a cycle when *admissions* wording is directly beside it. A wide
# window was not enough: measured live, "Coventry University 2030 Group strategy" and "Virtual UD
# Guide 2026" both passed because an unrelated "admission" word sat ninety characters away. The
# rule is now adjacency, and "guide"/"prospectus" are excluded on purpose - a guide's edition year
# is not the admission cycle (Campaign 23) and is the most common false positive there is.
_ADMISSION_CONTEXT = (
    "admission", "admissions", "application", "apply", "applying", "entry", "intake",
    "enrol", "enroll", "recruit", "academic year", "admission cycle", "admissions cycle",
    "募集", "入学",
)
_CONTEXT_BEFORE = re.compile(
    r"(?i)\b(?:admissions?|applications?|apply|applying|entry|intake|enrolment|enrollment|"
    r"academic\s+year|recruitment)\b[^.]{0,24}$")
_CONTEXT_AFTER = re.compile(
    r"(?i)^[^.]{0,24}?\b(?:admissions?|applications?|entry|intake|enrolment|enrollment|"
    r"academic\s+year|recruitment)\b")

# Ordered: the more specific patterns win, so "Fall 2027" is not reduced to a bare year.
_PATTERNS: list[tuple[str, str]] = [
    ("season", rf"\b(fall|autumn|spring|summer|winter)\s+({_YEAR})\b"),
    ("academic_year", rf"\b({_YEAR})\s*[-–—/]\s*({_YEAR})\b"),
    ("round", rf"\b({_YEAR})\s*(?:admission\s*)?round\s*(\d+)\b"),
    ("month_entry", rf"\b({'|'.join(_MONTHS)})\s+({_YEAR})\s*(?:entry|intake|admission)\b"),
    ("intake", rf"\b({_YEAR})\s*(?:entry|intake)\b"),
    ("year_admission", rf"\b(?:admissions?|entry|intake|enrolment|enrollment)\s+(?:for\s+)?({_YEAR})\b"),
    ("year", rf"\b({_YEAR})\b"),
]

_COMPILED = [(name, re.compile(pattern, re.IGNORECASE)) for name, pattern in _PATTERNS]


def _unnormalized_label(text: str) -> list[dict[str, Any]]:
    """An explicitly named cycle we cannot read structurally, preserved word for word."""
    out: list[dict[str, Any]] = []
    for match in _LABELLED_CYCLE.finditer(text):
        label = " ".join(match.group(1).split()).strip()
        if not label or re.search(r"(?:19|20|21)\d{2}", label):
            continue   # a year in the label is read structurally by the patterns above
        out.append({"normalized": None, "format": "UNRECOGNISED", "start_year": None,
                    "end_year": None, "intake": None, "round_label": None,
                    "official_label": label,
                    "evidence_excerpt": _excerpt(text, match.start(), match.end())})
        break
    return out


def normalize_label(label: str) -> Dict[str, Any]:
    """Best-effort structured reading of an official cycle label.

    Returns a dict with at least ``normalized`` (may be None) and the fields the label supports.
    Never raises and never guesses beyond what the text shows.
    """
    text = (label or "").strip()
    if not text:
        return {"normalized": None, "format": None, "start_year": None, "end_year": None,
                "intake": None, "round_label": None}

    for name, pattern in _COMPILED:
        match = pattern.search(text)
        if not match:
            continue
        groups = match.groups()
        if name == "season":
            season, year = groups[0].upper(), int(groups[1])
            season = "FALL" if season == "AUTUMN" else season
            return {"normalized": f"{year}-{season}", "format": "SEASON", "start_year": year,
                    "end_year": year, "intake": season.title(), "round_label": None}
        if name == "academic_year":
            start, end = int(groups[0]), int(groups[1])
            if end == start + 1:  # only a consecutive pair is an academic year
                return {"normalized": f"{start}-{end}", "format": "ACADEMIC_YEAR", "start_year": start,
                        "end_year": end, "intake": None, "round_label": None}
            return {"normalized": None, "format": "AMBIGUOUS_RANGE", "start_year": start,
                    "end_year": end, "intake": None, "round_label": None}
        if name == "round":
            year, rnd = int(groups[0]), int(groups[1])
            return {"normalized": f"{year}-R{rnd}", "format": "ROUND", "start_year": year,
                    "end_year": year, "intake": None, "round_label": f"Round {rnd}"}
        if name == "month_entry":
            month = _MONTHS[groups[0].lower()]
            year = int(groups[1])
            return {"normalized": f"{year}-{month:02d}", "format": "MONTH_INTAKE", "start_year": year,
                    "end_year": year, "intake": f"{groups[0].title()} {year}", "round_label": None}
        if name in ("intake", "year"):
            year = int(groups[0])
            return {"normalized": str(year), "format": "YEAR", "start_year": year, "end_year": year,
                    "intake": None, "round_label": None}

    return {"normalized": None, "format": "UNRECOGNISED", "start_year": None, "end_year": None,
            "intake": None, "round_label": None}


def _labels_in(text: str, *, allow_bare_year: bool = True,
                 question: bool = False) -> list[dict[str, Any]]:
    """Every distinct explicit cycle label in one band of text.

    Only the most specific pattern that matches is used, so "2026-2027" is not also reported as
    the bare years 2026 and 2027. Bare years additionally need admissions wording nearby.
    """
    for name, pattern in _COMPILED:
        if name == "year" and not allow_bare_year:
            # A bare year in page *body* text is not evidence of anything: measured live, a
            # "Tutoring Seminar - 2027" menu item became an admission cycle. In the body only an
            # explicit form (2027 intake, admission 2027, academic year 2027) counts.
            continue
        matches = list(pattern.finditer(text))
        if not matches:
            continue
        if name == "year" and not any(
                _has_admission_context(text, m, question=question) for m in matches):
            # A bare number with no admissions wording is not a cycle. Try nothing weaker; there
            # is nothing weaker than a year.
            continue
        readings: list[dict[str, Any]] = []
        seen: set[str] = set()
        for match in matches:
            if name == "year" and not _has_admission_context(text, match, question=question):
                continue
            label = _widen(text, match)
            reading = normalize_label(label)
            key = reading.get("normalized") or label.lower()
            if key in seen:
                continue
            seen.add(key)
            reading["official_label"] = label
            reading["evidence_excerpt"] = _excerpt(text, match.start(), match.end())
            readings.append(reading)
        if readings:
            return readings
    # Nothing with a year: an explicitly named cycle is still preserved, unnormalized.
    return _unnormalized_label(text)


#: Wording that belongs to the label when it directly follows it ("Fall 2031 Intake").
_LABEL_SUFFIX = re.compile(r"\s*(?:intake|entry|enrolment|enrollment)\b", re.IGNORECASE)

#: An institution may name its cycle without stating a year ("Autumn Term, First Round"). When the
#: page says so explicitly, the wording is preserved verbatim and nothing is normalized: a calendar
#: we cannot read structurally is still a cycle the institution published.
_LABELLED_CYCLE = re.compile(
    r"(?i)(?:admissions?\s+cycle|academic\s+year|admission\s+round|intake)\s*[:\-\u2013]\s*([^.;\n]{3,80})")


def _widen(text: str, match: re.Match[str]) -> str:
    """The matched label plus an immediately following intake/entry word, verbatim.

    Preserving the wording the institution used is the point: "Fall 2031 Intake" is what the page
    says, and the stored label keeps it instead of being shortened to "Fall 2031".
    """
    label = match.group(0).strip()
    suffix = _LABEL_SUFFIX.match(text, match.end())
    if suffix and "intake" not in label.lower() and "entry" not in label.lower():
        label = f"{label} {suffix.group(0).strip()}"
    return label


#: Words a *student* uses to name a cycle, which a page's navigation menu also uses. On a page these
#: are noise ("Virtual UD Guide 2026" was a menu item); in a question they are the whole point
#: ("Is the 2027 guide still valid?"). The two are parsed with different strictness for that reason.
_QUESTION_CONTEXT_BEFORE = re.compile(
    r"(?i)\b(?:admissions?|applications?|apply|applying|entry|intake|enrolment|enrollment|"
    r"academic\s+year|recruitment|guides?|prospectus|brochure|pdf|document)\b[^.]{0,24}$")
_QUESTION_CONTEXT_AFTER = re.compile(
    r"(?i)^[^.]{0,24}?\b(?:admissions?|applications?|entry|intake|enrolment|enrollment|"
    r"academic\s+year|recruitment|guides?|prospectus|brochure)\b")


def _has_admission_context(text: str, match: re.Match[str], window: int = 40,
                           *, question: bool = False) -> bool:
    """Whether admissions wording is *adjacent* to this bare year, not merely on the same page."""
    before = text[max(0, match.start() - window):match.start()]
    after = text[match.end():match.end() + window]
    if question:
        return bool(_QUESTION_CONTEXT_BEFORE.search(before) or _QUESTION_CONTEXT_AFTER.search(after))
    return bool(_CONTEXT_BEFORE.search(before) or _CONTEXT_AFTER.search(after))


def extract_cycle(*texts: Optional[str], question: bool = False) -> Optional[Dict[str, Any]]:
    """Find the explicit cycle label in the supplied official text, or None.

    ``texts`` are tried in priority order (page title and headings first, body text later). A source
    with no explicit label yields None - the cycle stays undetermined rather than defaulting to
    anything. When one band states two different cycles (a page listing "2026-2027" and
    "2027-2028" guides) the reading is flagged ``conflict`` and carries every alternative: the
    caller must queue it for review instead of picking one.
    """
    for index, text in enumerate(texts):
        if not text:
            continue
        # The first band is the page's own title/heading; later bands are body text.
        readings = _labels_in(text, allow_bare_year=(index == 0), question=question)
        if not readings:
            continue
        first = dict(readings[0])
        first["alternatives"] = [r["official_label"] for r in readings[1:]]
        first["conflict"] = len(readings) > 1
        if first["conflict"]:
            # Two labels in one band: no reading may be chosen automatically.
            first["normalized"] = None
            first["format"] = "CONFLICT"
            first["start_year"] = None
            first["end_year"] = None
            first["intake"] = None
            first["round_label"] = None
        return first
    return None


def _excerpt(text: str, start: int, end: int, width: int = 90) -> str:
    left = max(0, start - width)
    right = min(len(text), end + width)
    return " ".join(text[left:right].split())


def lifecycle_from_dates(
    application_opens: Optional[date] = None,
    application_closes: Optional[date] = None,
    *,
    today: Optional[date] = None,
    cycle_ends: Optional[date] = None,
    explicitly_historical: bool = False,
) -> str:
    """Lifecycle from *stated* dates only.

    An academic-year label is not a date and never produces OPEN/CLOSED here. With no dates the answer
    is UNDETERMINED (or HISTORICAL when the official source says so).
    """
    if explicitly_historical:
        return "HISTORICAL"
    now = today or date.today()
    if application_opens and application_closes:
        if now < application_opens:
            return "UPCOMING"
        if now > application_closes:
            return "CLOSED"
        return "OPEN"
    if application_closes and now > application_closes:
        return "CLOSED"
    if cycle_ends and now > cycle_ends:
        return "HISTORICAL"
    return "UNDETERMINED"


def is_newer(candidate: Dict[str, Any], current: Dict[str, Any]) -> bool:
    """Whether one cycle reading is newer than another, without any reference to "now".

    Compares structured years first, then intake/round labels, then the normalized string. Returns
    False when either side has no comparable structure: an undated source is never "newer".
    """
    def key(item: Dict[str, Any]) -> tuple:
        return (item.get("start_year") or 0, item.get("end_year") or 0,
                item.get("round_label") or "", item.get("intake") or "")

    if not candidate.get("start_year") or not current.get("start_year"):
        return False
    return key(candidate) > key(current)


def latest(cycles: list[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """The newest reading by structure alone — no hardcoded year, no assumption about "current"."""
    dated = [c for c in cycles if c.get("start_year")]
    if not dated:
        return None
    return max(dated, key=lambda c: (c.get("start_year"), c.get("end_year") or 0,
                                     c.get("round_label") or ""))


def parse_date(value: Optional[str]) -> Optional[date]:
    """Parse an explicit calendar date from official text; None when it is not a full date."""
    if not value:
        return None
    for fmt in ("%Y-%m-%d", "%d %B %Y", "%d %b %Y", "%B %d, %Y", "%b %d, %Y"):
        try:
            return datetime.strptime(value.strip(), fmt).date()
        except ValueError:
            continue
    return None


# ------------------------------------------------------------------ page text bands
_TAG = re.compile(r"(?is)<(script|style|noscript)[^>]*>.*?</\1>")
#: Removed from the *body* band only: the title is read on its own, and leaving it in the body
#: made a title line look like body evidence (it is still evidence, just not body evidence).
_HEAD = re.compile(r"(?is)<(head|title)[^>]*>.*?</\1>")
_BLOCK_TAG = re.compile(r"(?i)</?(?:p|div|li|tr|h[1-6]|br|section|article|header|footer)[^>]*>")
_HEADING = re.compile(r"(?is)<h[1-3][^>]*>(.*?)</h[1-3]>")
_TITLE = re.compile(r"(?is)<title[^>]*>(.*?)</title>")
_ANY_TAG = re.compile(r"(?s)<[^>]+>")


def _text_of(fragment: str) -> str:
    return " ".join(_ANY_TAG.sub(" ", fragment or "").split())


def html_bands(html: str, *, limit: int = 40_000) -> tuple[str, str]:
    """Title+headings and body text from an HTML page, bounded.

    The headline band is the only place a cycle label is read without further context: a page's
    own heading is the institution saying what the page is. A year anywhere else has to sit next
    to admissions wording (see ``_has_admission_context``) before it counts.
    """
    raw = (html or "")[:limit]
    raw = _TAG.sub(" ", raw)
    title = " ".join(_text_of(m.group(1)) for m in _TITLE.finditer(raw))
    headings = " ".join(_text_of(m.group(1)) for m in _HEADING.finditer(raw))
    headline = " — ".join(part for part in (title, headings) if part)
    body_source = _HEAD.sub(" ", raw)
    body = " ".join(_BLOCK_TAG.sub(" ", _ANY_TAG.sub(" ", body_source)).split())
    return headline[:2_000], body[:20_000]


# --------------------------------------------------------------- application windows
_DATE_TEXT = r"(?:\d{1,2}\s+[A-Za-z]{3,9}\.?\s+\d{4}|[A-Za-z]{3,9}\.?\s+\d{1,2},?\s+\d{4}|\d{4}-\d{2}-\d{2})"
_WINDOW = re.compile(
    rf"(?i)(?:application|applications|apply|applying|entry|submission)[^.\n]{{0,60}}?"
    rf"(?P<open>{_DATE_TEXT})\s*(?:-|–|—|to|until|through|〜|~)\s*(?P<close>{_DATE_TEXT})"
)
_DEADLINE = re.compile(
    rf"(?i)(?:application\s+deadline|deadline\s+for\s+applications?|apply\s+by|applications?\s+close[sd]?"
    rf"(?:\s+on)?)[^.\n\d]{{0,40}}(?P<close>{_DATE_TEXT})"
)


def application_window(text: Optional[str]) -> Dict[str, Optional[date]]:
    """Opening and closing dates *only when the source states them*.

    An academic-year label is never an application window, and a missing window stays empty: the
    caller records nothing rather than filling the gap.
    """
    out: Dict[str, Optional[date]] = {"application_opens": None, "application_closes": None}
    if not text:
        return out
    window = _WINDOW.search(text)
    if window:
        out["application_opens"] = parse_date(window.group("open"))
        out["application_closes"] = parse_date(window.group("close"))
    if out["application_closes"] is None:
        deadline = _DEADLINE.search(text)
        if deadline:
            out["application_closes"] = parse_date(deadline.group("close"))
    return out


def window_matches_cycle(reading: Optional[Dict[str, Any]],
                         window: Dict[str, Optional[date]]) -> bool:
    """Whether a stated application window plausibly belongs to this cycle.

    A page often states several dates (a scholarship deadline, a results day, last year's intake).
    Attaching the wrong one to a cycle is worse than recording none, so a window more than two years
    away from the cycle's own years is not adopted - the cycle is still queued, and a reviewer sets
    the dates from the source. This is a plausibility guard, not a way to infer a date.
    """
    if not reading or not reading.get("start_year"):
        return True
    start = int(reading["start_year"])
    end = int(reading.get("end_year") or start)
    years = [d.year for d in (window.get("application_opens"), window.get("application_closes"))
             if d is not None]
    return all(start - 2 <= year <= end + 1 for year in years)


def cycle_key(reading: Dict[str, Any]) -> str:
    """A stable identity for a cycle reading, used to dedupe monitoring candidates.

    Structure first (year, intake, round); the official wording is the fallback so two sources
    that word the same cycle differently are not treated as one.
    """
    if reading.get("start_year"):
        parts = [str(reading.get("start_year")), str(reading.get("end_year") or ""),
                 str(reading.get("intake") or ""), str(reading.get("round_label") or "")]
        return "|".join(p for p in parts if p)
    return (reading.get("official_label") or "").strip().lower()


def describe(reading: Optional[Dict[str, Any]]) -> str:
    """A short human reading of a cycle, for an answer that must not overstate it."""
    if not reading:
        return "cycle not confirmed"
    label = reading.get("official_label") or reading.get("normalized") or ""
    return label or "cycle not confirmed"
