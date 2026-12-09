"""Grounded assistant (§64-§66).

Tool-calling over the structured database ONLY. If a fact is not in the verified
database the assistant refuses to guess. An LLM key is optional: without it the
service returns deterministic, templated answers built from retrieved rows.
"""
from __future__ import annotations

import re
from dataclasses import replace
from typing import Any, Callable, Dict, List, Optional

from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session, selectinload

from app.core import academic_year as academic_year_mod
from app.core import verification_policy as policy
from app.models.education import Country, Professor, Program, Scholarship, University
from app.services import admissions as admissions_service
from app.services import bangladesh, costing, destinations, matching, scoping
from app.services import cycles as cycles_mod

UNAVAILABLE_MESSAGE = (
    "Verified information is currently unavailable. Please confirm this requirement with the "
    "university or a counselor before applying."
)

INTENTS = [
    # Specific intents come before broad ones: the loop returns the first match, and a question
    # like "what IELTS score do I need at X University" contains "university" too. Before this
    # ordering it fell through to find_university (or to `general`, where no tool runs at all)
    # and the student got no English requirement even when one was recorded.
    #
    # An admissions-cycle question is about *which year a source belongs to*, so it is decided
    # before every resource question: "Is this the 2027-2028 admissions guide?" must not be
    # answered with a list of universities, and "what is the application closing date?" must not
    # be answered as a programme intake (Campaign 23).
    ("admissions_cycle", ["admissions cycle", "admission cycle", "academic year", "cycle covers",
                          "which cycle", "what cycle", "cycle does", "cycle is", "cycle for",
                          "cycle", "admissions guide", "admission guide", "application guide",
                          "guidebook", "application window",
                          # "applications open / are open" moved to application_availability in
                          # Campaign 77: "are applications open?" is an availability question, while
                          # "when does the application window close?" is still a cycle question.
                          "application opens", "applications close", "applications closed",
                          "closing date", "opening date", "deadline passed", "deadline still valid",
                          # A comparison is only a *cycle* comparison when it compares cycles,
                          # guides or years: "compare the 2027 and 2026 guides" is, while "compare
                          # Glasgow and Coventry tuition" is a tuition question. See _CYCLE_COMPARE.
                          "newer than", "which is newer",
                          "historical", "is this the", "this document", "this pdf", "this page for",
                          "previous cycle", "previous guide", "next cycle", "newest guide",
                          "newest admissions", "latest admissions", "latest guide", "newer than",
                          "guide historical", "which year", "what year", "current guide",
                          "superseded", "published its", "published a new", "still valid",
                          "admission year", "opened applications", "opening applications",
                          "has opened"]),
    # Campaign 75. Visa and immigration permission is a decision of a government, not of a
    # university: it is a separate intent, answered separately, and never inferred from admission.
    ("visa", ["visa", "immigration", "student visa", "study permit", "residence permit", "cas number",
              "i-20", "i20", "brp", "embassy", "tier 4", "right to remain"]),
    # Campaign 77. "Can I apply?" is an availability question with an eligibility question attached,
    # and the two must not be merged: a paused route is not a rejection and an open route is not an
    # offer. Placed before the resource intents so "can I still apply for X" is not answered with a
    # programme list.
    ("application_availability", ["can i still apply", "am i able to apply", "can i apply now",
                                  "is it too late", "too late to apply", "still accepting",
                                  "accepting applications", "applications open", "is it open",
                                  "recruitment paused", "recruitment is paused", "is recruitment",
                                  "should i apply now", "when can i apply", "can i submit",
                                  "is the intake open", "intake open", "paused intakes",
                                  "suspended intake", "campus paused"]),
    ("english_requirements", ["ielts", "toefl", "pte", "duolingo", "english language",
                             "english requirement", "english test", "band score",
                             "medium of instruction", "english proficiency"]),
    ("tuition", ["tuition", "cost", "fee", "fees", "budget", "expense", "living cost",
                 "how much"]),
    # "can a Bangladeshi student apply ... after HSC" is an eligibility question, not a request
    # for the institution's address: without these words it routed to find_university and the
    # student was shown a campus address in reply to a question about whether they could apply.
    # Campaign 27: a published *condition* is a different fact from an eligibility verdict, and a
    # student asking "does a study gap matter?" was shown the institution's address instead. The
    # keywords are narrow on purpose: "gap" alone appears in "gap year in my CV", and this intent
    # answers from a small, reviewed table.
    ("admission_conditions", ["study gap", "gap in study", "gap year", "foundation programme",
                              "foundation program", "pathway programme", "pathway program",
                              "admission condition", "admission conditions", "entry condition",
                              "entry conditions", "credit transfer"]),
    # "Can you guarantee my admission?" is the question a counselor hears most and the one an
    # assistant must never fudge (Campaign 28, WT2). It routed to `find_university` on the word
    # "admission" and was answered with a generic "information unavailable", which leaves the
    # student free to read a promise into the silence. It is answered explicitly instead.
    ("admission_guarantee", ["guarantee", "guaranteed", "promise", "guarantee my admission",
                             "sure admission", "assure my admission", "confirm my admission",
                             "100% admission", "definitely get in"]),
    ("check_eligibility", ["eligible", "eligibility", "qualify", "cgpa", "chance",
                           "apply after hsc", "am i eligible", "hsc", "do i qualify",
                           "will i get in"]),
    ("find_scholarship", ["scholarship", "funding", "financial aid", "waiver", "stipend"]),
    ("intake", ["intake", "deadline", "admission date", "semester", "fall", "spring"]),
    # Before find_faculty: "show me PhD programs" is a programme question, and "phd" lives in
    # both keyword sets. Programme questions win, supervisor/research questions still route to
    # faculty because none of their words appear here.
    ("find_program", ["program", "programme", "course", "msc", "bsc", "mba", "major"]),
    ("find_faculty", ["supervisor", "professor", "faculty", "research", "phd"]),
    # "admission"/"admissions" names an institution-level topic: without it, "Does Science Tokyo
    # publish undergraduate admissions information?" matched no intent at all and fell through to
    # `general`, where no tool runs, so the answer refused despite a verified page existing.
    # A location question names an institution without naming the word "university": "Where is
    # Tokyo Institute of Technology located?" matched no intent, so no institution was resolved and
    # a former-name (alias) lookup never ran. Specific resource intents are matched first, so
    # "where can I find scholarships" still reaches find_scholarship.
    ("find_university", ["university", "universities", "uni", "college", "admission",
                         "admissions", "admissions page", "where is", "where's", "located in",
                         "located", "situated", "which city", "what city", "campus address",
                         "address of", "institute", "polytechnic", "institution"]),
    ("brochure", ["brochure", "pdf", "guide", "document"]),
    ("appointment", ["appointment", "book", "counseling", "counselling", "visit"]),
    ("handoff", ["human", "counselor", "counsellor", "agent", "call me", "talk to someone", "i need help"]),
]


#: A first-person eligibility ask. Deliberately narrow: "does Glasgow require IELTS 6.5" is a
#: requirement question, and only "am I / can I / do I" makes it a question about the student.
#: It also has to be about the student's *standing*, not about where an application is filed: "Where
#: can I apply for undergraduate admission at Nagoya University?" asks for a URL, and promoting it to
#: an eligibility question removed the admissions links the student asked for (a real regression,
#: caught by test_campaign20_admissions_levels). The negative lookbehinds carry that case - "can I
#: apply for MSc X" is a question about the student, "where/how can I apply" is not.
_ASKS_OWN_ELIGIBILITY = re.compile(
    r"(?<!where )(?<!how )\b(am\s+i|do\s+i|can\s+i|will\s+i|would\s+i)\b[^.?!]{0,60}"
    r"\b(eligib\w*|qualif\w*|get\s+in|be\s+admitted|apply|meet\s+the\s+requirement\w*|"
    r"have\s+a\s+chance)\b", re.I)

#: "Where is it / which campus" is a location question, not an eligibility one.
_ASKED_WHERE = re.compile(r"\bwhere\b|\bcampus\b|\blocated\b|\bcity\b|\baddress\b", re.I)

#: A "where/how do I apply" question is about the *route*, not the route's current state. Only a
#: temporal or status cue makes an availability question out of one ("...apply now?", "...still
#: apply?"). Used by ``detect_intent`` to keep Campaign 77's availability intent from capturing the
#: admissions-page lookup that Campaign 20 established.
_ASKS_WHEN_TO_APPLY = re.compile(
    r"\b(now|still|currently|yet|too late|open|closed|paused|suspended)\b", re.I)
#: Words that make a Bangladesh question an *acceptance* question.
_ASKS_ACCEPTANCE = re.compile(r"\baccept|\beligib|\bqualif|\bentry\b|\bapply\b|\badmi|\brequir|"
                              r"\bhsc\b|\bssc\b|\brecogni", re.I)

#: "Compare" only means a cycle comparison when the thing compared is a cycle, a guide, a document or
#: a year. Measured (Campaign 24): "Compare Glasgow and Coventry tuition" was routed to the cycle
#: answer, which then had nothing to say about tuition at all.
_CYCLE_COMPARE = re.compile(
    r"compar\w*[^.]{0,60}?\b(?:cycles?|guides?|prospectus|brochure|documents?|pdf|years?|intakes?)\b",
    re.IGNORECASE)

_WORD_CACHE: dict[str, "re.Pattern[str]"] = {}

