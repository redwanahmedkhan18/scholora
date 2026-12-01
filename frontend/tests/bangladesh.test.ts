/**
 * Campaign 24 — the Bangladesh eligibility label a student reads.
 *
 * The rule under test: a status is never upgraded by the UI. Anything the API did not mark
 * `verified` renders as "not verified", whatever string it carries, and no state is ever worded as
 * an acceptance.
 */
import test from "node:test";
import assert from "node:assert/strict";

import {
  NOT_VERIFIED,
  type BangladeshEligibility,
  bangladeshLabel,
  bangladeshStatus,
  isBangladeshWarning,
} from "../src/lib/bangladesh.ts";

function make(partial: Partial<BangladeshEligibility>): BangladeshEligibility {
  return {
    status: NOT_VERIFIED,
    label: "",
    verified: false,
    scope: "university",
    source_url: null,
    verified_at: null,
    ...partial,
  };
}

test("a missing payload is not verified", () => {
  assert.equal(bangladeshStatus(null), NOT_VERIFIED);
  assert.equal(bangladeshStatus(undefined), NOT_VERIFIED);
});

test("a verified-looking status the API did not verify stays not verified", () => {
  const value = make({ status: "VERIFIED_BANGLADESH_ELIGIBLE", verified: false });
  assert.equal(bangladeshStatus(value), NOT_VERIFIED);
  assert.equal(bangladeshLabel(value), "Bangladesh eligibility not verified");
});

test("a verified status is kept", () => {
  const value = make({ status: "VERIFIED_BANGLADESH_ELIGIBLE", verified: true });
  assert.equal(bangladeshStatus(value), "VERIFIED_BANGLADESH_ELIGIBLE");
});

test("a verified acceptance is worded as verified, never as a guarantee", () => {
  const label = bangladeshLabel(make({ status: "VERIFIED_BANGLADESH_ELIGIBLE", verified: true }));
  assert.match(label, /verified/);
  assert.doesNotMatch(label.toLowerCase(), /guarantee/);
});

test("unconfirmed international admissions never become eligibility", () => {
  // The claim ("international admissions are open") is verified; the Bangladesh-specific part is
  // not, and the label has to say both things at once.
  const label = bangladeshLabel(
    make({ status: "INTERNATIONAL_ADMISSIONS_OPEN_BANGLADESH_UNCONFIRMED", verified: true }),
  );
  assert.match(label, /not confirmed/);
  assert.doesNotMatch(label, /accepted/);
});

test("an unverified unconfirmed claim reads as not verified", () => {
  const label = bangladeshLabel(
    make({ status: "INTERNATIONAL_ADMISSIONS_OPEN_BANGLADESH_UNCONFIRMED", verified: false }),
  );
  assert.equal(label, "Bangladesh eligibility not verified");
});

test("a restriction is reported as an official statement", () => {
  const label = bangladeshLabel(
    make({ status: "BANGLADESH_QUALIFICATION_RESTRICTED", verified: true }),
  );
  assert.match(label, /restricted/);
});

test("the default label is not verified", () => {
  assert.equal(bangladeshLabel(make({})), "Bangladesh eligibility not verified");
});

test("every state except a verified acceptance is flagged", () => {
  assert.equal(isBangladeshWarning(make({})), true);
  assert.equal(isBangladeshWarning(
    make({ status: "INTERNATIONAL_ADMISSIONS_OPEN_BANGLADESH_UNCONFIRMED", verified: true }),
  ), true);
  assert.equal(isBangladeshWarning(
    make({ status: "BANGLADESH_QUALIFICATION_RESTRICTED", verified: true }),
  ), true);
  assert.equal(isBangladeshWarning(
    make({ status: "VERIFIED_BANGLADESH_ELIGIBLE", verified: true }),
  ), false);
});
