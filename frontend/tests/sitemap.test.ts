/**
 * The sitemap's URL list: canonical origin, deduplication, and unroutable rows.
 *
 * The failure these tests pin is the 2026-11-29 production incident. The backend's
 * `/api/v1/sitemap-data` had been failing with PostgreSQL 42703 for hours while Vercel kept
 * answering `200` from its ISR cache, so the only visible symptom was a *stale* sitemap. The
 * sitemap is the one surface where every mistake is silent - a crawler just indexes less -
 * so the rules that decide what goes in it are tested here rather than trusted.
 */
import test from "node:test";
import assert from "node:assert/strict";
import { createRequire } from "node:module";
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { dirname, join } from "node:path";

const here = dirname(fileURLToPath(import.meta.url));
const frontend = join(here, "..");
const require = createRequire(import.meta.url);
type Entry = { url: string; lastModified: Date; changeFrequency: string; priority: number };

type SitemapModule = {
  buildSitemapEntries: (input: {
    base: unknown;
    data?: Record<string, unknown[]> | null;
    now?: Date;
  }) => Entry[];
  urlSegment: (value: unknown) => string | null;
  STATIC_PAGES: ReadonlyArray<{ path: string }>;
};

const { buildSitemapEntries, urlSegment, STATIC_PAGES } = require(
  join(frontend, "config", "sitemap.js"),
) as SitemapModule;

const BASE = "https://scholara.com.bd";
const NOW = new Date("2026-11-29T12:00:00Z");

const data = {
  countries: [{ slug: "united-kingdom", updated: "2026-11-24T17:45:16.878397" }],
  universities: [{ slug: "university-of-glasgow", country: "united-kingdom", updated: null }],
  programs: [{ slug: "msc-data-science", updated: "2026-11-25T10:00:00" }],
  scholarships: [{ slug: "chevening", updated: null }],
  faculty: [{ slug: "dr-a", updated: null }],
  faculties: [{ slug: "business-school", updated: null }],
  services: [{ slug: "accommodation-support", updated: null }],
  success_stories: [{ slug: "ayesha-2025", updated: null }],
  events: [{ slug: "usa-spot-assessment", updated: null }],
  posts: [{ slug: "application-timeline", updated: null }],
};

test("every static page is listed exactly once, on the canonical origin", () => {
  const entries = buildSitemapEntries({ base: BASE, data: null, now: NOW });
  assert.equal(entries.length, STATIC_PAGES.length);
  assert.ok(entries.some((e) => e.url === `${BASE}/`), "the homepage must be present");
  for (const entry of entries) {
    assert.match(entry.url, /^https:\/\/scholara\.com\.bd(\/|$)/, `not canonical: ${entry.url}`);
  }
  assert.equal(new Set(entries.map((e) => e.url)).size, entries.length);
});

