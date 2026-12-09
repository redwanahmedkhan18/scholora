/**
 * Campaign 76 — the presentation rules, checked against the *real* assessment payloads produced this
 * campaign (three evidence classes: captured-but-unreviewed, production claim pattern, and a fixture
 * where a reviewer approval exists).
 *
 * The payloads below are trimmed copies of the JSON emitted by
 * `scripts/campaign76_eligibility_assessments.py`; the assertions are the ones a student's screen
 * depends on.
 */
import test from "node:test";
import assert from "node:assert/strict";

import {
  type EligibilityAssessment,
  EVIDENCE_LABEL,
  OUTCOME_LABEL,
  VERDICT_STYLE,
  dimensionsToShow,
  evidenceScope,
  isEligible,
  reassessmentRequired,
  verdictOf,
} from "../src/lib/eligibility.ts";

const REAL_UNKNOWN: EligibilityAssessment = {
  verdict: "UNKNOWN",
  verdict_label: "We cannot determine this from official evidence we hold",
  explanation: "Cannot be determined from official evidence we hold: Academic equivalency.",
  computed_at: "2026-12-08T07:51:12.345678Z",
  evaluator_version: "campaign75.1",
  policy_version: "2026-11.1",
  missing_information: [],
  citations: [],
  conflicts: [],
  dimensions: [
    {
      key: "academic_equivalency",
      label: "Academic equivalency",
      scope: "bangladesh",
      mandatory: true,
      requirement: { value: "Bangladesh eligibility not verified" },
      evidence_status: "NEEDS_REVIEW",
      applicant_status: "NOT_ASSESSED",
      outcome: "UNKNOWN",
      missing_information: [],
      notes: [
        "A Bangladesh-specific statement is recorded for this institution but no reviewer has approved it, so it is not used.",
      ],
      evidence: {
        source_url: "https://www.coventry.ac.uk/international-students-hub/entry-requirements/",
        verified_at: null,
        evidence_excerpt: "Recruitment is currently paused.",
        evidence_scope: "Bangladesh",
      },
    },
  ],
};

const PRODUCTION_PATTERN: EligibilityAssessment = {
  verdict: "CONFLICTING_EVIDENCE",
  explanation: "Our verification register holds an unresolved conflict for: English language requirement, so no decision is made until a reviewer resolves it.",
  computed_at: "2026-12-08T07:51:12.345678Z",
  evaluator_version: "campaign75.1",
  policy_version: "2026-11.1",
  missing_information: [],
  citations: [],
  conflicts: ["program_requirement:1"],
  dimensions: [
    {
      key: "english_language",
      label: "English language requirement",
      scope: "programme",
      mandatory: true,
      requirement: { value: "IELTS 6.5" },
      evidence_status: "CONFLICTING",
      applicant_status: "NOT_ASSESSED",
      outcome: "CONFLICTING_EVIDENCE",
      missing_information: [],
      notes: ["Our verification register records an unresolved conflict for this requirement, so the value cannot be used."],
      evidence: { source_url: "https://example.edu/entry", verified_at: null, evidence_excerpt: null },
    },
  ],
};

const FIXTURE_ELIGIBLE: EligibilityAssessment = {
  verdict: "ELIGIBLE",
  explanation: "Every mandatory requirement we hold verified evidence for is satisfied by the information you provided. The institution still makes the admission decision.",
  computed_at: "2026-12-08T07:51:12.345678Z",
  evaluator_version: "campaign75.1",
  policy_version: "2026-11.1",
  missing_information: [],
  citations: [{ label: "Academic equivalency — verified", url: "https://c76-fixture.example.edu/bangladesh" }],
  conflicts: [],
  dimensions: [
    {
      key: "grading_comparability",
      label: "Minimum CGPA",
      scope: "programme",
      mandatory: true,
      requirement: { value: "2.25 on a 4 scale" },
      provided: { value: "3.05 on a 4 scale" },
      evidence_status: "VERIFIED",
      applicant_status: "SATISFIED",
      outcome: "SATISFIED",
      missing_information: [],
      notes: [],
      evidence: { source_url: "https://c76-fixture.example.edu/entry-requirements", verified_at: "2026-12-08T07:49:00", evidence_excerpt: "2.25 CGPA (on a 4.0 scale)" },
    },
  ],
};

test("a captured-but-unreviewed assessment is never presented as eligible", () => {
  assert.equal(verdictOf(REAL_UNKNOWN), "UNKNOWN");
  assert.equal(isEligible(REAL_UNKNOWN), false);
  assert.doesNotMatch(VERDICT_STYLE.UNKNOWN.className, /emerald/);
});

test("an unresolved conflict is shown as a conflict, not as a verdict", () => {
  assert.equal(verdictOf(PRODUCTION_PATTERN), "CONFLICTING_EVIDENCE");
  assert.equal(isEligible(PRODUCTION_PATTERN), false);
  assert.match(VERDICT_STYLE.CONFLICTING_EVIDENCE.label.toLowerCase(), /review/);
  assert.ok(PRODUCTION_PATTERN.conflicts?.length);
});

test("only a verified, satisfied decision earns the success styling", () => {
  assert.equal(verdictOf(FIXTURE_ELIGIBLE), "ELIGIBLE");
  assert.equal(isEligible(FIXTURE_ELIGIBLE), true);
  assert.match(VERDICT_STYLE.ELIGIBLE.className, /emerald/);
});

test("the Bangladesh scope of a passage is available to the card", () => {
  assert.equal(evidenceScope(REAL_UNKNOWN.dimensions[0]), "Bangladesh");
  assert.equal(evidenceScope(PRODUCTION_PATTERN.dimensions[0]), null);
});

test("the institution's own words are carried to the surface, not a paraphrase", () => {
  const excerpt = REAL_UNKNOWN.dimensions[0].evidence.evidence_excerpt ?? "";
  assert.equal(excerpt, "Recruitment is currently paused.");
  assert.equal(EVIDENCE_LABEL.NEEDS_REVIEW, "Requirement not yet verified");
});

test("the applicant data used is visible for a compared dimension", () => {
  const provided = FIXTURE_ELIGIBLE.dimensions[0].provided ?? {};
  assert.equal(provided.value, "3.05 on a 4 scale");
  assert.equal(OUTCOME_LABEL.SATISFIED, "Satisfied");
});

test("a stale assessment requires re-assessment and is not shown as current", () => {
  const stale = { ...FIXTURE_ELIGIBLE, stale: true, stored_verdict: "ELIGIBLE" as const, current_verdict: "UNKNOWN" as const };
  assert.equal(reassessmentRequired(stale), true);
  assert.equal(reassessmentRequired(FIXTURE_ELIGIBLE), false);
});

test("dimensions that do not apply are not listed as findings", () => {
  const withNotApplicable = {
    ...REAL_UNKNOWN,
    dimensions: [
      ...REAL_UNKNOWN.dimensions,
      {
        key: "documents", label: "Documents", scope: "programme", mandatory: false,
        requirement: { value: "" }, evidence_status: "NOT_FOUND" as const,
        applicant_status: "NOT_ASSESSED", outcome: "NOT_APPLICABLE" as const,
        missing_information: [], notes: [], evidence: {},
      },
    ],
  };
  assert.deepEqual(dimensionsToShow(withNotApplicable).map((d) => d.key), ["academic_equivalency"]);
});
