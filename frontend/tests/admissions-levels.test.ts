/**
 * Verified admissions links by degree level (Campaign 20).
 *
 * The dangerous failure here is substitution: a student asking for the undergraduate admissions page
 * being quietly handed the general one. These tests pin the shape the server sends and the two
 * helpers the page renders with, using the same runner as the rest of the suite.
 */
import test from "node:test";
import assert from "node:assert/strict";

import {
  ADMISSIONS_LEVELS,
  CYCLE_UNCONFIRMED,
  admissionsByLevel,
  admissionsHost,
  currentCycle,
  cycleHeading,
  cyclePhase,
  previousCycles,
  type AdmissionsCycle,
  type AdmissionsLink,
  type AdmissionsLinkWithCycle,
} from "../src/lib/admissions.ts";

const nagoya: AdmissionsLink[] = [
  { level: "general", label: "General", url: "https://en.nagoya-u.ac.jp/admissions/", verified_at: null },
  { level: "undergraduate", label: "Undergraduate", url: "https://en.nagoya-u.ac.jp/admissions/undergraduate/", verified_at: null },
  { level: "graduate", label: "Graduate", url: "https://en.nagoya-u.ac.jp/admissions/graduate/", verified_at: null },
];

test("keeps one link per level", () => {
  const byLevel = admissionsByLevel(nagoya);
  assert.equal(byLevel.general?.url, "https://en.nagoya-u.ac.jp/admissions/");
  assert.ok(byLevel.undergraduate?.url.includes("/undergraduate/"));
  assert.ok(byLevel.graduate?.url.includes("/graduate/"));
});

test("does not substitute the general page for a missing level", () => {
  const byLevel = admissionsByLevel([nagoya[0]]);
  assert.notEqual(byLevel.general, null);
  assert.equal(byLevel.undergraduate, null);
  assert.equal(byLevel.graduate, null);
});

test("treats absent or empty payloads as no links at all", () => {
  for (const value of [undefined, null, [] as AdmissionsLink[]]) {
    const byLevel = admissionsByLevel(value);
    assert.equal(byLevel.general, null);
    assert.equal(byLevel.undergraduate, null);
    assert.equal(byLevel.graduate, null);
  }
});

test("ignores entries with no url or an unknown level", () => {
  const byLevel = admissionsByLevel([
    { level: "general", label: "x", url: "", verified_at: null },
    { level: "doctoral" as never, label: "y", url: "https://example.ac.jp/", verified_at: null },
  ]);
  assert.equal(byLevel.general, null);
});

test("labels every level it renders", () => {
  assert.deepEqual(
    // Campaign 27 added a doctoral route: a PhD question has its own page, not the master's one.
    ADMISSIONS_LEVELS.map((l) => l.level),
    ["general", "undergraduate", "graduate", "doctoral"],
  );
  for (const entry of ADMISSIONS_LEVELS) assert.ok(entry.label.length > 5);
});

test("shows the host so a student can see where the link goes", () => {
  assert.equal(admissionsHost("https://www.global.hokudai.ac.jp/admissions/"), "global.hokudai.ac.jp");
  assert.equal(admissionsHost("not a url"), "not a url");
});

// ---------------------------------------------------------------- cycles (Campaign 23)
const cycle = (over: Partial<AdmissionsCycle> = {}): AdmissionsCycle => ({
  label: "2026-2027",
  normalized: "2026-2027",
  lifecycle: "UNDETERMINED",
  application_opens: null,
  application_closes: null,
  ...over,
});

test("a page with no approved cycle says so instead of guessing a year", () => {
  const link: AdmissionsLinkWithCycle = {
    level: "general",
    label: "General",
    url: "https://example.ac.jp/",
    verified_at: null,
  };
  assert.equal(currentCycle(link), null);
  assert.equal(cycleHeading(null), CYCLE_UNCONFIRMED);
  assert.equal(cyclePhase(null), "");
});

test("the cycle shown is the one the server approved, in the institution's own wording", () => {
  const link: AdmissionsLinkWithCycle = {
    level: "graduate",
    label: "Graduate",
    url: "https://example.ac.jp/g",
    verified_at: null,
    cycle: cycle({ label: "2027", normalized: "2027" }),
  };
  assert.equal(currentCycle(link)?.label, "2027");
  assert.equal(cycleHeading(currentCycle(link)), "2027 admissions cycle");
});

test("a historical guide is labelled historical, not current", () => {
  assert.equal(cyclePhase(cycle({ label: "2025-2026", lifecycle: "HISTORICAL" })), "Historical guide");
});

test("an application window is only ever derived from stated dates", () => {
  assert.equal(cyclePhase(cycle()), "No application dates published");
  const open = cycle({ application_opens: "2026-11-01", application_closes: "2027-01-15" });
  assert.equal(cyclePhase(open, new Date("2026-12-01")), "Application window open until 2027-01-15");
  assert.equal(cyclePhase(open, new Date("2027-02-01")), "Application window closed 2027-01-15");
  assert.equal(cyclePhase(open, new Date("2026-01-01")), "Application window opens 2026-11-01");
});

test("an academic-year label never opens a window", () => {
  assert.equal(
    cyclePhase(cycle({ label: "2027-2028", lifecycle: "OPEN" })),
    "No application dates published",
  );
});

test("earlier cycles stay available without displacing the current one", () => {
  const link: AdmissionsLinkWithCycle = {
    level: "general",
    label: "General",
    url: "https://example.ac.jp/",
    verified_at: null,
    cycle: cycle({ label: "2027-2028", normalized: "2027-2028" }),
    cycles: [cycle({ label: "2027-2028", normalized: "2027-2028" }), cycle({ label: "2026-2027" })],
  };
  assert.equal(currentCycle(link)?.label, "2027-2028");
  assert.deepEqual(
    previousCycles(link).map((c) => c.label),
    ["2026-2027"],
  );
});

test("a superseded guide says what replaced it instead of looking current", () => {
  const superseded = cycle({
    label: "2026-2027",
    lifecycle: "HISTORICAL",
    superseded_by: "2027-2028",
  });
  assert.equal(cyclePhase(superseded), "Superseded by the 2027-2028 guide");
});
