import test from "node:test";
import assert from "node:assert/strict";

import {
  availableActions,
  consequenceText,
  planDecision,
} from "../src/lib/review-actions.ts";

test("an approval needs no note and posts the status", () => {
  const plan = planDecision(90, "VERIFIED", "");
  assert.equal(plan.ok, true);
  if (!plan.ok) return;
  assert.equal(plan.request.path, "/verification/90/resolve");
  assert.deepEqual(plan.request.body, { status: "VERIFIED" });
});

test("a non-verified decision without a note is refused before the request is sent", () => {
  for (const action of ["NEEDS_REVIEW", "OUTDATED", "CONFLICTING"] as const) {
    const plan = planDecision(3, action, "   ");
    assert.equal(plan.ok, false, action);
    if (plan.ok) continue;
    assert.match(plan.reason, /note/);
  }
});

test("the note travels with a non-verified decision", () => {
  const plan = planDecision(3, "OUTDATED", " the recorded 28000 is not on the page ");
  assert.equal(plan.ok, true);
  if (!plan.ok) return;
  assert.deepEqual(plan.request.body, { status: "OUTDATED", note: "the recorded 28000 is not on the page" });
});

test("withdrawal and retirement require a reason and use their own endpoints", () => {
  assert.equal(planDecision(126, "WITHDRAW", "").ok, false);
  const withdraw = planDecision(126, "WITHDRAW", "a page for recruitment agents");
  assert.equal(withdraw.ok, true);
  if (withdraw.ok) {
    assert.equal(withdraw.request.path, "/verification/126/withdraw");
    assert.deepEqual(withdraw.request.body, { reason: "a page for recruitment agents" });
  }
  const retire = planDecision(8, "RETIRE", "records an absence, not a claim");
  assert.equal(retire.ok, true);
  if (retire.ok) assert.equal(retire.request.path, "/verification/8/retire");
});

test("an approved field can be withdrawn but never retired", () => {
  const retire = planDecision(90, "RETIRE", "housekeeping", "VERIFIED");
  assert.equal(retire.ok, false);
  if (!retire.ok) assert.match(retire.reason, /withdrawn/);
  const withdraw = planDecision(90, "WITHDRAW", "the source moved", "VERIFIED");
  assert.equal(withdraw.ok, true);
});

test("a claim that is not a positive integer is refused", () => {
  assert.equal(planDecision(0, "VERIFIED", "").ok, false);
  assert.equal(planDecision(Number.NaN, "VERIFIED", "").ok, false);
});

test("the offered actions match the row's state", () => {
  assert.deepEqual(availableActions("NEEDS_REVIEW"), [
    "VERIFIED", "NEEDS_REVIEW", "OUTDATED", "CONFLICTING", "WITHDRAW", "RETIRE",
  ]);
  assert.deepEqual(availableActions("VERIFIED"), ["WITHDRAW"]);
  assert.deepEqual(availableActions("WITHDRAWN"), []);
  assert.deepEqual(availableActions("RETIRED"), []);
});

test("every consequence is explained in one sentence a reviewer can act on", () => {
  for (const action of ["VERIFIED", "NEEDS_REVIEW", "OUTDATED", "CONFLICTING", "WITHDRAW", "RETIRE"] as const) {
    const text = consequenceText(action, "NEEDS_REVIEW");
    assert.ok(text.length > 30, action);
  }
  assert.match(consequenceText("RETIRE", "VERIFIED"), /Not available/);
});
