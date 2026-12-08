"""Read a requirement statement as structured facts, not as one number.

**Why this exists.** A catalogue value of "IELTS 6.0" and a page that says *"IELTS 6.5, with no band
below 6.0"* look like a match to a text search and mean different things: 6.5 is the overall score
required and 6.0 is the floor for any single band. Extracting the wrong one would tell a student they
qualify when they do not — and it was about to happen to three institutions at once:

    UTA         page: "For IELTS, we require a minimum score of 6.5"        catalogue: 6.0
    Trent       page: "6.5, with no band below 6.0"                         catalogue: 6.0
    TRU         page: "IELTS of at least 6.5 with no bands below 6.0"       catalogue: 6.0

So a requirement is parsed into distinct facts: the **overall** score, the **minimum band**, the test,
the scale when a test is reported on more than one (TOEFL "4 on the 6 point scale or a 79 on the 120
point scale"), and the heading that says whose requirement it is.

Nothing here decides whether a student is eligible, and nothing here approves a claim. It converts a
sentence into the facts that sentence actually states, so a person can check them.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import List, Optional, Sequence, Tuple

from app.services.evidence_excerpt import Block

#: Test names as they appear at the start of a table row or in a sentence.
TEST_NAMES: Tuple[Tuple[str, Tuple[str, ...]], ...] = (
    ("IELTS", ("ielts",)),
    ("TOEFL", ("toefl", "toefl ibt", "toefl ibt special home edition")),
    ("Duolingo", ("duolingo", "duolingo english test")),
    ("PTE", ("pearson pte", "pte academic", "pte")),
    ("Cambridge", ("cambridge", "c1 advanced", "cae")),
    ("CAEL", ("cael",)),
    ("LanguageCert", ("languagecert", "lca")),
    ("Oxford ELLT", ("oxford english language level test", "ellt")),
)

#: "no band below 6.0", "no individual band below 6.0", "minimum of 4.0 in writing", "no sub-score
#: below 169" - a floor on a *component*, which is not the overall requirement.
BAND_PATTERNS = (
    r"no\s+(?:individual\s+)?(?:band|bands|sub-?score|component|components)\s+(?:below|under|lower than)\s*(\d+(?:\.\d+)?)",
    r"(?:minimum|min\.?)\s+(?:component|band|sub-?score)\s*(?:score)?\s*(?:of\s+)?(\d+(?:\.\d+)?)",
    r"(?:minimum|min\.?)\s+(?:of\s+)?(\d+(?:\.\d+)?)\s+(?:in|for)\s+(?:writing|reading|listening|speaking|each|every|any)",
    r"(\d+(?:\.\d+)?)\s+(?:minimum\s+)?(?:in|for)\s+(?:writing|reading|listening|speaking)\s*(?:score)?",
    r"minimum\s+(?:writing|reading|listening|speaking)\s+score\s+of\s+(\d+(?:\.\d+)?)",
)

#: The overall requirement, in the forms these pages use.
OVERALL_PATTERNS = (
    # "6.0 overall", "6.5 overall score"
    r"(\d+(?:\.\d+)?)\s*(?:overall|in\s+total)",
    # "overall score of 7.5", "a total of 7.5"
    r"(?:overall|total)\s*(?:score)?\s*(?:of|:)?\s*(\d+(?:\.\d+)?)",
    # "minimum score of 6.5", "a minimum overall score of 6.5"
    r"minimum\s+(?:overall\s+)?(?:score|of)\s*(?:of)?\s*(\d+(?:\.\d+)?)",
    # "at least 6.5", "a minimum of 6.5"
    r"(?:at\s+least|a\s+minimum\s+of)\s+(\d+(?:\.\d+)?)",
    # "a score of 4.5 or higher"
    r"a\s+score\s+of\s+(\d+(?:\.\d+)?)",
    # "86 IBT"
    r"(\d+(?:\.\d+)?)\s*IBT",
    # "6.5, with no band below 6.0" (a bare leading number)
    r"^\s*(\d+(?:\.\d+)?)\s*(?:,|$|\s+or\s+higher|\s+with|\s+overall)",
)

#: "2026 onwards", "Pre 2026", "Beginning Fall 2025" - requirements that change by intake.
EFFECTIVE_PATTERNS = (
    r"(\d{4}\s+onwards)",
    r"(pre\s*\d{4})",
    r"(beginning\s+(?:fall|spring|summer)\s+\d{4})",
    r"((?:fall|spring|summer)\s+\d{4}\s+and\s+beyond)",
)

#: TOEFL reports two scales at once; both describe one requirement and must stay one fact.
SCALE_PATTERNS = (
    (r"(\d+(?:\.\d+)?)\s+on\s+the\s+(\d+)[- ]point\s+scale", "points"),
    (r"(\d+(?:\.\d+)?)\s+on\s+the\s+(\d+)\s+point\s+scale", "points"),
)

GPA_PATTERNS = (
    r"(?:at\s+least|minimum\s+of|minimum|a)\s+(\d+(?:\.\d+)?)\s*(?:out\s+of\s+(\d+(?:\.\d+)?))?\s*(?:cumulative\s+)?gpa",
    r"gpa\s*(?:of|:)?\s*(\d+(?:\.\d+)?)\s*(?:on\s+a\s+(\d+(?:\.\d+)?)[- ](?:point\s+)?scale)?",
    r"(\d+(?:\.\d+)?)\s*[- ]point\s+scale",
)


#: Published score ranges per test. Measured need: "PTE 28" was the phrase *"within 28 days of your
#: visa expiry"*, and "TOEFL 6.0" was *"on the 6 point scale"*. A value outside the test's own range
#: is not a score, and showing one to a student is worse than showing nothing.
SCORE_RANGES = {
    "IELTS": (4.0, 9.0), "Duolingo": (60.0, 160.0), "PTE": (30.0, 90.0), "CAEL": (40.0, 90.0),
    "Cambridge": (140.0, 230.0), "LanguageCert": (30.0, 100.0), "Oxford ELLT": (3.0, 9.0),
}

#: Contexts that mean the number is a duration or a fee, never a score.
NON_SCORE_CONTEXT = re.compile(
    r"\b(day|days|week|weeks|month|months|visa|expiry|fee|fees|deposit|percent|%)\b", re.I)


def plausible_score(test: str, value: float, *, scale: Optional[str] = None,
                    raw: str = "") -> bool:
    """Is ``value`` a credible score for ``test`` in the context it was found?"""
    if raw and NON_SCORE_CONTEXT.search(raw):
        return False
    if test == "TOEFL":
        low, high = (0.0, 6.0) if (scale is None and 0 < value <= 6) else (40.0, 120.0)
    else:
        low, high = SCORE_RANGES.get(test, (0.0, 1000.0))
    return low <= value <= high


@dataclass
class TestRequirement:
    """One English-test requirement, with its overall score and band floor kept apart."""

    test: str
    overall: Optional[float] = None
    min_band: Optional[float] = None
    scale: Optional[str] = None
    variants: List[str] = field(default_factory=list)
    raw: str = ""
    heading: str = ""
    block_index: Optional[int] = None
    #: "2026 onwards", "Pre 2026", "Beginning Fall 2025" - a requirement that changes by intake must
    #: carry that, or it will be quoted past the date it stopped being true.
    effective: Optional[str] = None

    def as_dict(self) -> dict:
        return {"test": self.test, "overall": self.overall, "min_band": self.min_band,
                "scale": self.scale, "variants": self.variants, "raw": self.raw,
                "heading": self.heading, "block_index": self.block_index,
                "effective": self.effective}


@dataclass
class GpaRequirement:
    """One academic requirement, with the grading scale and its scope kept explicit."""

    value: Optional[float] = None
    scale: Optional[float] = None
    raw: str = ""
    heading: str = ""
    block_index: Optional[int] = None

    def as_dict(self) -> dict:
        return {"value": self.value, "scale": self.scale, "raw": self.raw,
                "heading": self.heading, "block_index": self.block_index}


def _numbers(text: str) -> List[float]:
    return [float(x) for x in re.findall(r"\d+(?:\.\d+)?", text)]


def test_in(text: str) -> Optional[str]:
    lowered = text.lower()
    for name, aliases in TEST_NAMES:
        if any(alias in lowered for alias in aliases):
            return name
    return None


def _find(pattern: str, text: str) -> Optional[float]:
    match = re.search(pattern, text, re.I)
    return float(match.group(1)) if match else None


def split_by_test(text: str) -> List[Tuple[str, str]]:
    """Divide a sentence that names several tests into one segment per test.

    "For TOEFL, we require ... 79 on the 120 point scale. For IELTS, we require a minimum score of
    6.5." is two requirements. Reading it as one would attach TOEFL's number to IELTS.
    """
    lowered = text.lower()
    marks: List[Tuple[int, str]] = []
    for name, aliases in TEST_NAMES:
        for alias in aliases:
            for match in re.finditer(rf"\b{re.escape(alias)}\b", lowered):
                marks.append((match.start(), name))
    if not marks:
        return []
    marks.sort()
    segments: List[Tuple[str, str]] = []
    for position, (start_at, name) in enumerate(marks):
        end_at = marks[position + 1][0] if position + 1 < len(marks) else len(text)
        segment = text[start_at:end_at].strip()
        if segments and segments[-1][0] == name:
            segments[-1] = (name, segments[-1][1] + " " + segment)
        else:
            segments.append((name, segment))
    return segments


def _parse_segment(segment: str, name: str, *, heading: str,
                   block_index: Optional[int]) -> TestRequirement:
    requirement = TestRequirement(test=name, raw=segment.strip(), heading=heading,
                                  block_index=block_index)

    # TOEFL reports two scales at once ("4 on the 6 point scale or a 79 on the 120 point scale").
    # The wider scale is the one students quote, and both are kept as variants of one requirement.
    scales = re.findall(r"(\d+(?:\.\d+)?)\s+on\s+the\s+(\d+)[- ]point\s+scale", segment, re.I)
    if scales:
        primary = max(scales, key=lambda pair: float(pair[1]))
        requirement.overall = float(primary[0])
        requirement.scale = f"{primary[1]}-point"
        requirement.variants = [f"{value}/{scale} points" for value, scale in scales]

    for pattern in BAND_PATTERNS:
        band = _find(pattern, segment)
        if band is not None:
            requirement.min_band = band
            break

    # "IELTS 6.5, with no band below 6.0": the overall score is the number *before* the band clause,
    # and none of the phrase patterns above can see it because the test name precedes it.
    if requirement.overall is None:
        prefix = re.split(r"no\s+(?:individual\s+)?band|with\s+no|minimum|a\s+minimum\s+of",
                          segment, maxsplit=1, flags=re.I)[0]
        candidates = [n for n in _numbers(prefix) if not 1900 <= n <= 2100]
        if candidates:
            requirement.overall = candidates[-1]

    if requirement.overall is None:
        for pattern in OVERALL_PATTERNS:
            overall = _find(pattern, segment)
            if overall is not None and overall != requirement.min_band:
                requirement.overall = overall
                break

    if requirement.overall is None and requirement.min_band is None:
        values = _numbers(segment)
        if len(values) == 1:
            requirement.overall = values[0]
    if requirement.overall is not None and requirement.overall == requirement.min_band:
        requirement.overall = None
    # A four-digit year is a date, not a score. "CAEL ... (starting July 2020)" must not become
    # "CAEL 2020".
    for field_name in ("overall", "min_band"):
        value = getattr(requirement, field_name)
        if value is not None and 1900 <= value <= 2100:
            setattr(requirement, field_name, None)

    for pattern in EFFECTIVE_PATTERNS:
        match = re.search(pattern, segment, re.I)
        if match:
            requirement.effective = " ".join(match.group(1).split())
            break
    return requirement


def parse_test_statements(text: str, *, heading: str = "",
                          block_index: Optional[int] = None) -> List[TestRequirement]:
    """Every English-test requirement a sentence states, one object per test."""
    out = [_parse_segment(segment, name, heading=heading, block_index=block_index)
           for name, segment in split_by_test(text)]
    return [r for r in out if r.overall is not None or r.min_band is not None]


def parse_test_statement(text: str, *, test: Optional[str] = None, heading: str = "",
                         block_index: Optional[int] = None) -> Optional[TestRequirement]:
    """One requirement. When ``test`` is given the text need not name it (a table's value row)."""
    if test is not None:
        requirement = _parse_segment(text, test, heading=heading, block_index=block_index)
        return requirement if (requirement.overall is not None or requirement.min_band is not None) else None
    statements = parse_test_statements(text, heading=heading, block_index=block_index)
    return statements[0] if statements else None


def parse_test_table(blocks: Sequence[Block], *, limit: int = 60) -> List[TestRequirement]:
    """Parse a two-column test/score table: a label block followed by its value block.

    The label and the value are separate blocks on these pages, which is why a value-only search
    cannot tell *which test* a number belongs to. Pairing them keeps the attribution.
    """
    out: List[TestRequirement] = []
    for index, block in enumerate(blocks[:limit]):
        if block.boilerplate:
            continue
        name = test_in(block.text)
        if name is None:
            continue
        value_text = ""
        # A row label is short; its value is the next block that contains a digit.
        if not re.search(r"\d", block.text):
            for following in blocks[index + 1: index + 3]:
                if following.boilerplate:
                    continue
                if re.search(r"\d", following.text):
                    value_text = following.text
                    break
        else:
            value_text = block.text
        statement = f"{block.text} {value_text}".strip()
        requirement = parse_test_statement(statement, test=name,
                                           heading=" > ".join(h for h in block.headings if h),
                                           block_index=block.order)
        if requirement is not None:
            out.append(requirement)
    return out


def parse_gpa(text: str, *, heading: str = "", block_index: Optional[int] = None) -> Optional[GpaRequirement]:
    """Parse a GPA/CGPA requirement, keeping the scale and leaving the qualification scope to the caller."""
    for pattern in GPA_PATTERNS:
        match = re.search(pattern, text, re.I)
        if match:
            value = float(match.group(1))
            scale = float(match.group(2)) if match.lastindex and match.lastindex >= 2 and match.group(2) else None
            return GpaRequirement(value=value, scale=scale, raw=text.strip(), heading=heading,
                                  block_index=block_index)
    return None


def requirement_sentences(blocks: Sequence[Block]) -> List[Tuple[Block, str]]:
    """Blocks that state an English or academic requirement, with the test they name."""
    out: List[Tuple[Block, str]] = []
    for block in blocks:
        if block.boilerplate:
            continue
        name = test_in(block.text)
        if name is not None:
            out.append((block, name))
    return out