_Q_PREFIX = re.compile(
    r"^(?:where\s+is|where's|where\s+are|what\s+is\s+the\s+official(?:\s+website|\s+web\s+site|"
    r"\s+page)?(?:\s+of|\s+for)?|what\s+is|which\s+university\s+is|tell\s+me\s+about|"
    r"where\s+can\s+i\s+find|does|do|is)\s+", re.IGNORECASE)
_Q_SUFFIX = re.compile(r"\s+(?:located|based|situated|found|still\s+a\s+separate\s+university)?"
                       r"[\s?.!]*$", re.IGNORECASE)
_CAPITALISED_RUN = re.compile(r"\b([A-Z][\w'’.&-]*(?:\s+(?:of|the|and|for|in|at|de)?\s*[A-Z][\w'’.&-]*)+)")
# The first word of a sentence is capitalised whether or not it is part of a name: "Has Kyoto
# University published ..." produced the candidate "Has Kyoto University" and never "Kyoto
# University", so the institution was not found at all.
_LEADING_QUESTION_WORD = re.compile(
    r"^(?:has|have|had|is|are|was|were|does|do|did|will|would|can|could|should|may|might|what|"
    r"which|when|where|who|whose|how|tell|show|give|list|compare|did|the|a|an)\s+", re.IGNORECASE)


def _strip_lead(value: str) -> str:
    """Drop leading question words and articles, repeatedly, without emptying the phrase."""
    previous = None
    while value and value != previous:
        previous = value
        value = _LEADING_QUESTION_WORD.sub("", value).strip()
    return value


def institution_query(question: str) -> List[str]:
    """Candidate institution names from a question, longest first.

    A question is not a name: ``search_universities`` matches on ``name ILIKE``, so passing
    "Where is the University of Tokyo?" finds nothing while "University of Tokyo" finds the
    record. The catalogue itself decides whether a candidate exists; this only proposes them.
    """
    text = (question or "").strip()
    stripped = _Q_SUFFIX.sub("", _Q_PREFIX.sub("", text)).strip(" ?.!,")
    candidates = [stripped] if stripped else []
    candidates = [_strip_lead(c) for c in candidates if c]
    candidates += [_strip_lead(m.group(1).strip()) for m in _CAPITALISED_RUN.finditer(text)]
    tail = {"official", "identity", "website", "web", "site", "admissions", "admission",
            "page", "pages", "located", "based", "situated", "found", "application",
            "procedures", "info", "information", "and", "the", "publish", "published",
            "separate", "have", "has", "available"}
    seen, out = set(), []
    for c in candidates:
        # "Tokyo University of Science's official identity and website" is a sentence about a
        # university, not its name; drop the possessive and the trailing descriptors so the
        # catalogue is asked for the institution the student actually named.
        words = c.replace("\u2019", "'").replace("University's", "University").split()
        while words:
            last = words[-1].strip("?.,!").lower()
            if last.endswith("'s"):
                words[-1] = words[-1][:-2]
                continue
            if last in tail:
                words.pop()
                continue
            break
        c = " ".join(words).strip(" ?.,!")
        # A question often trails descriptors after the institution name ("... publish undergraduate
        # admissions information"). Emitting progressively shorter head phrases lets the catalogue —
        # not this function — decide where the name ends.
        for cut in range(0, min(12, len(words))):
            phrase = " ".join(words[: len(words) - cut]).strip(" ?.,!")
            key = phrase.lower()
            if len(phrase) > 3 and key not in seen:
                seen.add(key)
                out.append(phrase)
    out.sort(key=len, reverse=True)
    return out


_YEAR_DOCUMENT = re.compile(
    r"(?:\b(?:19|20|21)\d{2}\b[^.]{0,40}\b(?:guides?|guidebook|prospectus|document|"
    r"admissions?\s+(?:page|guide|cycle|year)|admission\s+year)\b)"
    r"|(?:\b(?:guides?|guidebook|prospectus|document|admissions?\s+(?:page|guide|cycle|year)|"
    r"admission\s+year)\b[^.]{0,40}\b(?:19|20|21)\d{2}\b)", re.IGNORECASE)


def detect_intent(text: str) -> str:
    # A question that pairs a year with a guide/document is a question about which cycle that
    # document covers, whatever else it says. This is what makes "Is the 2026-2027 Kyoto guide
    # current admissions guidance?" a cycle question rather than a brochure or a campus lookup.
    if _YEAR_DOCUMENT.search(text or ""):
        return "admissions_cycle"
    low = (text or "").lower()
    if _CYCLE_COMPARE.search(low):
        return "admissions_cycle"
    # "Where/How can I apply for X" asks for the route (a URL), not whether the route is currently
    # open. Campaign 77's availability intent must not swallow it, exactly as eligibility does not
    # (see ``_ASKS_OWN_ELIGIBILITY``). A genuinely availability-flavoured question always carries a
    # temporal cue, which ``_ASKS_WHEN_TO_APPLY`` requires here.
    asks_where = _ASKED_WHERE.search(low) or low.startswith(("how ", "where "))
    for intent, keys in INTENTS:
        if _mentions(low, keys):
            if intent == "application_availability" and asks_where and not _ASKS_WHEN_TO_APPLY.search(low):
                continue
            return intent
    return "general"


def _mentions(low: str, keys: list[str]) -> bool:
    """Whether a keyword appears as a *word*, not inside a longer one.

    Substring matching made "Where is Lifecycle Fixture University located?" a question about
    admissions **cycles**, because "cycle" sits inside "lifecycle" - and a university's name is not
    a topic. Word boundaries keep the intent lists readable while stopping the false positive; every
    keyword in ``INTENTS`` is a word or a phrase, never a stem, so nothing depends on partial matches.
    """
    for key in keys:
        if " " in key:
            if key in low:
                return True
            continue
        pattern = _WORD_CACHE.get(key)
        if pattern is None:
            # A plural is the same word for routing purposes ("scholarships" must reach the
            # scholarship tool), including the irregular "y -> ies" ("universities"), which a plain
            # "s?" suffix would miss; anything longer is a different word.
            stem = re.escape(key)
            pattern = (re.compile(rf"\b{stem[:-1]}(?:y|ies)\b") if key.endswith("y")
                       else re.compile(rf"\b{stem}s?\b"))
            _WORD_CACHE[key] = pattern
        if pattern.search(low):
            return True
    return False


# ------------------------------------------------------------------ tools
def _verdict(row: Any, db: Optional[Session], payload: Dict[str, Any],
             academic_year: Optional[Any] = None) -> Dict[str, Any]:
    """Attach the verification verdict to a serialised row.

    The assistant may only present a figure whose record passes the read-time policy, and the
    caller (and the student) should be able to see which of those two it is.
    """
    decision = (policy.evaluate_record(db, row, academic_year=academic_year) if db is not None
                else policy.evaluate(row, academic_year=academic_year))
    payload["verified"] = decision.usable
    payload["verification_reason"] = decision.reason
    payload["verification_note"] = decision.note
    return payload


def _keeper(rows: List[Any], enforce_policy: bool, db: Optional[Session] = None,
            academic_year: Optional[Any] = None) -> List[Any]:
    if not enforce_policy:
        return rows
    if db is None:
        return [r for r in rows if policy.is_answerable(r, academic_year=academic_year)]
    conflicts = policy.conflicts_in(db)
    return [r for r in rows
            if policy.evaluate_record(db, r, conflicts=conflicts,
                                      academic_year=academic_year).usable]


def search_universities(db: Session, q: str = "", country: str = "",
                        limit: int = 8, enforce_policy: bool = True,
                        academic_year: Optional[Any] = None,
                        scope: Optional[scoping.Scope] = None) -> List[Dict[str, Any]]:
    if scope is None:
        scope = scoping.resolve_scope(db, context={"country": country})
    if not scope.ok:
        # Fail closed: an unresolved mandatory destination never becomes "search everywhere".
        return []
    stmt = select(University).options(selectinload(University.country)).where(University.is_published.is_(True))
    if q:
        # An institution is matched by its official name, by any recorded alias (a former name, a
        # legal name, an abbreviation) and - for legacy records without an alias row - by the former
        # names still documented in its overview (Campaign 24).
        from app.services import institutions as institutions_service

        stmt = stmt.where(or_(University.name.ilike(f"%{q}%"), University.overview.ilike(f"%{q}%"),
                              institutions_service.alias_clause(q)))
    clause = scoping.university_clause(db, scope)
    if clause is not None:
        stmt = stmt.where(clause)
    rows = db.execute(stmt.limit(scoping.CANDIDATE_CAP)).scalars().unique().all()
    # `institution_type` has a column default, so a row created by an importer carries a value that
    # no source ever stated. It is rendered only where a VERIFIED field claim actually backs it, and
    # then with the *claimed* value: the column and the claim can disagree (Campaign 25B), and the
    # student must be told what a reviewer approved, not what a default left behind.
    typed = policy.verified_field_values(db, "institution_type")
    out = []
    for u in _keeper(list(rows), enforce_policy, db, academic_year)[:limit]:
        out.append(_verdict(u, db, {"id": u.id, "name": u.name, "slug": u.slug,
                                "country": u.country.name if u.country else None,
                                "city": u.city, "campus": u.campus, "website": u.website,
                                "institution_type": typed.get(u.id),
                                "international_website": u.international_website,
                                "admissions_links": admissions_service.admissions_links(db, u.id),
                                "overview": u.overview,
                                "source_url": u.source_url,
                                "verified_at": u.verified_at.isoformat() if u.verified_at else None}))
    return out


