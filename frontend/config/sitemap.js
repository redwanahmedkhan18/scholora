/**
 * The sitemap's URL list, built as a pure function.
 *
 * WHY THIS LIVES HERE AND NOT INSIDE `src/app/sitemap.ts`
 * ------------------------------------------------------
 * A Next route's default export can only be exercised by running Next, so the rules below
 * - canonical origin, no duplicates, no unroutable URLs - used to be untestable and were
 * therefore never tested. The live sitemap is the one surface where a mistake is silent: a
 * crawler simply indexes less of the site, or indexes `/universities/undefined`, and nobody
 * sees an error. Keeping the list-building pure means the rules are pinned by
 * `tests/sitemap.test.ts` with no Next runtime involved.
 *
 * THE RULES
 * ---------
 *   1. Every URL is absolute and belongs to the deployment's canonical origin. A relative
 *      base is a bug, not a guess: publishing `http://localhost:3000` in a production
 *      sitemap is exactly the failure this project already had once.
 *   2. Every static page is listed once.
 *   3. A dynamic entry needs a usable slug. A blank, missing or non-string slug is dropped
 *      rather than turned into `/programs/undefined`; a university also needs its country
 *      segment, because `/universities/{country}/{slug}` cannot be built without it.
 *   4. The same URL is never listed twice - a page reachable from two feeds is still one
 *      page, and duplicate `<url>` entries are a sitemap validation warning.
 *   5. `lastmod` is the row's own timestamp when it has one, otherwise the render time.
 *      It is never invented per row: a wrong `lastmod` teaches crawlers to ignore it.
 *
 * Plain CommonJS with JSDoc types, like `config/api-base.js`: `src/app/sitemap.ts` is
 * TypeScript and gets checked against these types, while `tests/sitemap.test.ts` can
 * `require()` the same file directly.
 */

/** The cache tag both the sitemap route and the on-demand revalidation route use. */
const SITEMAP_CACHE_TAG = "sitemap-data";

/** Static public pages: path, priority, change frequency. */
const STATIC_PAGES = Object.freeze([
  Object.freeze({ path: "", priority: 1.0, changeFrequency: "daily" }),
  Object.freeze({ path: "/study-destinations", priority: 0.9, changeFrequency: "weekly" }),
  Object.freeze({ path: "/universities", priority: 0.9, changeFrequency: "daily" }),
  Object.freeze({ path: "/programs", priority: 0.9, changeFrequency: "daily" }),
  Object.freeze({ path: "/scholarships", priority: 0.85, changeFrequency: "weekly" }),
  Object.freeze({ path: "/phd", priority: 0.8, changeFrequency: "weekly" }),
  Object.freeze({ path: "/services", priority: 0.8, changeFrequency: "monthly" }),
  Object.freeze({ path: "/success-stories", priority: 0.7, changeFrequency: "weekly" }),
  Object.freeze({ path: "/events", priority: 0.7, changeFrequency: "daily" }),
  Object.freeze({ path: "/blog", priority: 0.7, changeFrequency: "weekly" }),
  Object.freeze({ path: "/faqs", priority: 0.6, changeFrequency: "monthly" }),
  Object.freeze({ path: "/contact", priority: 0.7, changeFrequency: "monthly" }),
  Object.freeze({ path: "/appointments", priority: 0.7, changeFrequency: "monthly" }),
  Object.freeze({ path: "/profile-assessment", priority: 0.9, changeFrequency: "monthly" }),
]);

/**
 * The dynamic feeds, in the order they are appended.
 *
 * `path` returns `null` when the row cannot produce a routable URL, which is how a
 * university without a country is skipped rather than published as `/universities//slug`.
 *
 * @type {ReadonlyArray<{key: string, priority: number, changeFrequency: string,
 *   path: (row: Record<string, unknown>) => string | null}>}
 */
const DYNAMIC_FEEDS = Object.freeze([
  Object.freeze({
    key: "countries", priority: 0.85, changeFrequency: "weekly",
    path: (row) => joinSegments("/study-destinations", row.slug),
  }),
  Object.freeze({
    key: "universities", priority: 0.8, changeFrequency: "weekly",
    path: (row) => joinSegments("/universities", row.country, row.slug),
  }),
  Object.freeze({
    key: "programs", priority: 0.75, changeFrequency: "weekly",
    path: (row) => joinSegments("/programs", row.slug),
  }),
  Object.freeze({
    key: "scholarships", priority: 0.7, changeFrequency: "weekly",
    path: (row) => joinSegments("/scholarships", row.slug),
  }),
  // "faculty" = professors (/faculty/{slug}); "faculties" = academic divisions. The
  // specification overloads the word; the routes do not.
  Object.freeze({
    key: "faculty", priority: 0.6, changeFrequency: "weekly",
    path: (row) => joinSegments("/faculty", row.slug),
  }),
  Object.freeze({
    key: "faculties", priority: 0.65, changeFrequency: "weekly",
    path: (row) => joinSegments("/faculties", row.slug),
  }),
  Object.freeze({
    key: "services", priority: 0.65, changeFrequency: "weekly",
    path: (row) => joinSegments("/services", row.slug),
  }),
  Object.freeze({
    key: "success_stories", priority: 0.55, changeFrequency: "weekly",
    path: (row) => joinSegments("/success-stories", row.slug),
  }),
  Object.freeze({
    key: "events", priority: 0.6, changeFrequency: "weekly",
    path: (row) => joinSegments("/events", row.slug),
  }),
  Object.freeze({
    key: "posts", priority: 0.6, changeFrequency: "weekly",
    path: (row) => joinSegments("/blog", row.slug),
  }),
]);