test("a trailing slash on the origin does not produce a double slash", () => {
  const entries = buildSitemapEntries({ base: `${BASE}/`, data, now: NOW });
  for (const entry of entries) {
    assert.doesNotMatch(entry.url, /[^:]\/\//, `double slash in ${entry.url}`);
  }
  assert.ok(entries.some((e) => e.url === `${BASE}/universities`));
});

test("dynamic rows become their real public routes", () => {
  const urls = buildSitemapEntries({ base: BASE, data, now: NOW }).map((e) => e.url);
  for (const expected of [
    `${BASE}/study-destinations/united-kingdom`,
    `${BASE}/universities/united-kingdom/university-of-glasgow`,
    `${BASE}/programs/msc-data-science`,
    `${BASE}/scholarships/chevening`,
    `${BASE}/faculty/dr-a`,
    `${BASE}/faculties/business-school`,
    `${BASE}/services/accommodation-support`,
    `${BASE}/success-stories/ayesha-2025`,
    `${BASE}/events/usa-spot-assessment`,
    `${BASE}/blog/application-timeline`,
  ]) {
    assert.ok(urls.includes(expected), `missing ${expected}`);
  }
});

test("a relative or empty origin is refused, never published", () => {
  for (const base of ["", "/", "localhost:3000", "scholara.com.bd", null, undefined]) {
    assert.throws(() => buildSitemapEntries({ base, data, now: NOW }),
      /absolute canonical origin/, `base ${JSON.stringify(base)} was accepted`);
  }
});

test("rows that cannot route are dropped instead of published as undefined", () => {
  const urls = buildSitemapEntries({
    base: BASE,
    now: NOW,
    data: {
      countries: [{ slug: "" }, { slug: "   " }, {}, { slug: null }, { slug: 42 }],
      // A university URL needs both segments; a missing country would produce
      // /universities//university-of-glasgow.
      universities: [{ slug: "ok-university", country: "united-kingdom" },
        { slug: "orphan", country: null }, { country: "united-kingdom" }],
      programs: [{ slug: "../../etc/passwd" }, { slug: "fine-program" }],
    },
  }).map((e) => e.url);

  assert.ok(urls.includes(`${BASE}/universities/united-kingdom/ok-university`));
  assert.ok(urls.includes(`${BASE}/programs/fine-program`));
  for (const bad of ["undefined", "null", "42", "orphan", "passwd"]) {
    assert.ok(!urls.some((u) => u.includes(bad)), `${bad} leaked into the sitemap`);
  }
  assert.equal(urls.filter((u) => u.startsWith(`${BASE}/study-destinations/`)).length, 0);
});

test("a duplicate slug across feeds is published once", () => {
  const entries = buildSitemapEntries({
    base: BASE,
    now: NOW,
    data: { services: [{ slug: "contact" }, { slug: "contact" }] },
  });
  const urls = entries.map((e) => e.url);
  assert.equal(new Set(urls).size, urls.length, "duplicate <url> entries would be published");
});

test("lastmod is the row's own timestamp, or the render time when it has none", () => {
  const byUrl = new Map(
    buildSitemapEntries({ base: BASE, data, now: NOW }).map((e) => [e.url, e]),
  );
  assert.equal(
    byUrl.get(`${BASE}/study-destinations/united-kingdom`)!.lastModified.toISOString(),
    "2026-11-24T17:45:16.878Z",
  );
  assert.equal(byUrl.get(`${BASE}/scholarships/chevening`)!.lastModified.toISOString(),
    NOW.toISOString());
  // An unparseable timestamp falls back rather than emitting an invalid date.
  const fallback = new Map(buildSitemapEntries({
    base: BASE, now: NOW, data: { programs: [{ slug: "p", updated: "not-a-date" }] },
  }).map((e) => [e.url, e]));
  assert.equal(fallback.get(`${BASE}/programs/p`)!.lastModified.toISOString(),
    NOW.toISOString());
});

test("slugs are single path segments", () => {
  assert.equal(urlSegment("united-kingdom"), "united-kingdom");
  assert.equal(urlSegment("  padded  "), "padded");
  assert.equal(urlSegment("/leading-slash"), "leading-slash");
  assert.equal(urlSegment("a/b"), null);
  assert.equal(urlSegment("has space"), null);
  assert.equal(urlSegment(""), null);
  assert.equal(urlSegment(undefined), null);
});

// ---------------------------------------------------------- the route, not just the builder
const sitemapSource = readFileSync(join(frontend, "src", "app", "sitemap.ts"), "utf8");

test("a failed backend request is never turned into a success", () => {
  // apiOrNull() returns null only for a clean JSON 404 and throws otherwise; the route must
  // treat null as a release mismatch rather than as "the site has no content".
  assert.match(sitemapSource, /if \(!data\) \{\s*throw new Error\(/);
  assert.doesNotMatch(sitemapSource, /if \(!data\) return statics/);
  assert.doesNotMatch(sitemapSource, /\?\?\s*\{\s*\}/, "an empty payload is not a fallback");
});

test("revalidation is bounded and the sitemap can be invalidated on demand", () => {
  const revalidate = /export const revalidate = (\d+)/.exec(sitemapSource);
  assert.ok(revalidate, "the route must declare an explicit revalidate window");
  const seconds = Number(revalidate[1]);
  assert.ok(seconds > 0 && seconds <= 3600, `revalidate ${seconds}s is not a bounded window`);
  assert.match(sitemapSource, /\[SITEMAP_CACHE_TAG\]/, "the fetch must be tagged");

  const route = readFileSync(join(frontend, "src", "app", "api", "revalidate", "route.ts"), "utf8");
  assert.match(route, /revalidateTag\(SITEMAP_CACHE_TAG/, "a staff save must flush the sitemap");
  assert.match(route, /"\/sitemap\.xml"/, "the sitemap path must be revalidated");
});

test("robots.txt points at the canonical sitemap and keeps private areas out", () => {
  const robots = readFileSync(join(frontend, "src", "app", "robots.ts"), "utf8");
  assert.match(robots, /sitemap: `\$\{base\}\/sitemap\.xml`/);
  for (const privatePath of ["/admin", "/api/", "/shortlist", "/compare", "/brochure/"]) {
    assert.ok(robots.includes(`"${privatePath}"`), `robots.txt does not exclude ${privatePath}`);
  }
});