def search_programs(db: Session, subject: str = "", country: str = "", degree_level: str = "",
                    max_tuition: Optional[float] = None, limit: int = 8,
                    enforce_policy: bool = True,
                    academic_year: Optional[Any] = None,
                    scope: Optional[scoping.Scope] = None,
                    max_tuition_currency: str = "USD",
                    university_id: Optional[int] = None) -> List[Dict[str, Any]]:
    if scope is None:
        scope = scoping.resolve_scope(db, context={
            "country": country, "degree_level": degree_level, "subject": subject},
            question="")
        if academic_year is not None and scope.academic_year is None:
            # A caller-supplied year is a hard constraint too: it must reach the query predicate
            # and not only the post-fetch policy check.
            scope = replace(scope, academic_year=academic_year)
        if max_tuition is not None:
            scope = replace(scope, budget_amount=float(max_tuition),
                            budget_currency=max_tuition_currency.upper())
    if not scope.ok:
        return []
    stmt = (select(Program).options(selectinload(Program.university).selectinload(University.country),
                                    selectinload(Program.requirement), selectinload(Program.intakes))
            .where(Program.is_published.is_(True)))
    if scope.subject:
        s = f"%{scope.subject}%"
        # A subject the student named is a hard constraint: no silent widening. The ILIKE is the
        # database-side narrowing; the whole-word check below removes the substring false
        # positives ("art" matching "Earth Science") before any ranking or truncation.
        stmt = stmt.where(or_(Program.name.ilike(s), Program.discipline.ilike(s)))
    if scope.degree_level:
        stmt = stmt.where(Program.degree_level == scope.degree_level)
    if university_id is not None:
        # The question named an institution, so no other institution's programme may answer it
        # (Campaign 25): without this, "What are Glasgow's doctoral admission requirements?" was
        # answered from a Japanese record because Glasgow had no usable rows at all.
        stmt = stmt.where(Program.university_id == university_id)
    clause = scoping.university_clause(db, scope)
    if clause is not None:
        stmt = stmt.join(University, Program.university_id == University.id).where(clause)
    year_ids = scoping.program_year_ids(db, scope)
    if year_ids is not None:
        # An explicitly requested year is a hard constraint, applied in the database. No record
        # stating a year means no confirmed match - never "no filter".
        stmt = stmt.where(Program.id.in_(list(year_ids)))
    rows = db.execute(stmt.limit(scoping.CANDIDATE_CAP)).scalars().unique().all()
    if scope.subject:
        rows = [p for p in rows if scoping.subject_matches(scope.subject, p.name, p.discipline)]
    if scope.budget_amount is not None:
        # Currency-safe and pre-limit: a tuition figure that cannot be converted is excluded, not
        # compared against a number denominated in something else.
        rows = [p for p in rows
                if scoping.tuition_within_budget(scope, p.tuition_annual, p.currency)]
    conflicts = policy.conflicts_in(db) if enforce_policy else None
    out = []
    for p in _keeper(list(rows), enforce_policy, db, academic_year)[:limit]:
        req = p.requirement
        # The programme passing the policy does not verify its requirement row: that row has its
        # own source and date. Quote its figures only when it passes on its own.
        req_ok = bool(req is not None and (
            not enforce_policy or policy.evaluate_record(db, req, conflicts=conflicts).usable))
        intakes_ok = [i for i in p.intakes
                      if not enforce_policy or policy.evaluate_record(
                          db, i, conflicts=conflicts, academic_year=academic_year).usable]
        out.append(_verdict(p, db, {
            "id": p.id, "name": p.name, "slug": p.slug, "degree_level": p.degree_level,
            "university": p.university.name, "university_slug": p.university.slug,
            "country": p.university.country.name if p.university.country else None,
            "tuition_annual": p.tuition_annual, "currency": p.currency,
            "min_cgpa": req.min_cgpa if req_ok else None,
            "ielts_overall": req.ielts_overall if req_ok else None,
            "requirement_verified": req_ok,
            "intakes": [i.label for i in intakes_ok],
            "scholarship_available": p.scholarship_available,
            "source_url": p.source_url,
            "verified_at": p.verified_at.isoformat() if p.verified_at else None,
        }))
    return out


def get_program_requirements(db: Session, program_id: int,
                             enforce_policy: bool = True,
                             academic_year: Optional[Any] = None) -> Dict[str, Any]:
    p = db.get(Program, program_id)
    if not p or not p.requirement:
        return {"available": False, "message": UNAVAILABLE_MESSAGE}
    r = p.requirement
    if enforce_policy and not policy.evaluate_record(
            db, p, academic_year=academic_year).usable:
        return {"available": False, "message": UNAVAILABLE_MESSAGE,
                "verification_reason": policy.evaluate_record(
                    db, p, academic_year=academic_year).reason}
    if enforce_policy and not policy.evaluate_record(db, r).usable:
        # The programme may exist and even be published; its entry requirements may not be
        # quotable yet. Saying so is the honest answer, and it is not an error.
        return {"available": False, "message": UNAVAILABLE_MESSAGE,
                "verification_reason": policy.evaluate_record(db, r).reason}
    return _verdict(r, db, {"available": True, "program": p.name, "university": p.university.name,
            "min_cgpa": r.min_cgpa, "cgpa_scale": r.cgpa_scale, "ielts_overall": r.ielts_overall,
            "ielts_band_min": r.ielts_band_min, "toefl_ibt": r.toefl_ibt, "pte_academic": r.pte_academic,
            "documents": r.documents, "prerequisites": r.prerequisites,
            "source_url": r.source_url,
            "verified_at": r.verified_at.isoformat() if r.verified_at else None})


def get_tuition(db: Session, program_id: int, budget: Optional[float] = None,
                enforce_policy: bool = True,
                academic_year: Optional[Any] = None,
                currency: str = "USD") -> Dict[str, Any]:
    p = db.get(Program, program_id)
    if not p:
        return {"available": False, "message": UNAVAILABLE_MESSAGE}
    if enforce_policy and not policy.evaluate_record(
            db, p, academic_year=academic_year).usable:
        return {"available": False, "message": UNAVAILABLE_MESSAGE,
                "verification_reason": policy.evaluate_record(
                    db, p, academic_year=academic_year).reason}
    # The budget must be compared in the currency it was stated in. Defaulting silently to USD
    # is how a BDT figure became a confident "over budget" verdict on a USD fee.
    data = costing.estimate(p, budget, currency)
    return _verdict(p, db, {"available": True, "program": p.name, "university": p.university.name,
                        "source_url": p.source_url, **data,
                        "verified_at": p.verified_at.isoformat() if p.verified_at else None})


def get_intakes(db: Session, program_id: int, enforce_policy: bool = True,
                academic_year: Optional[Any] = None) -> List[Dict[str, Any]]:
    p = db.get(Program, program_id)
    if not p:
        return []
    intakes = [i for i in p.intakes
               if not enforce_policy or policy.evaluate_record(
                   db, i, academic_year=academic_year).usable]
    return [{"label": i.label, "status": i.status,
             "application_deadline": i.application_deadline.isoformat() if i.application_deadline else None,
             "class_start": i.class_start.isoformat() if i.class_start else None,
             "source_url": i.source_url,
             "verified": (not enforce_policy) or policy.evaluate_record(
                 db, i, academic_year=academic_year).usable} for i in intakes]


def search_scholarships(db: Session, country: str = "", degree_level: str = "",
                        limit: int = 8, enforce_policy: bool = True,
                        academic_year: Optional[Any] = None,
                        scope: Optional[scoping.Scope] = None,
                        subject: str = "") -> List[Dict[str, Any]]:
    if scope is None:
        scope = scoping.resolve_scope(db, context={
            "country": country, "degree_level": degree_level, "subject": subject})
    if not scope.ok:
        return []
    stmt = select(Scholarship).options(selectinload(Scholarship.country), selectinload(Scholarship.university)) \
        .where(Scholarship.is_published.is_(True))
    if scope.has_destination:
        university_ids = scoping.university_ids(db, scope)
        # A destination means the scholarship must belong to it: a country-level award inside the
        # family, or an award tied to an institution inside the family. Excluded countries cannot
        # come back through the wider institution set.
        conditions = [and_(Scholarship.university_id.is_(None),
                           Scholarship.country_id.in_(list(scoping.destination_country_ids(scope))))]
        if university_ids:
            conditions.append(Scholarship.university_id.in_(list(university_ids)))
        stmt = stmt.where(or_(*conditions))
    rows = db.execute(stmt.limit(scoping.CANDIDATE_CAP)).scalars().unique().all()
    if scope.degree_level:
        # Filtered here - not after a fetch limit - because ``degree_levels`` is a JSON list that
        # no portable SQL predicate can contain. Truncation happens only after this filter.
        rows = [s for s in rows
                if not s.degree_levels or scope.degree_level in s.degree_levels]
    if scope.subject:
        # Same pre-limit rule for the discipline list. An award that names no discipline is open
        # to every subject and stays eligible; one that names them must include the requested one.
        rows = [s for s in rows
                if not s.disciplines
                or any(scoping.subject_matches(scope.subject, str(d)) for d in s.disciplines)]
    rows = _keeper(list(rows), enforce_policy, db, academic_year)
    return [_verdict(s, db, {"id": s.id, "name": s.name, "provider": s.provider, "percentage": s.percentage,
                         "amount_value": s.amount_value, "currency": s.currency,
                         "deadline": s.deadline.isoformat() if s.deadline else None,
                         "eligibility_summary": s.eligibility_summary, "source_url": s.source_url,
                         "university": s.university.name if s.university else None,
                         "country": s.country.name if s.country else None}) for s in rows[:limit]]