/**
 * Join a section prefix with path segments, or `null` if any segment is unusable.
 *
 * Interpolating a rejected segment would publish `/programs/null` - a URL that looks like
 * content and is a 404 - so a rejected segment rejects the whole entry.
 * @param {string} prefix
 * @param {...unknown} values
 * @returns {string | null}
 */
function joinSegments(prefix, ...values) {
  const segments = values.map(urlSegment);
  if (segments.some((segment) => segment === null)) return null;
  return `${prefix}/${segments.join("/")}`;
}

/**
 * A slug as a URL path segment, or `null` when it cannot be one.
 * @param {unknown} value
 * @returns {string | null}
 */
function urlSegment(value) {
  if (typeof value !== "string") return null;
  const trimmed = value.trim().replace(/^\/+|\/+$/g, "");
  // Slugs are single path segments: a value carrying a slash, whitespace or a scheme would
  // either escape the section or produce a URL that routes nowhere.
  if (!trimmed || /[\s/\\?#]/.test(trimmed)) return null;
  return encodeURIComponent(trimmed);
}

/**
 * The canonical origin, without a trailing slash, or a thrown error.
 * @param {unknown} value
 * @returns {string}
 */
function canonicalBase(value) {
  const base = typeof value === "string" ? value.trim().replace(/\/+$/, "") : "";
  if (!/^https?:\/\/[^/\s]+/i.test(base)) {
    throw new Error(
      `The sitemap needs an absolute canonical origin; received ${JSON.stringify(value)}. ` +
        `Set NEXT_SITE_URL (see config/api-base.js) - a relative or empty base would publish ` +
        `unreachable URLs.`,
    );
  }
  return base;
}

/**
 * @param {unknown} value
 * @param {Date} fallback
 * @returns {Date}
 */
function lastModified(value, fallback) {
  if (typeof value === "string" && value.trim()) {
    const raw = value.trim();
    // The API serialises naive UTC timestamps (no `Z`, no offset). `new Date("...")` would
    // read those as local time, shifting every `lastmod` by the machine's offset, so a bare
    // timestamp is stated as UTC here.
    const hasZone = /(?:Z|[+-]\d{2}:?\d{2})$/i.test(raw);
    const parsed = new Date(hasZone ? raw : `${raw}Z`);
    if (!Number.isNaN(parsed.getTime())) return parsed;
  }
  return fallback;
}

/**
 * Build the sitemap URL list.
 *
 * @param {object} input
 * @param {unknown} input.base Canonical public origin (`publishedOrigin(settings)`).
 * @param {Record<string, unknown[]> | null} [input.data] `/api/v1/sitemap-data` payload.
 * @param {Date} [input.now] Render time, used as `lastmod` for rows without a timestamp.
 * @returns {{url: string, lastModified: Date, changeFrequency: string, priority: number}[]}
 */
function buildSitemapEntries({ base, data, now }) {
  const origin = canonicalBase(base);
  const stamp = now instanceof Date ? now : new Date();
  /** @type {Map<string, {url: string, lastModified: Date, changeFrequency: string, priority: number}>} */
  const byUrl = new Map();

  const add = (path, updated, priority, changeFrequency) => {
    const url = `${origin}${path === "" ? "/" : path}`;
    if (byUrl.has(url)) return; // one page, one entry
    byUrl.set(url, {
      url,
      lastModified: lastModified(updated, stamp),
      changeFrequency,
      priority,
    });
  };

  for (const page of STATIC_PAGES) {
    add(page.path, undefined, page.priority, page.changeFrequency);
  }

  if (!data || typeof data !== "object") return [...byUrl.values()];

  for (const feed of DYNAMIC_FEEDS) {
    const rows = /** @type {unknown} */ (/** @type {Record<string, unknown>} */ (data)[feed.key]);
    if (!Array.isArray(rows)) continue;
    for (const row of rows) {
      if (!row || typeof row !== "object") continue;
      const path = feed.path(/** @type {Record<string, unknown>} */ (row));
      if (!path) continue;
      add(path, /** @type {Record<string, unknown>} */ (row).updated,
        feed.priority, feed.changeFrequency);
    }
  }

  return [...byUrl.values()];
}

module.exports = { SITEMAP_CACHE_TAG, STATIC_PAGES, DYNAMIC_FEEDS, buildSitemapEntries, urlSegment };
