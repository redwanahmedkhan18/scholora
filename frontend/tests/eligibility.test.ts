/**
 * Campaign 75 — how an eligibility verdict may be presented.
 *
 * The rule under test: the interface cannot make a verdict look stronger than the engine made it.
 * Only ELIGIBLE is green, an unknown result is never rendered as a rejection, and nothing here
 * produces a probability or a confidence number.
 */
import test from "node:test";
import assert from "node:assert/strict";

import {
  type EligibilityAssessment,
  type EligibilityDimension,
  OUTCOME_LABEL,
  VERDICT_STYLE,
  dimensionsToShow,
  isEligible,
  verdictOf,
} from "../src/lib/eligibility.ts";

function dim(partial: Partial<EligibilityDimension>): EligibilityDimension {
  return {
    key: "english_language",
    label: "English language requirement",
    scope: "programme",
    mandatory: true,
    requirement: { value: "IELTS 6.5" },
    evidence_status: "VERIFIED",
    applicant_status: "SATISFIED",
    outcome: "SATISFIED",
    missing_information: [],
    notes: [],
    evidence: { source_url: "https://example.edu/entry", verified_at: "2026-12-01T00:00:00Z" },
    ...partial,
  };
}

function assessment(partial: Partial<EligibilityAssessment>): EligibilityAssessment {
  return {
    verdict: "UNKNOWN",
    dimensions: [dim({})],
    missing_information: [],
    citations: [],
    ...partial,
  };
}

test("only ELIGIBLE is styled as a success", () => {
  assert.match(VERDICT_STYLE.ELIGIBLE.className, /emerald/);
  for (const verdict of ["NOT_ELIGIBLE", "CONDITIONALLY_ELIGIBLE", "INSUFFICIENT_INFORMATION",
    "UNKNOWN", "CONFLICTING_EVIDENCE"] as const) {
    assert.doesNotMatch(VERDICT_STYLE[verdict].className, /emerald/,
      `${verdict} must not borrow the success styling`);
  }
});

test("an unknown verdict is never worded as a rejection", () => {
  assert.doesNotMatch(VERDICT_STYLE.UNKNOWN.label.toLowerCase(), /reject|fail|not eligible/);
  assert.match(VERDICT_STYLE.UNKNOWN.label.toLowerCase(), /unknown/);
});

test("a missing or malformed payload degrades to UNKNOWN, never to eligible", () => {
  assert.equal(verdictOf(null), "UNKNOWN");
  assert.equal(verdictOf(undefined), "UNKNOWN");
  assert.equal(verdictOf({} as EligibilityAssessment), "UNKNOWN");
  assert.equal(isEligible(assessment({ verdict: "NOT_ELIGIBLE" })), false);
  assert.equal(isEligible(assessment({ verdict: "ELIGIBLE" })), true);
});

test("dimensions that do not apply are not shown as findings", () => {
  const shown = dimensionsToShow(assessment({
    dimensions: [
      dim({ key: "academic_equivalency", outcome: "NOT_APPLICABLE", requirement: {} }),
      dim({ key: "grading_comparability", outcome: "UNKNOWN" }),
    ],
  }));
  assert.deepEqual(shown.map((d) => d.key), ["grading_comparability"]);
});

test("every outcome has a plain-English label", () => {
  for (const outcome of Object.keys(OUTCOME_LABEL)) {
    assert.ok(OUTCOME_LABEL[outcome as keyof typeof OUTCOME_LABEL].length > 3);
  }
});

test("no eligibility presentation exposes a probability", () => {
  const blob = JSON.stringify({
    labels: OUTCOME_LABEL,
    style: VERDICT_STYLE,
    shown: dimensionsToShow(assessment({})),
  }).toLowerCase();
  assert.doesNotMatch(blob, /chance|probability|likelihood|odds/);
});