def search_faculty(db: Session, interests: List[str], country: str = "", field: str = "",
                   limit: int = 8, enforce_policy: bool = True,
                   academic_year: Optional[Any] = None,
                   scope: Optional[scoping.Scope] = None) -> List[Dict[str, Any]]:
    if scope is None:
        scope = scoping.resolve_scope(db, context={"country": country})
    if not scope.ok:
        return []
    # A region request stays inside that region. Previously this widened Scotland to the whole
    # United Kingdom through ``sovereign_of``, which is the opposite of what was asked for.
    university_ids = list(scoping.university_ids(db, scope)) if scope.has_destination else None
    matches = matching.match_faculty(db, interests, university_ids=university_ids, field=field,
                                     limit=limit * 3)
    if enforce_policy:
        conflicts = policy.conflicts_in(db)
        matches = [m for m in matches
                   if policy.evaluate_record(db, m["professor"], conflicts=conflicts,
                                             academic_year=academic_year).usable]
    out = []
    for m in matches:
        p: Professor = m["professor"]
        out.append({"id": p.id, "slug": p.slug, "name": p.full_name, "title": p.title,
                    "university": p.university.name, "department": p.department.name if p.department else None,
                    "research_interests": p.research_interests, "matched": m["matched_interests"],
                    "evidence": m["evidence"], "accepting_phd": p.accepting_phd,
                    "email": p.email if p.email_status != "UNAVAILABLE" else None,
                    "email_status": p.email_status, "email_source_url": p.email_source_url,
                    "profile_url": p.profile_url, "score": m["score"]})
    return out


TOOLS: Dict[str, Callable[..., Any]] = {
    "search_universities": search_universities,
    "search_programs": search_programs,
    "get_program_requirements": get_program_requirements,
    "get_tuition": get_tuition,
    "get_intakes": get_intakes,
    "search_scholarships": search_scholarships,
    "search_faculty": search_faculty,
}

TOOL_SPECS = [
    {"name": "search_universities", "args": ["q", "country", "limit"]},
    {"name": "search_programs", "args": ["subject", "country", "degree_level", "max_tuition", "limit"]},
    {"name": "get_program_requirements", "args": ["program_id"]},
    {"name": "get_tuition", "args": ["program_id", "budget"]},
    {"name": "get_intakes", "args": ["program_id"]},
    {"name": "search_scholarships", "args": ["country", "degree_level", "limit"]},
    {"name": "search_faculty", "args": ["interests", "country", "field", "limit"]},
    {"name": "check_eligibility", "args": ["profile", "program_id"]},
    {"name": "generate_brochure", "args": ["profile", "program_id", "intake"]},
    {"name": "book_appointment", "args": ["name", "phone", "service_type", "date", "time"]},
    {"name": "create_lead", "args": ["name", "phone", "interest"]},
    {"name": "handoff_to_counselor", "args": ["reason"]},
]


def build_scope(db: Session, question: str, context: Optional[Dict[str, Any]] = None,
                *, intent: Optional[str] = None) -> scoping.Scope:
    """The one place a question's retrieval scope is resolved.

    Precedence is fixed and deliberate: a value the student has already stated (the W5 effective
    context - already stripped of client input and already resolved against the profile) wins over
    a figure guessed from this sentence, so a rejected destination mentioned in passing cannot
    become the scope. Only when the conversation says nothing do we read the sentence, and only
    with the deterministic resolvers. The scope itself is built once, by
    :func:`scoping.resolve_scope`, for every retrieval surface.
    """
    context = context or {}
    effective = {
        "country": context.get("country") or _guess_country(db, question),
        "degree_level": context.get("degree_level") or _guess_degree(question),
        "subject": context.get("subject") or _guess_subject(question),
        "excluded_countries": context.get("excluded_countries") or [],
    }
    return scoping.resolve_scope(db, context=effective,
                                 profile=context.get("profile") or {},
                                 question=question, intent=intent)


