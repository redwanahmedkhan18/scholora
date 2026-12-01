"""The curated readings shared by every Campaign 28 review artefact.

One dict, three consumers: the review inventory (which builds the queue and the conflict register),
the per-institution packages, and the queue ordering. They used to carry separate copies and
disagreed about the same claim - the queue proposed VERIFIED for RMIT claim 126 while its own
package proposed WITHDRAW (Campaign 28, WT2 finding W1). A sentence written for a reviewer now
has one home.
"""
from __future__ import annotations

from typing import Dict

#: Claims where the reading needs a sentence that a table cannot carry. Keyed by claim id.
CURATED: Dict[int, Dict[str, str]] = {
    114: {
        "proposal": ("VERIFIED as `admissions_page_undergraduate` only if the reviewer accepts "
                     "'first-year' as undergraduate entry"),
        "scope_note": ("the title is 'International First-year Students' and the URL sits under "
                       "`/admissions/apply/international-undergraduate/`; the page never says "
                       "'undergraduate', so the level is the reviewer's decision"),
        "rationale": (
            "The page is titled \"International First-year Students\" and sits under the site's own "
            "`/admissions/apply/international-undergraduate/` path, which is the institution's own "
            "declaration of the level. In US admissions a first-year applicant is the undergraduate "
            "entry route; the page covers application steps, deadlines and entry requirements for that "
            "route."),
        "ambiguity": (
            "The page heading does not contain the word \"undergraduate\"; the level rests on the URL "
            "taxonomy and on \"first-year\" meaning undergraduate entry. If you are not satisfied that "
            "is the same statement, decide NEEDS_REVIEW with a note rather than verifying it."),
        "risk": "Low. The worst case of a wrong call is that an undergraduate applicant is sent to the "
                "undergraduate entry page, which is where the page sends applicants anyway.",
    },
    115: {
        "proposal": ("VERIFIED as `admissions_page_graduate` (covers master's and doctoral) only if "
                     "the reviewer accepts the shared graduate route"),
        "scope_note": ("the title is 'International Graduates' and the page carries master's and "
                       "doctoral priority dates; approving it as the graduate route is accurate but "
                       "it is not master's-only, and it must not also be filed as doctoral"),
        "rationale": (
            "The page is titled \"International Graduates\" and carries separate \"Master's Application "
            "Priority Dates\" and \"Doctoral Application Priority Dates\" sections. It is the "
            "institution's graduate admissions route, and the graduate-level facts on it are specific "
            "to graduate applicants rather than borrowed from undergraduate pages."),
        "ambiguity": (
            "The page serves **master's and doctoral** applicants, while our vocabulary labels the "
            "`graduate` level \"master's\". Approving it as the graduate route is accurate for both, "
            "but it is not a master's-only page - record that in the note. It should not also be filed "
            "under `admissions_page_doctoral`: one URL under two levels is a defect the parity audit "
            "flags."),
        "risk": "Low, provided the note records the wider scope.",
    },
    126: {
        "proposal": "WITHDRAW",
        "scope_note": ("the page is RMIT's `partner` section addressed to employers and recruitment "
                       "agents: its own metadata reads `rmit:partner:recruit students and graduates`, "
                       "and every 'graduate' on it means a graduate being hired"),
        "rationale": (
            "The page is RMIT's `partner` section: its own page metadata reads "
            "`rmit:partner:recruit students and graduates`, and it is addressed to employers and "
            "recruitment agents hiring RMIT graduates. Every occurrence of the word \"graduate\" on it "
            "refers to *employing* graduates, not to graduate admissions. It is not an admissions route "
            "for any level."),
        "ambiguity": "None: the page has no admissions function. It was queued by a keyword rule that "
                     "has since been fixed (Campaign 27, WT2).",
        "risk": "If it were verified, a master's applicant would be sent to an employer page - a "
                "student-facing defect. Withdrawing it keeps the history and the reason.",
    },
    96: {
        "proposal": "WITHDRAW, and decide claim 142 instead",
        "scope_note": ("srh-berlin.de redirects to srh-university.de, the group brand; the institution "
                       "keeps its Berlin campus identity and the group homepage is not its website"),
        "rationale": (
            "`srh-berlin.de` now redirects to the SRH University group site, and the group homepage is "
            "the group's website, not this institution's. The institution is the **Berlin campus**, "
            "which the group publishes at `/en/our-campuses/berlin/` (claim 142). Recording the group "
            "homepage as the institution's website would attribute a 20-campus group to one campus."),
        "ambiguity": (
            "Whether the record should represent the Berlin campus (today's reading) or the whole SRH "
            "University group is an identity decision. This proposal keeps the existing identity and "
            "points the website at the campus page; it does not rename or merge anything."),
        "risk": "Low. Verify the campus page (142) after withdrawing the group homepage (96).",
    },
    97: {
        "proposal": "VERIFIED with a note that the application process is group-wide",
        "scope_note": ("the page is on the SRH University group domain, which is where the Berlin "
                       "campus's application route lives; it is a general admissions page, not a "
                       "level-specific one"),
        "rationale": (
            "The page is the institution's real application route: \"Your application process\" with the "
            "online portal, document list and review steps. It is published by SRH University for all "
            "its campuses, and the Berlin campus page links to it, so it is the route a Berlin applicant "
            "follows."),
        "ambiguity": (
            "It is not Berlin-specific. If you require a campus-specific admissions page, leave this "
            "pending - but the honest note is that the process is centralised, which is a fact about the "
            "institution, not a defect."),
        "risk": "Low; the note carries the scope.",
    },
    142: {
        "proposal": "VERIFIED as the current website; retire the superseded group homepage (96)",
        "scope_note": ("the campus page is the identity-preserving replacement for srh-berlin.de, "
                       "which now redirects to it"),
        "rationale": (
            "`srh-berlin.de` redirects to the SRH University group site; `/en/our-campuses/berlin/` is "
            "the group's own page for this exact campus. Recording it keeps the institution's identity "
            "(Berlin campus) while pointing at a page that is about that campus rather than the group."),
        "ambiguity": (
            "Campaign 27 registered this row after the group-domain decision was opened; it has never "
            "been decided. Retiring 96 is the second half of the same decision."),
        "risk": "Low; it is the narrower, more accurate page for a campus-level record.",
    },
    2: {
        "proposal": "WITHDRAW",
        "scope_note": ("a third-party aggregator is not official evidence, and claim 112 records a "
                       "different figure from the institution's own page; a reviewer decides which "
                       "value the institution states"),
        "rationale": (
            "The row asserts an IELTS requirement of 6.0 for a UTA programme from a **third-party "
            "aggregator** (`third-party-aggregator.example.com`), which is not an official source, and "
            "the institution's own pages state 6.5 (recorded separately from the official page). It is "
            "kept as `CONFLICTING` history; withdrawing it keeps the record and the reason."),
        "ambiguity": "None: the source is not official and the value is contradicted.",
        "risk": "If left as-is, nothing is shown (conflicting rows are withheld), but it keeps a "
                "third-party figure in the register.",
    },
    3: {
        "proposal": "CONFLICTING with a note (or withdraw), not a re-verification",
        "scope_note": ("28000 is not stated near a fee statement on uta.edu/tuition, so the claim "
                       "cannot be certified against its source"),
        "rationale": (
            "The row is `OUTDATED`, and re-reading the recorded page settles it: `uta.edu/tuition` "
            "answers 200 and publishes tuition and scholarship information, but the recorded figure "
            "**28000 does not appear on it at all** (nor as `28,000`). The evidence on file therefore "
            "does not describe the number that was stored, so re-verifying would certify a figure the "
            "page does not state."),
        "ambiguity": (
            "The right replacement depends on which cohort the number described (resident/non-resident, "
            "undergraduate/graduate, which year). A reviewer can record a *new* tuition claim from the "
            "page's own table, with the category and year in the note - that is more useful than "
            "restoring an unattributable figure."),
        "risk": "Medium: a fee figure is what a student acts on. Do not re-verify without locating the "
                "number on the page.",
    },
}

