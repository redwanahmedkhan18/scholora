import test from "node:test";
import assert from "node:assert/strict";

import {
  availabilityCheckedOn,
  availabilityDetail,
  availabilityLabel,
  availabilityState,
  availabilityTone,
  isScoped,
} from "../src/lib/availability.ts";

const reading = (over: Record<string, unknown> = {}) => ({
  state: "UNKNOWN",
  evidence: null,
  scoped_states: [],
  checked_at: "2026-12-05T00:00:00Z",
  ...over,
});

test("an unknown state string is narrowed to UNKNOWN rather than rendered", () => {
  assert.equal(availabilityState({ state: "SOMETHING_NEW" }), "UNKNOWN");
  assert.equal(availabilityState(null), "UNKNOWN");
  assert.equal(availabilityState({ state: "paused" }), "PAUSED");
});

test("paused reads as a pause, never as rejection or ineligibility", () => {
  const r = reading({ state: "PAUSED", evidence: { applies_to: "applicants applying from Bangladesh" } });
  const label = availabilityLabel(r);
  const detail = availabilityDetail(r);
  assert.match(label, /paused/i);
  assert.match(detail, /not a judgement about your qualifications/i);
  assert.doesNotMatch(label, /eligib|reject|not accepted/i);
  // Paused is an amber/near tone, never the red rejection tone.
  assert.match(availabilityTone("PAUSED"), /amber/);
});

test("a scoped pause says the scope rather than generalising it", () => {
  const r = reading({ state: "PAUSED", evidence: { applies_to: "applicants applying from Bangladesh" } });
  assert.equal(isScoped(r), true);
  assert.match(availabilityDetail(r), /Bangladesh/);
});

test("an open route is not presented as an offer", () => {
  const r = reading({ state: "OPEN" });
  const detail = availabilityDetail(r);
  assert.match(detail, /checked separately/i);
  assert.doesNotMatch(detail, /\bguarantee|offer\b/i);
});

test("unknown says precisely which unknown it is", () => {
  assert.match(availabilityDetail(reading({ reason: "PASSAGE_CHANGED" })), /changed since a reviewer/i);
  assert.match(availabilityDetail(reading({ reason: "CAPTURED_NOT_REVIEWED" })), /not yet approved/i);
  assert.match(availabilityDetail(reading({ reason: "SOURCES_DISAGREE" })), /disagree/i);
  assert.match(availabilityDetail(reading({ reason: "NO_AVAILABILITY_EVIDENCE" })), /will not guess/i);
});

test("checked-on prefers the verification date and degrades to the check date", () => {
  assert.equal(
    availabilityCheckedOn(reading({ evidence: { verified_at: "2026-11-01T10:00:00Z" } })),
    "2026-11-01",
  );
  assert.equal(availabilityCheckedOn(reading({ checked_at: "2026-12-05T00:00:00Z" })), "2026-12-05");
  assert.equal(availabilityCheckedOn(null), null);
});