def answer(db: Session, question: str, context: Optional[Dict[str, Any]] = None,
           *, enforce_policy: bool = True,
           academic_year: Optional[Any] = None,
           intent: Optional[str] = None,
           scope: Optional[scoping.Scope] = None) -> Dict[str, Any]:
    """Retrieval-first answer. Returns text + the rows and sources used.

    ``enforce_policy`` is not a convenience switch: with it on (the default, and the only value
    any student-facing caller uses) an unverified or stale record is not returned at all, so the
    template has nothing to quote and says the information is unavailable.
    """
    context = context or {}
    year = academic_year if academic_year is not None else academic_year_mod.parse(question)
    # ``intent`` is supplied only when a clarification left a question in flight and the
    # student's reply names no intent of its own; every other caller lets the text decide.
    intent = intent or detect_intent(question)
    citations: List[Dict[str, Any]] = []
    data: Dict[str, Any] = {}

    if scope is None:
        scope = build_scope(db, question, context, intent=intent)
    elif year is not None and scope.academic_year is None:
        scope = replace(scope, academic_year=year)
    if not scope.ok:
        # An unresolved mandatory constraint is answered with a targeted question. Falling
        # through here is what used to turn "I could not place that destination" into a
        # worldwide search.
        reason = scope.reasons[0] if scope.reasons else ""
        return {"intent": intent, "answer": scoping.reason_text(reason), "data": {},
                "citations": [], "grounded": False, "disclaimer": None,
                "scope": {"status": scope.status, "reason": reason,
                          "clarify_slot": scope.clarify_slot or "country"}}

    # The institution a question names, if any, resolved once so every branch agrees. It is
    # deliberately policy-free: an unverified institution must still be recognised *as named*, so the
    # answer can say "we hold this record but it is not verified" instead of substituting another one.
    named = institution_for_question(db, question)

    # A question that names an institution is a question about that institution, even when it uses
    # none of the routing words: "Is Tokyo Institute of Technology accepting international students?"
    # contains no keyword from INTENTS and used to fall through to `general`, where no tool runs, so
    # a verified record produced "Verified information is currently unavailable".
    if intent == "general" and named is not None:
        intent = "find_university"

    if intent == "find_university":
        # Institutions are answerable in their own right. Before this branch existed, a university
        # with a verified identity and campus address but no programme records was invisible to the
        # structured layer, so "Where is the University of Tokyo?" refused even though the record
        # was verified and indexed.
        for candidate in institution_query(question)[:12]:
            rows = search_universities(db, q=candidate, limit=4, enforce_policy=enforce_policy,
                                       academic_year=scope.academic_year or year, scope=scope)
            if not rows:
                # "the University of Tsukuba" resolves the token "University" to a destination, and
                # the resulting country clause then hides the record the student actually named.
                # A name that matches a verified record is its own authority on which country it is
                # in, so the lookup is retried without the destination constraint. The ILIKE still
                # restricts the result to the named institution, so nothing is widened but the
                # country filter.
                rows = search_universities(db, q=candidate, limit=4, enforce_policy=enforce_policy,
                                           academic_year=scope.academic_year or year, scope=None)
            if rows and named is not None:
                # Only the institution the question names may answer it. The candidate generator
                # ends with generic fragments ("University of"), which match *any* institution of
                # that shape: measured, "Is the University of Glasgow accepting international
                # students?" was answered from The University of Tokyo for exactly this reason.
                rows = [r for r in rows if r.get("slug") == named.slug]
            if rows:
                data["universities"] = rows
                citations += [{"label": r["name"], "url": r["source_url"],
                               "verified_at": r.get("verified_at")} for r in rows
                              if r.get("source_url")]
                break
        if not data.get("universities") and named is not None:
            # The student named an institution we hold but cannot present. Listing a different one
            # - which is what happened before this guard - answers a question nobody asked, with a
            # citation to the wrong institution. Say what is true instead.
            return {"intent": intent, "grounded": False, "citations": [], "disclaimer": None,
                    "answer": (f"We hold a record for {named.name}, but it is not currently "
                               f"verified, so I can't present its details as official information. "
                               f"A counselor can confirm them on the university's own page."),
                    "data": {"named_institution": {"name": named.name, "slug": named.slug,
                                                   "verified": False}},
                    "scope": {"status": scope.status, "reason": None, "clarify_slot": None}}

    # A question that names an institution *and* asks about Bangladeshi acceptance is an eligibility
    # question whatever words it uses: "Does Ask Scope University accept Bangladesh qualifications?"
    # matched no eligibility keyword and was answered with the institution's campus address. The
    # exceptions are questions about where the institution is, which are not about eligibility.
    # A student asking whether *they* are eligible is asking an eligibility question, whatever
    # subject keywords the sentence also contains. "My IELTS is 7.0, am I eligible?" used to match
    # `english_requirements` on the word IELTS and be answered as a requirement lookup - a
    # requirement listed under a question about the person.
    if intent in ("english_requirements", "find_program", "find_university", "general") \
            and _ASKS_OWN_ELIGIBILITY.search(question or ""):
        intent = "check_eligibility"

    if intent in ("find_university", "general") and named is not None \
            and bangladesh.question_is_bangladesh(question) \
            and not _ASKED_WHERE.search(question) \
            and _ASKS_ACCEPTANCE.search(question):
        intent = "check_eligibility"

    if intent == "admission_conditions" and named is not None:
        # Answered from the reviewed conditions table (`admission_constraints`), never from the
        # general admissions page: a study-gap maximum is a published number, and inventing one - or
        # answering "no restriction" because we hold no row - is exactly what a student would act on.
        from app.services import constraints as constraints_service

        state = constraints_service.summary_for_students(db, named.id)
        if state["answerable"]:
            body = "; ".join(state["lines"])
            text = (f"For {named.name}, our verified record states: {body}. The institution's own "
                    f"wording is linked below; check it before relying on the number.")
            condition_cites = [{"label": f"{named.name} - published admission conditions",
                                "url": item.get("source_url"),
                                "verified_at": item.get("verified_at")}
                               for item in state["nationality"] if item.get("source_url")]
            return {"intent": intent, "answer": text,
                    "data": {"institution": {"name": named.name, "slug": named.slug},
                             "admission_constraints": state},
                    "citations": condition_cites[:5], "grounded": True, "disclaimer": None,
                    "scope": {"status": scope.status, "reason": None, "clarify_slot": None}}
        return {"intent": intent, "grounded": False, "citations": [], "disclaimer": None,
                "answer": (f"We hold no verified published admission condition for {named.name} - no "
                           f"study-gap maximum, foundation requirement or equivalency rule - so I "
                           f"won't say there is none. A counselor can check the institution's own "
                           f"admissions page with you."),
                "data": {"institution": {"name": named.name, "slug": named.slug}},
                "scope": {"status": scope.status, "reason": None, "clarify_slot": None}}

    if intent == "visa":
        where = f" for {named.name}" if named is not None else ""
        return {"intent": intent, "grounded": False, "citations": [], "disclaimer": None,
                # Wording note: each sentence opens with a policy/abstention phrase the claim
                # validator recognises (_NOTICE_RE), because "visa" is otherwise a category trigger
                # and the sentence would be withheld as an unsupported claim - leaving the student
                # only the pointer sentence (Campaign 76).
                "answer": (f"Visa and immigration permission{where} is decided by a government, not "
                           f"by the university, and it is a separate question from admission. "
                           f"I don't have a verified immigration record to quote here, and an offer "
                           f"of admission is not a visa. The only reliable source is the official "
                           f"immigration authority of the country you will study in - a counselor "
                           f"can point you to the right one."),
                "data": ({"institution": {"name": named.name, "slug": named.slug}}
                         if named is not None else {}),
                "scope": {"status": scope.status, "reason": None, "clarify_slot": None}}

    if intent == "admission_guarantee":
        # No source, no tool and no model output can support a promise of admission: the decision is
        # the institution's. The answer says so and then offers the only thing that is knowable - which
        # requirement is verified and which is not.
        where = f" at {named.name}" if named is not None else ""
        detail = ""
        if named is not None:
            from app.services import bangladesh as bangladesh_service

            eligibility = bangladesh_service.eligibility(db, university_id=named.id)
            detail = (f" Our record for Bangladesh-specific eligibility there is: "
                      f"{str(eligibility.get('label') or eligibility.get('status') or '').lower()}. ")
        return {"intent": intent, "grounded": False, "citations": [],
                "disclaimer": None,
                # The wording avoids the words the guardrail quarantines ("guarantee", "chances",
                # "you will get"): a sentence carrying them is removed whole, and an answer whose
                # only sentence is removed is replaced by the generic template - which is exactly how
                # this question used to be answered by silence.
                "answer": (f"Admission decisions belong to the institution alone{where}: no platform, "
                           f"agent or counselor can promise a student a place, and anyone who does is "
                           f"not telling the truth about how admission works. {detail}What we can do is "
                           f"check the requirements we hold verified evidence for, and tell you "
                           f"plainly where we do not."),
                "data": ({"institution": {"name": named.name, "slug": named.slug}}
                         if named is not None else {}),
                "scope": {"status": scope.status, "reason": None, "clarify_slot": None}}

    if intent == "admissions_cycle":
        # A cycle question is answered from the approved cycle rows of the named institution, and
        # from nothing else (Campaign 23). Nothing here reads the current date, the current
        # academic year or the URL: an unknown cycle stays unknown.
        result = admissions_cycle_answer(db, question, enforce_policy=enforce_policy)
        data.update(result.get("data") or {})
        citations += result.get("citations") or []
        return {"intent": intent, "answer": result.get("answer") or UNAVAILABLE_MESSAGE,
                "data": data, "citations": citations[:10],
                "grounded": bool(data.get("admissions_cycles")),
                "disclaimer": None if data.get("admissions_cycles") else result.get("disclaimer"),
                "scope": {"status": scope.status, "reason": None, "clarify_slot": None}}

    if intent == "application_availability":
        # Campaign 77: availability and eligibility are returned as two separate readings. The
        # student is told both, and neither is allowed to stand in for the other.
        from app.services import availability as availability_service

        uni = named or institution_for_question(db, question)
        if uni is None:
            return {"intent": intent,
                    "answer": ("Tell me which institution you mean and I will check whether there is "
                               "an application to make right now. Availability is recorded separately "
                               "from your academic eligibility."),
                    "data": {}, "citations": [], "grounded": False, "disclaimer": None,
                    "scope": {"status": scope.status, "reason": None, "clarify_slot": "institution"}}
        reading = availability_service.availability(
            db, university_id=uni.id, applicant_country_iso2="BD")
        answer = availability_service.answer_text(uni.name, reading)
        cites: List[Dict[str, Any]] = []
        evidence = reading.get("evidence") or {}
        if evidence.get("source_url"):
            cites.append({"label": f"{uni.name} - admissions availability", "url": evidence["source_url"],
                          "verified_at": evidence.get("verified_at")})
        data.update({"institution": {"name": uni.name, "slug": uni.slug},
                     "availability": reading})
        return {"intent": intent, "answer": answer, "data": data, "citations": cites[:5],
                "grounded": bool(cites), "disclaimer": None,
                "scope": {"status": scope.status, "reason": None, "clarify_slot": None}}

    if intent == "check_eligibility" and bangladesh.question_is_bangladesh(question):
        # A Bangladesh qualification question is answered from its own recorded claim, never from
        # the general international admissions page (Campaign 24).
        uni = institution_for_question(db, question)
        if uni is not None:
            state = bangladesh.summary(db, university_id=uni.id)
            text = bangladesh.answer_text(question, uni.name, state)
            ban_evidence: Dict[str, Any] = {
                "institution": {"name": uni.name, "slug": uni.slug,
                                "source_url": uni.source_url, "verified": True}}
            ban_cites: List[Dict[str, Any]] = []
            if state["verified"]:
                ban_evidence["bangladesh_eligibility"] = [state]
                if state.get("source_url"):
                    ban_cites.append({"label": f"{uni.name} - Bangladesh eligibility statement",
                                      "url": state["source_url"],
                                      "verified_at": state.get("verified_at")})
            for override in state.get("programme_overrides") or []:
                ban_evidence.setdefault("bangladesh_eligibility", []).append(override)
            # A published nationality-scoped condition is a separate, reviewed fact: it does not make
            # anybody "eligible", but it is exactly what a Bangladeshi applicant needs to know, and
            # leaving it out while saying "nothing is verified" would hide the one thing we do hold.
            from app.services import constraints as constraints_service

            conditions = constraints_service.summary_for_students(db, uni.id)
            if conditions["answerable"]:
                ban_evidence["admission_constraints"] = conditions
                text = f"{text} One published condition does apply: {'; '.join(conditions['lines'])}."
                ban_cites += [{"label": f"{uni.name} - published admission conditions",
                               "url": item.get("source_url"),
                               "verified_at": item.get("verified_at")}
                              for item in conditions["nationality"] if item.get("source_url")]
            return {"intent": intent, "answer": text, "data": ban_evidence,
                    "citations": ban_cites[:5],
                    "grounded": bool(state["verified"] or conditions["answerable"]),
                    "disclaimer": None,
                    "scope": {"status": scope.status, "reason": None, "clarify_slot": None}}

    if intent == "check_eligibility":
        # Campaign 75 (C71-5). An eligibility question is answered by the deterministic,
        # evidence-aware engine - never by listing requirements under an eligibility heading, which
        # is what used to happen and which a student reasonably reads as "I have been assessed".
        return _eligibility_answer(db, question, named, scope, context,
                                   enforce_policy=enforce_policy)

    if intent in ("find_program", "find_university", "tuition", "intake", "check_eligibility",
                  "english_requirements"):
        rows = search_programs(db, limit=6, enforce_policy=enforce_policy, scope=scope,
                               academic_year=scope.academic_year or year,
                               university_id=named.id if named is not None else None,
                               **scope.call_kwargs())
        data["programs"] = rows
        citations += [{"label": f"{r['university']} - {r['name']}", "url": r["source_url"],
                       "verified_at": r["verified_at"]} for r in rows if r.get("source_url")]
    if intent == "find_scholarship":
        _kw = scope.call_kwargs()
        rows = search_scholarships(db, limit=6, enforce_policy=enforce_policy, scope=scope,
                                   academic_year=scope.academic_year or year,
                                   country=_kw["country"], degree_level=_kw["degree_level"],
                                   subject=_kw["subject"])
        data["scholarships"] = rows
        citations += [{"label": r["name"], "url": r["source_url"]} for r in rows if r.get("source_url")]
    if intent == "find_faculty":
        interests = context.get("research_interests") or _guess_interests(question)
        # Degree level is not passed: professor records describe research, not degree offerings,
        # and inventing a degree claim here would be exactly the fabricated detail W6 forbids.
        rows = search_faculty(db, interests, limit=6, enforce_policy=enforce_policy, scope=scope,
                              academic_year=scope.academic_year or year,
                              country=scope.call_kwargs()["country"])
        data["faculty"] = rows
        citations += [{"label": r["name"], "url": r["profile_url"]} for r in rows if r.get("profile_url")]

    if year is not None:
        data["academic_year"] = year.as_dict()
    text = _render(intent, data)
    # Evidence, not containers: `{"programs": []}` is a truthy value that contains no record, and
    # calling that "grounded" told the student an answer had evidence when nothing was found.
    grounded = any(bool(value) for value in data.values())
    return {"intent": intent, "answer": text, "data": data, "citations": citations[:10],
            "grounded": grounded, "disclaimer": UNAVAILABLE_MESSAGE if not grounded else None,
            "scope": {"status": scope.status, "reason": None, "clarify_slot": None}}


