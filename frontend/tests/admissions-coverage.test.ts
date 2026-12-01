import test from "node:test";
import assert from "node:assert/strict";

import { admissionsCoverage } from "../src/lib/admissions.ts";

const link = (level: string, url = `https://example.edu/${level}`) => ({
  level: level as never,
  label: level,
  url,
  verified_at: "2026-12-01",
});

test("a withheld record shows no levels, even when links were supplied", () => {
  const coverage = admissionsCoverage([link("undergraduate")], { verified: false });
  assert.equal(coverage.state, "unverified");
  assert.deepEqual(coverage.levels, [], "a withheld record must not advertise its levels");
  assert.match(coverage.detail, /not been approved/);
});

test("a verified identity with no admissions page says so instead of guessing", () => {
  const coverage = admissionsCoverage([], { verified: true });
  assert.equal(coverage.state, "none-recorded");
  assert.match(coverage.label, /No verified admissions page/);
});

test("a general page alone is not presented as level-specific coverage", () => {
  const coverage = admissionsCoverage([link("general")], { verified: true });
  assert.equal(coverage.state, "identity-only");
  assert.deepEqual(coverage.levels, ["general"]);
  assert.match(coverage.detail, /not verified separately/);
});

test("verified levels are named in a stable order and doctoral is its own route", () => {
  const coverage = admissionsCoverage(
    [link("doctoral"), link("undergraduate"), link("graduate")],
    { verified: true },
  );
  assert.equal(coverage.state, "verified-levels");
  assert.deepEqual(coverage.levels, ["undergraduate", "graduate", "doctoral"]);
  assert.match(coverage.label, /undergraduate, master's, doctoral \(PhD\)/);
});

test("a link without a url never counts as coverage", () => {
  const coverage = admissionsCoverage(
    [{ level: "undergraduate" as never, label: "x", url: "", verified_at: null }],
    { verified: true },
  );
  assert.equal(coverage.state, "none-recorded");
});