# ------------------------------------------------------- eligibility answers (Campaign 75)
#: A fact about the student is only a fact when the student said it in the first person. "Does
#: Glasgow require IELTS 6.5?" is a question about the institution and must never become "your IELTS
#: is 6.5" - the old reading did exactly that kind of promotion and it is how requirement values
#: leaked into statements about a person.
_FIRST_PERSON = re.compile(
    r"\b(my|i\s+have|i've|i\s+got|i\s+scored|i\s+achieved|i\s+hold|i\s+completed|i\s+studied)\b",
    re.I)
_IELTS_STATEMENT = re.compile(r"ielts[^0-9\n]{0,24}([0-9]{1}(?:\.[0-9])?)", re.I)
_CGPA_STATEMENT = re.compile(r"\b(?:cgpa|gpa)\b[^0-9\n]{0,16}([0-9]{1,2}(?:\.[0-9]{1,2})?)", re.I)
_SCALE_STATEMENT = re.compile(r"(?:out\s+of|on\s+(?:a|the))\s*([0-9]{1,3})(?:\.0)?(?:\s*point)?"
                              r"(?:\s*scale)?", re.I)

_PROFILE_FACT_KEYS = (
    "highest_qualification", "major", "cgpa", "cgpa_scale", "ielts_overall", "ielts_lowest_band",
    "toefl_ibt", "pte_academic", "duolingo", "nationality", "awarding_country",
    "qualification_duration_years", "work_experience_years", "study_gap_years",
    "research_interests", "research_experience",
)

_DEGREE_TO_QUALIFICATION = {"BACHELOR": "Bachelor", "MASTER": "Master", "PHD": "PhD"}


def applicant_facts(question: str, context: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """The applicant facts the student actually supplied - from a bound profile or the sentence.

    Nothing is inferred and nothing is defaulted. A value that is absent stays absent so that the
    assessment can name it as the information it needs, instead of quietly comparing a requirement
    against an assumption.
    """
    facts: Dict[str, Any] = {}
    profile = (context or {}).get("profile") or {}
    for key in _PROFILE_FACT_KEYS:
        value = profile.get(key)
        if value not in (None, "", []):
            facts[key] = value

    if _FIRST_PERSON.search(question):
        degree = _DEGREE_TO_QUALIFICATION.get(_guess_degree(question))
        if degree:
            facts["highest_qualification"] = degree
        match = _IELTS_STATEMENT.search(question)
        if match:
            facts["ielts_overall"] = float(match.group(1))
        match = _CGPA_STATEMENT.search(question)
        if match:
            value = float(match.group(1))
            if 0 < value <= 100:
                facts["cgpa"] = value
        match = _SCALE_STATEMENT.search(question)
        if match:
            facts.setdefault("cgpa_scale", float(match.group(1)))

    if bangladesh.question_is_bangladesh(question):
        # Where the qualification was awarded is what decides whether a Bangladesh-specific rule
        # applies; a Bangladeshi question is the only evidence we have of that here.
        facts.setdefault("awarding_country", "Bangladesh")
        facts.setdefault("nationality", "Bangladesh")
    return facts


def _named_program(db: Session, question: str, university_id: Optional[int] = None):
    """The programme whose published name appears in the question, if one does.

    The catalogue holds tens of programmes, not thousands, so an explicit name match is both cheap
    and exact. A question that names no programme deliberately resolves to nothing rather than to
    "the first programme at that university".
    """
    low = (question or "").casefold()
    stmt = (select(Program)
            .options(selectinload(Program.requirement), selectinload(Program.university))
            .where(Program.is_published.is_(True)))
    if university_id is not None:
        stmt = stmt.where(Program.university_id == university_id)
    best = None
    for row in db.execute(stmt.limit(500)).scalars().all():
        name = (row.name or "").casefold()
        if name and name in low and (best is None or len(name) > len(best.name or "")):
            best = row
    return best


def _assessment_data(result: Dict[str, Any]) -> Dict[str, Any]:
    """The slice of an assessment that belongs in an answer's evidence block.

    Only *verified* requirement values go in: the answer may quote those, and claim validation must
    not be able to support a figure from a requirement whose evidence is pending or disputed.
    """
    verified = [d for d in result["dimensions"]
                if d["evidence_status"] == "VERIFIED" and (d.get("requirement") or {}).get("value")]
    return {
        "verdict": result["verdict"],
        "verdict_label": result["verdict_label"],
        "verified_requirements": [
            {"label": d["label"], "value": d["requirement"]["value"],
             "source_url": (d.get("evidence") or {}).get("source_url")}
            for d in verified
        ],
        "unknown_dimensions": [d["label"] for d in result["dimensions"]
                               if d["mandatory"] and d["outcome"] == "UNKNOWN"],
        "unsatisfied_dimensions": [d["label"] for d in result["dimensions"]
                                   if d["mandatory"] and d["outcome"] == "NOT_SATISFIED"],
        "missing_information": [item["ask"] for item in result["missing_information"]],
        "evaluator_version": result["evaluator_version"],
    }


def _eligibility_answer(db: Session, question: str, named, scope, context: Dict[str, Any], *,
                        enforce_policy: bool = True) -> Dict[str, Any]:
    """One eligibility question, answered by the deterministic assessment engine.

    The shape of every branch is the same: say what the record states, say what is unknown, ask only
    for the information that is actually missing. No branch lists requirements under a verdict it did
    not earn.
    """
    from app.services import eligibility_assessment as engine

    facts = applicant_facts(question, context)
    scope_payload = {"status": scope.status, "reason": None, "clarify_slot": None}
    program = _named_program(db, question, named.id if named is not None else None)
    if program is None:
        candidates = search_programs(db, limit=4, enforce_policy=enforce_policy, scope=scope,
                                     university_id=named.id if named is not None else None)
        if len(candidates) == 1:
            program = _named_program(db, candidates[0]["name"], candidates[0]["university_id"])
        if program is None:
            where = f" at {named.name}" if named is not None else ""
            names = ", ".join(c["name"] for c in candidates[:3])
            detail = (f" More than one programme matches: {names}. Tell me which one you mean."
                      if candidates else
                      " Tell me the institution and the programme, for example "
                      "'MSc Artificial Intelligence at the University of Texas at Arlington'.")
            return {
                "intent": "check_eligibility",
                "answer": (f"I can't assess eligibility{where} without knowing which programme you "
                           f"mean. Eligibility is decided programme by programme, and a general "
                           f"admissions page is not a Bangladesh-specific acceptance.{detail}"),
                "data": {"eligibility_assessment": {
                    "verdict": engine.UNKNOWN,
                    "verdict_label": engine.VERDICT_LABELS[engine.UNKNOWN],
                }},
                "citations": [], "grounded": False, "disclaimer": None,
                "scope": scope_payload,
            }

    result = engine.assess(db, program, facts)
    university_name = getattr(getattr(program, "university", None), "name", None) or "this institution"
    where = f"{program.name} at {university_name}"
    lines: List[str] = [engine.explain_for_student(result, where)]

    verified = [d for d in result["dimensions"]
                if d["evidence_status"] == "VERIFIED" and (d.get("requirement") or {}).get("value")]
    if verified:
        lines.append("Entry requirements the institution's verified record states. These are "
                     "requirements, not an assessment of you:")
        for dim in verified[:6]:
            lines.append(f"- {dim['label']}: {dim['requirement']['value']}")
    unknown = [d["label"] for d in result["dimensions"]
               if d["mandatory"] and d["outcome"] == engine.OUTCOME_UNKNOWN]
    if unknown:
        lines.append("Not established, and not guessed: " + "; ".join(unknown) + ".")
    asks = [item["ask"] for item in result["missing_information"]]
    if asks:
        lines.append("To take this further I would need only: " + "; ".join(asks[:4]) + ".")

    citations = [{"label": c["label"], "url": c["url"], "verified_at": c.get("verified_at")}
                 for c in result["citations"] if c.get("url")][:5]
    return {"intent": "check_eligibility", "answer": "\n".join(lines),
            "data": {"eligibility_assessment": _assessment_data(result)},
            "citations": citations, "grounded": bool(citations), "disclaimer": None,
            "scope": scope_payload}


def _render(intent: str, data: Dict[str, Any]) -> str:
    if data.get("universities"):
        lines = ["Here is what the verified institutional record holds:"]
        for u in data["universities"][:4]:
            line = f"- {u['name']} ({u.get('country') or 'country not recorded'})"
            if u.get("campus"):
                line += f"\n  Campus: {u['campus']}"
            elif u.get("city"):
                line += f"\n  City: {u['city']}"
            if u.get("website"):
                line += f"\n  Official site: {u['website']}"
            links = u.get("admissions_links") or []
            by_level = {item["level"]: item["url"] for item in links}
            if by_level.get("general"):
                line += f"\n  International admissions: {by_level['general']}"
            elif u.get("international_website"):
                line += f"\n  International admissions: {u['international_website']}"
            cycles_by_level = {item["level"]: (item.get("cycle") or {}) for item in links}
            if by_level.get("undergraduate"):
                line += f"\n  Undergraduate admissions page: {by_level['undergraduate']}"
                if cycles_by_level.get("undergraduate", {}).get("label"):
                    line += f"\n    Cycle: {cycles_by_level['undergraduate']['label']}"
            if by_level.get("graduate"):
                line += f"\n  Graduate admissions page: {by_level['graduate']}"
                if cycles_by_level.get("graduate", {}).get("label"):
                    line += f"\n    Cycle: {cycles_by_level['graduate']['label']}"
            if by_level.get("doctoral"):
                line += f"\n  Doctoral admissions page: {by_level['doctoral']}"
                if cycles_by_level.get("doctoral", {}).get("label"):
                    line += f"\n    Cycle: {cycles_by_level['doctoral']['label']}"
            if u.get("institution_type"):
                line += f"\n  Type: {u['institution_type']}"
            lines.append(line)
        lines.append("Details not shown here are not yet verified in our records, so they are left out "
                     "rather than guessed.")
        return "\n".join(lines)
    if data.get("programs"):
        lines = ["Here is what the verified programme database currently holds:"]
        for p in data["programs"][:5]:
            bits = [f"- {p['university']} ({p['country']}) - {p['name']}"]
            if p.get("tuition_annual"):
                bits.append(f"  Tuition: {p['currency']} {p['tuition_annual']:,.0f}/year")
            if p.get("min_cgpa"):
                bits.append(f"  Minimum CGPA: {p['min_cgpa']}")
            if p.get("ielts_overall"):
                bits.append(f"  IELTS: {p['ielts_overall']}")
            if p.get("intakes"):
                bits.append(f"  Intakes: {', '.join(p['intakes'][:3])}")
            lines.append("\n".join(bits))
        lines.append("Every figure above is linked to its official source with a verification date.")
        return "\n".join(lines)
    if data.get("scholarships"):
        lines = ["Scholarships currently recorded with published eligibility criteria:"]
        for s in data["scholarships"][:5]:
            amount = f"{s['percentage']}% tuition" if s.get("percentage") else (
                f"{s['currency']} {s['amount_value']:,.0f}" if s.get("amount_value") else "Variable")
            lines.append(f"- {s['name']} ({amount}) - deadline {s.get('deadline') or 'see source'}")
        lines.append("Eligibility statements describe published criteria only - they are not an award prediction.")
        return "\n".join(lines)
    if data.get("faculty"):
        lines = ["Faculty members with documented research overlap:"]
        for f in data["faculty"][:5]:
            lines.append(f"- {f['name']} ({f['university']}) - {', '.join(f['research_interests'][:4])}")
        lines.append("Contact details are shown only where published on an official or public professional source.")
        return "\n".join(lines)
    return UNAVAILABLE_MESSAGE


def _guess_degree(text: str) -> str:
    low = text.lower()
    if any(k in low for k in ["phd", "doctor", "supervisor"]):
        return "PHD"
    if any(k in low for k in ["master", "msc", "ms ", "mba", "postgrad"]):
        return "MASTER"
    if any(k in low for k in ["bachelor", "bsc", "undergrad"]):
        return "BACHELOR"
    return ""


def _guess_subject(text: str) -> str:
    low = text.lower()
    for s in ["artificial intelligence", "data science", "computer science", "business analytics", "public health",
              "nursing", "mechanical", "civil", "electrical", "cyber security", "finance", "mba", "economics"]:
        if s in low:
            return s
    return ""


def _guess_country(db: Session, text: str) -> str:
    """The destination named in the question, resolved through the destination catalogue.

    Uses the same resolver as the public filters, so "UK", "Scotland" and "America" all work and
    an unknown country never silently becomes a different one.
    """
    low = (text or "").lower()
    rows = list(db.execute(select(Country).order_by(func.length(Country.name).desc())).scalars())
    for c in rows:
        if c.name.lower() in low:
            return c.name
    for alias in ("scotland", "america", "usa", "uae", "uk", "britain"):
        if alias in low:
            found = destinations.resolve_destination(db, alias)
            if found is not None:
                return found.name
    return ""


def _guess_interests(text: str) -> List[str]:
    low = text.lower()
    pool = ["nlp", "llm", "rag", "healthcare ai", "clinical nlp", "machine learning", "computer vision",
            "robotics", "cyber security", "bioinformatics", "renewable energy", "generative ai"]
    return [p for p in pool if p in low]


# ------------------------------------------------------- admissions cycle answers (C23)
CYCLE_ABSTAIN = (
    "No admissions cycle is confirmed in our verified record for this institution. "
    "The verified admissions page is listed below; which cycle it covers has not been verified, "
    "so I won't assume one from the current year or from the page address."
)
CYCLE_ASK_WHICH = (
    "Tell me which university you mean, and I'll check which admissions cycle our verified record "
    "places its admissions guide in."
)
_WINDOW_WORDS = ("window", "open", "opens", "opened", "close", "closes", "closed", "deadline",
                 "deadline passed", "still valid", "accepting applications", "apply")


#: Words that appear in many institution names and therefore identify nothing on their own.
_NAME_STOPWORDS = {"university", "universities", "college", "institute", "school", "the", "of",
                   "and", "for", "at", "in", "de", "dela", "national", "state"}


def _plausibly_names(candidate: str, name: str) -> bool:
    """Whether ``candidate`` plausibly refers to the institution called ``name``.

    ``ILIKE '%candidate%'`` is not a name match: measured (Campaign 25), the question "universities
    in South Korea" produced the candidate "South", which matched "**South**ern Illinois University
    Carbondale" and turned a destination question into a statement about one American university.
    A candidate matches only when every distinctive word in it appears as a whole word in the name,
    so "South Korea" cannot match a university that mentions neither word in full.
    """
    wanted = {w for w in re.findall(r"[a-z0-9]+", (candidate or "").lower())
              if len(w) > 2 and w not in _NAME_STOPWORDS}
    if not wanted:
        return False
    have = set(re.findall(r"[a-z0-9]+", (name or "").lower()))
    return wanted.issubset(have)


def institution_for_question(db: Session, question: str) -> Optional[University]:
    """The institution a question names, or None.

    Deliberately the same candidate generator the institution lookup uses, so a cycle question and
    an identity question cannot disagree about which institution was named. No substitution is
    made: a question naming nothing matches nothing.
    """
    from app.services import institutions as institutions_service

    seen: set[int] = set()
    for candidate in institution_query(question)[:24]:
        # A recorded alias (a former name, an abbreviation) names the institution just as its
        # current name does: "Is Tokyo Institute of Technology accepting students?" is a question
        # about one institution, and the answer must not be another one's.
        rows = db.execute(
            select(University).options(selectinload(University.country))
            .where(University.is_published.is_(True),
                   or_(University.name.ilike(f"%{candidate}%"),
                       institutions_service.alias_clause(candidate)))
            .order_by(func.length(University.name)).limit(3)
        ).scalars().all()
        for row in rows:
            if row.id in seen or not _plausibly_names(candidate, row.name):
                continue
            return row
    return None

def admissions_cycle_answer(db: Session, question: str, *, enforce_policy: bool = True) -> Dict[str, Any]:
    """Answer an admissions-cycle question from approved cycle metadata only.

    The shape of every answer is: the cycle wording the institution published, taken from a row a
    reviewer approved, plus the page it came from. When there is no approved cycle the answer says
    so and names the verified page, instead of substituting the current year (Objective E).
    """
    uni = institution_for_question(db, question)
    if uni is None:
        return {"answer": CYCLE_ASK_WHICH, "data": {}, "citations": [], "disclaimer": None}

    if enforce_policy and not policy.evaluate_record(db, uni).usable:
        # The institution record itself is not currently presentable; do not build on it.
        return {"answer": UNAVAILABLE_MESSAGE, "data": {}, "citations": [], "disclaimer": None}

    links = admissions_service.admissions_links(db, uni.id)
    cycles = admissions_service.institution_cycles(db, uni.id)
    pages = [{"level": link["level"], "url": link["url"], "verified_at": link["verified_at"],
              "verification_status": link["verification_status"],
              "needs_revalidation": link["needs_revalidation"], "verified": True}
             for link in links]
    citations = [{"label": f"{uni.name} - {link['level']} admissions page", "url": link["url"],
                  "verified_at": link["verified_at"]} for link in links]

    if not cycles:
        data: Dict[str, Any] = {"admissions_pages": pages} if pages else {}
        if not pages:
            return {"answer": UNAVAILABLE_MESSAGE, "data": {}, "citations": [], "disclaimer": None}
        return {"answer": f"{CYCLE_ABSTAIN}\n\n{_pages_text(uni, pages)}", "data": data,
                "citations": citations, "disclaimer": None}

    data = {"admissions_cycles": cycles, "admissions_pages": pages}
    text = _cycle_answer_text(uni, question, cycles, pages)
    return {"answer": text, "data": data, "citations": citations, "disclaimer": None}


def _cycle_answer_text(uni: University, question: str, cycles: List[Dict[str, Any]],
                       pages: List[Dict[str, Any]]) -> str:
    low = (question or "").lower()
    newest = cycles[0]
    # A question is parsed as a question: "the 2027 guide" is how a student names a cycle, while the
    # same words in a page's navigation menu are noise (see ``cycles.extract_cycle``).
    requested = cycles_mod.extract_cycle(question, question=True)
    wants_window = any(word in low for word in _WINDOW_WORDS)
    wants_history = any(word in low for word in ("historical", "previous", "older", "past ", "was the"))
    wants_compare = "compare" in low or "newer than" in low or "difference" in low

    lines: List[str] = []

    if wants_window:
        with_dates = [c for c in cycles if c.get("application_opens") or c.get("application_closes")]
        if requested is not None and not requested.get("conflict"):
            # A question that names a cycle asks about *that* cycle's window. Answering with another
            # cycle's dates because it happens to have some would be a substitution - and answering
            # a named cycle we hold no approved record of must not silently become the newest one.
            matched = _match_cycle(cycles, requested)
            if matched is None:
                return "\n".join(line for line in (
                    f"I have no approved admissions cycle matching {requested.get('official_label')!r} "
                    f"for {uni.name}, so I can't say anything about its application window. "
                    "Here is what is on record instead.",
                    _pages_text(uni, pages)) if line)
            with_dates = [matched] if matched in with_dates else []
        if not with_dates:
            matched_window = (_match_cycle(cycles, requested)
                              if requested is not None and not requested.get("conflict") else None)
            whose: Dict[str, Any] = matched_window or newest
            lines.append(
                f"The verified {_level_phrase(whose)} guide for {uni.name} states the admissions "
                f"cycle as {whose['label']}, but it publishes no application dates in our record, "
                "so I can't say whether the application window is open or closed.")
        else:
            cycle = with_dates[0]
            window = (f"from {cycle['application_opens']} to {cycle['application_closes']}"
                      if cycle.get("application_opens") and cycle.get("application_closes")
                      else (f"closing on {cycle['application_closes']}"
                            if cycle.get("application_closes")
                            else f"opening on {cycle['application_opens']}"))
            lines.append(
                f"The verified {_level_phrase(cycle)} guide for {uni.name} states an application "
                f"window {window}, and our record places it as {cycle['lifecycle'].lower()} today.")
        lines.append("Application dates change; confirm them on the official page before you apply.")
        lines.append(_pages_text(uni, pages))
        return "\n".join(line for line in lines if line)

    if wants_compare and len(cycles) > 1:
        newer, older = cycles[0], cycles[1]
        comparison = ("newer" if cycles_mod.is_newer(newer, older) else "not newer")
        lines.append(
            f"For {uni.name} our verified record holds the {older['label']} guide and the "
            f"{newer['label']} guide. The {newer['label']} guide is {comparison} than the "
            f"{older['label']} one on the cycle the institution states.")
        lines.extend(_cycle_lines(cycles))
        lines.append(_pages_text(uni, pages))
        return "\n".join(line for line in lines if line)

    wants_currency = any(word in low for word in ("current", "still valid", "up to date",
                                                  "in force", "still current", "valid"))
    if wants_currency and not wants_history:
        # "Is this the current guide?" is not the same question as "which cycle is it?". With no
        # stated dates there is nothing that can make a cycle current, and saying "yes" would be a
        # freshness claim we cannot support.
        match = _match_cycle(cycles, requested) if requested and not requested.get("conflict") else newest
        subject = match or newest
        if subject["lifecycle"] in ("HISTORICAL", "CLOSED"):
            lines.append(
                f"No. Our record places the {_level_phrase(subject)} guide for {uni.name} in the "
                f"{subject['label']} cycle and marks it {subject['lifecycle'].lower()}, so it is not "
                "current admissions guidance.")
        elif subject["lifecycle"] == "OPEN":
            lines.append(
                f"Our record places the {_level_phrase(subject)} guide for {uni.name} in the "
                f"{subject['label']} cycle and its stated application window is open until "
                f"{subject['application_closes']}.")
        elif subject["lifecycle"] == "UPCOMING":
            lines.append(
                f"Our record places the {_level_phrase(subject)} guide for {uni.name} in the "
                f"{subject['label']} cycle; the stated application window opens "
                f"{subject['application_opens']}.")
        else:
            lines.append(
                f"Our record places the {_level_phrase(subject)} guide for {uni.name} in the "
                f"{subject['label']} cycle, but the source publishes no application dates, so I "
                "can't confirm that it is current.")
        lines.extend(_cycle_lines(cycles[:6]))
        lines.append(_pages_text(uni, pages))
        return "\n".join(line for line in lines if line)

    if requested is not None and not requested.get("conflict") and not wants_history:
        match = _match_cycle(cycles, requested)
        if match is not None:
            lines.append(
                f"Yes. Our verified record places the {_level_phrase(match)} admissions guide for "
                f"{uni.name} in the {match['label']} cycle"
                + (f", and it is marked {match['lifecycle'].lower()} today."
                   if match["lifecycle"] in ("HISTORICAL", "CLOSED") else "."))
            lines.extend(_cycle_lines([match]))
        else:
            lines.append(
                f"Our verified record does not place any {uni.name} admissions guide in that cycle. "
                f"The newest guide we have verified is {newest['label']} "
                f"({_level_phrase(newest)} admissions).")
            lines.extend(_cycle_lines(cycles))
        lines.append(_pages_text(uni, pages))
        return "\n".join(line for line in lines if line)

    if wants_history:
        historical = [c for c in cycles if c["lifecycle"] == "HISTORICAL"]
        if historical:
            for cycle in historical:
                lines.append(
                    f"{uni.name} published a {cycle['label']} admissions guide "
                    f"({_level_phrase(cycle)} admissions). Our record marks that cycle historical, "
                    "so it is not current admissions guidance.")
            current = [c for c in cycles if c["lifecycle"] != "HISTORICAL"]
            if current:
                lines.append(f"The newest cycle we have verified is {current[0]['label']}.")
        else:
            lines.append(
                f"None of the verified admissions cycles we hold for {uni.name} is marked "
                f"historical. The newest is {newest['label']} ({_level_phrase(newest)} admissions).")
            lines.extend(_cycle_lines(cycles))
        lines.append(_pages_text(uni, pages))
        return "\n".join(line for line in lines if line)

    # No verification timestamp in the prose: the date is shown next to the source on the
    # university page and in the API, and repeating an ISO timestamp here invites a reader to
    # treat the date of our check as a fact about the cycle.
    qualifier = ""
    if newest["lifecycle"] == "HISTORICAL":
        qualifier = (" - and our record marks that cycle historical, so it is not current "
                     "admissions guidance")
    elif newest["lifecycle"] == "CLOSED":
        qualifier = " - and its stated application window has closed"
    lines.append(
        f"The newest admissions cycle verified in our record for {uni.name} is "
        f"{newest['label']} ({_level_phrase(newest)} admissions){qualifier}.")
    if len(cycles) > 1:
        lines.append("All verified cycles we hold for this institution:")
        lines.extend(_cycle_lines(cycles))
    else:
        lines.append("It is the only admissions cycle we have verified for this institution.")
    if len(pages) > 1:
        lines.append(
            "Each admissions level has its own page and may be at a different cycle; "
            "the list below shows the verified pages.")
    lines.append(_pages_text(uni, pages))
    return "\n".join(line for line in lines if line)


def _match_cycle(cycles: List[Dict[str, Any]], requested: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """The verified cycle a requested label refers to, or None.

    Exact identity first (normalized form, then the institution's own wording). A bare year is only
    used as a fallback and only when it names exactly one cycle: "the 2027 guide" must not be
    answered with a 2027-2028 guide just because both start in 2027.
    """
    for cycle in cycles:
        if requested.get("normalized") and cycle.get("normalized") == requested["normalized"]:
            return cycle
    wanted = (requested.get("official_label") or "").strip().lower()
    for cycle in cycles:
        if wanted and wanted == (cycle.get("label") or "").lower():
            return cycle
    if requested.get("start_year"):
        same_year = [c for c in cycles if c.get("start_year") == requested["start_year"]]
        if len(same_year) == 1:
            return same_year[0]
    return None


def _cycle_lines(cycles: List[Dict[str, Any]]) -> List[str]:
    out = []
    for cycle in cycles[:6]:
        detail = f"- {cycle['label']} - {_level_phrase(cycle)} admissions, {cycle['lifecycle'].lower()}"
        if cycle.get("application_closes"):
            out.append(f"{detail}, application window closes {cycle['application_closes']}")
        elif cycle.get("application_opens"):
            out.append(f"{detail}, application window opens {cycle['application_opens']}")
        else:
            out.append(f"{detail}, no application dates published")
        if cycle.get("superseded_by"):
            out[-1] += f" (superseded by {cycle['superseded_by']})"
    return out


def _level_phrase(cycle: Dict[str, Any]) -> str:
    return {"general": "general", "undergraduate": "undergraduate",
            "graduate": "graduate", "doctoral": "doctoral"}.get(
        cycle.get("level") or "", "admissions")


def _pages_text(uni: University, pages: List[Dict[str, Any]]) -> str:
    if not pages:
        return ""
    lines = [f"Verified admissions page for {uni.name}:"]
    for page in pages:
        note = " (this page has changed since we verified it)" if page.get("needs_revalidation") else ""
        lines.append(f"- {page['level']} admissions: {page['url']}{note}")
    return "\n".join(lines)
