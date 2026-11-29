/**
 * Server-side data access. Browser code must use relative "/api/..." instead.
 *
 * `BASE` is validated by `../../config/api-base` — a plain CommonJS module shared with
 * `next.config.ts` (which needs the same origin for its `/api/:path*` rewrite). It is not
 * TypeScript because Next `require()`s the compiled config at build time and Node will not
 * resolve an extensionless `.ts` import from it; see that file's header. In a production
 * build a missing or loopback INTERNAL_API_URL therefore throws here, at import time,
 * instead of quietly fetching the build container's own port and publishing empty pages.
 */
import { isServer, resolveApiBase, resolvePublishedOrigin, resolveSiteUrl } from "../../config/api-base";
import { createLimiter, fetchWithRetry } from "../../config/resilience";
import { cache } from "react";

const BASE = resolveApiBase();

/** Canonical public origin (sitemap, robots, Open Graph). Never localhost in production. */
export const SITE_URL = resolveSiteUrl();

/**
 * The origin the site publishes: canonical tags, Open Graph, JSON-LD, robots and the sitemap.
 *
 * `NEXT_SITE_URL` is authoritative in production; the admin-editable `seo.site_url` setting is
 * only a development fallback, so a database row can never point production canonicals at
 * `localhost`. The rule itself lives in `config/api-base.js` (`resolvePublishedOrigin`) so it
 * can be tested without a Next runtime.
 */
export function publishedOrigin(settings: Dict = {}): string {
  return resolvePublishedOrigin(settings);
}

export type Dict = Record<string, any>;

/** Guard so a client component that imports this module fails loudly rather than silently. */
function backendUrl(path: string): string {
  if (!BASE) {
    throw new Error(
      `Cannot request ${path} from the browser: API access is server-side only. ` +
        `Use the relative "/api/v1${path}" path, which Next proxies to the backend.`,
    );
  }
  return `${BASE}/api/v1${path}`;
}

/**
 * A Render web service is stopped after a period of inactivity and takes tens of seconds to
 * accept connections again. A Vercel build that happens to run first would otherwise fail
 * on an error that is purely a cold start - and the fail-loud rule below correctly refuses
 * to treat it as "no data", so the whole deploy would be rejected for the wrong reason.
 *
 * The production build of 2026-11-29 failed for the opposite reason: it was not too impatient
 * but too *concurrent*. `/faculties/{slug}` costs ~37 SQL round trips against a remote pooled
 * database, so one page takes ~8 s warm and up to ~80 s cold; a prerender burst made the
 * gateway answer 502/503 after ~32 s. Twelve concurrent requests reproduced it (three 503s at
 * 32.8 s), while the same request alone returns 200.
 *
 * So the client now bounds what it asks for (`createLimiter`), bounds how long it waits for
 * any one attempt (`timeoutMs`), and waits longer than one gateway drain cycle between
 * attempts, with jitter so parallel render passes do not retry in lockstep. All of that lives
 * in `config/resilience.js` and is tested by `tests/api-resilience.test.ts` with a fake fetch
 * and a fake clock.
 *
 * The per-attempt timeout has a measured floor: `/api/v1/homepage` answers in ~78 s and a cold
 * `/faculties/{slug}` in ~86 s on the free instance, so a 60 s timeout aborts work the platform
 * would have delivered (it failed a build exactly that way). The default is therefore 120 s, and
 * `next.config.ts` raises Next's own per-page prerender budget past it.
 */
function envInt(name: string, fallback: number): number {
  const raw = Number(process.env[name]);
  return Number.isFinite(raw) && raw > 0 ? raw : fallback;
}

function envDelays(name: string, fallback: readonly number[]): number[] {
  const raw = (process.env[name] ?? "").trim();
  if (!raw) return [...fallback];
  const parsed = raw.split(",").map((part) => Number(part.trim())).filter((n) => Number.isFinite(n) && n >= 0);
  return parsed.length ? parsed : [...fallback];
}

/** In-flight cap, shared by every server-side request in this process. */
const limitApiRequest = createLimiter(envInt("API_MAX_CONCURRENCY", 3));
const API_TIMEOUT_MS = envInt("API_FETCH_TIMEOUT_MS", 120_000);
const API_RETRY_DELAYS_MS = envDelays("API_RETRY_DELAYS_MS", [2_000, 8_000]);

async function fetchWithColdStartRetry(
  url: string,
  init: RequestInit,
  label: string,
): Promise<Response> {
  // The limiter wraps the whole attempt sequence, not each attempt: one slow endpoint must not
  // hold several slots while it retries.
  return limitApiRequest(() =>
    fetchWithRetry({
      url,
      init,
      timeoutMs: API_TIMEOUT_MS,
      delaysMs: API_RETRY_DELAYS_MS,
      onRetry: ({ attempt, reason, delayMs }) => {
        // Visible in the Vercel build log, bounded to one line per retry: pressure on the
        // backend must be observable rather than silently absorbed.
        console.warn(
          `[api] ${label} attempt ${attempt + 1} failed (${reason}); retrying in ${delayMs}ms`,
        );
      },
    }),
  );
}

/**
 * One catalogue read, shared by everything that needs it in the same render.
 *
 * A detail page calls the API twice: once in `generateMetadata` and once in the page body. React's
 * per-render `cache()` collapses those into a single read. Measured honestly: during the build,
 * Next's own Data Cache already returned the second call from cache (224 API requests with and
 * without this wrapper), so this does not reduce HTTP load *today* - what it removes is the
 * duplicate JSON parse, and it keeps the two calls one decision if their cache options ever
 * diverge (a different `revalidate` gives a different fetch cache key, which would put the
 * request back on the wire). Outside a render (route handlers, scripts) `cache()` is a
 * pass-through.
 *
 * Returns `{ missing: true }` only for a *clean* JSON 404, so the 404-vs-outage distinction stays
 * with the callers that need it.
 */
const loadApiJson = cache(
  async (path: string, revalidate: number, tagsKey: string): Promise<{ missing: boolean; body?: unknown }> => {
    const tags = tagsKey ? tagsKey.split(",") : undefined;
    const headers: Record<string, string> = { Accept: "application/json" };
    // Server-side only: exempts first-party rendering from the public rate limit. `window`
    // is undefined during SSR/SSG; in the browser this header is never attached.
    if (isServer() && process.env.INTERNAL_API_TOKEN) {
      headers["X-Internal-Token"] = process.env.INTERNAL_API_TOKEN;
    }

    let res: Response;
    try {
      res = await fetchWithColdStartRetry(
        backendUrl(path),
        { next: { revalidate, ...(tags ? { tags } : {}) }, headers },
        path,
      );
    } catch (cause) {
      throw new Error(`Cannot reach the API for ${path}`, { cause });
    }

    if (res.status === 404) {
      // Only a *clean* 404 counts as "does not exist". The FastAPI app answers JSON
      // (`{"detail":"Not Found"}`); a hosting edge in front of a sleeping or suspended
      // instance answers plain text. Treating the second as a missing resource would freeze
      // a permanent not-found page for content that exists, so it is raised instead.
      const type = res.headers.get("content-type") ?? "";
      if (type.includes("application/json")) return { missing: true };
      throw new Error(
        `The API host answered ${res.status} without a JSON body for ${path}. ` +
          `That is an edge/proxy response, not a "not found" from the API itself, so it is ` +
          `treated as an outage rather than as missing content.`,
      );
    }
    if (!res.ok) {
      throw new Error(
        `API returned ${res.status} for ${path}` +
          (res.status === 429 ? " - rate limited; set INTERNAL_API_TOKEN for builds" : ""),
      );
    }
    return { missing: false, body: await res.json() };
  },
);

export async function api<T = Dict>(path: string, revalidate = 60, tags?: string[]): Promise<T> {
  const result = await loadApiJson(path, revalidate, tags?.join(",") ?? "");
  if (result.missing) throw new Error(`API ${path} -> 404`);
  return result.body as T;
}

/**
 * Fetch a resource, returning null ONLY when the API says it genuinely does not exist.
 *
 * The distinction matters more than it looks. Callers turn `null` into notFound(), and at
 * build time that answer is frozen into a static page. So if a transport error or a 429
 * were allowed to look like a 404, a throttled build would publish a permanent "not found"
 * page for a university that exists - which is exactly what happened once. Anything that is
 * not a clean 404 therefore throws, so the build fails loudly instead of lying quietly.
 */
export async function apiOrNull<T = Dict>(path: string, revalidate = 60, tags?: string[]): Promise<T | null> {
  const result = await loadApiJson(path, revalidate, tags?.join(",") ?? "");
  return result.missing ? null : (result.body as T);
}

/**
 * The public /settings endpoint groups fields (whatsapp.*, facebook.*, social.*, marketing.*,
 * seo.*, rotation.*). Components read a flat shape, so normalise once here — grouped keys are
 * kept too, so either access style works.
 */
function flattenSettings(raw: Dict): Dict {
  const s = raw ?? {};
  const wa = s.whatsapp ?? {};
  const fb = s.facebook ?? {};
  const so = s.social ?? {};
  const mk = s.marketing ?? {};
  const seo = s.seo ?? {};
  const rot = s.rotation ?? {};

  /** Treat obvious placeholders (G-XXXXXXXXXX, 000000000000000, AW-XXXXXXXXX) as "not configured". */
  const real = (v?: string | null) => {
    if (!v) return undefined;
    const t = String(v).trim();
    if (!t || /X{4,}/i.test(t) || /^0+$/.test(t.replace(/\D/g, "")) === true) return undefined;
    return t;
  };

  return {
    ...s,
    // The raw settings are spread above, which carries the database's own `seo` object into every
    // serialised page payload. Normalise its copy of the origin too, so a stale
    // `seo.site_url = http://localhost:3000` cannot be echoed into production HTML - or round-trip
    // back into the database through the admin form.
    seo: { ...seo, site_url: publishedOrigin({ site_url: seo.site_url }) },
    whatsapp_enabled: wa.enabled ?? true,
    whatsapp_number: wa.number ?? null,
    whatsapp_default_message: wa.default_message ?? "",

    facebook_page_url: fb.page_url ?? null,
    facebook_page_id: fb.page_id ?? null,
    facebook_page_plugin_enabled: fb.page_plugin_enabled ?? false,
    messenger_url: fb.messenger_url ?? null,
    messenger_enabled: fb.messenger_enabled ?? false,

    instagram_url: so.instagram ?? null,
    linkedin_url: so.linkedin ?? null,
    youtube_url: so.youtube ?? null,
    tiktok_url: so.tiktok ?? null,
    x_url: so.x ?? null,

    ga4_measurement_id: real(mk.ga4_measurement_id),
    gtm_container_id: real(mk.gtm_container_id),
    google_ads_conversion_id: real(mk.google_ads_conversion_id),
    google_ads_conversion_label: real(mk.google_ads_conversion_label),
    meta_pixel_id: real(mk.meta_pixel_id),
    tiktok_pixel_id: real(mk.tiktok_pixel_id),
    analytics_consent_required: mk.consent_required ?? true,

    google_site_verification: real(seo.google_site_verification),
    meta_domain_verification: real(seo.meta_domain_verification),
    bing_verification: real(seo.bing_verification),
    default_seo_title: seo.default_title ?? s.brand_name,
    default_seo_description: seo.default_description ?? s.tagline,
    default_og_image: seo.default_og_image ?? null,
    // Normalised here so EVERY consumer (JSON-LD on the homepage, events, blog, admin) gets the
    // same authoritative origin, instead of each page trusting an admin-editable database value.
    site_url: publishedOrigin({ site_url: seo.site_url }),
    organization_type: seo.organization_type ?? "EducationalOrganization",
    founding_year: seo.founding_year ?? null,

    hero_rotation_seconds: rot.hero_seconds ?? 30,
    hero_rotation_enabled: rot.hero_enabled ?? true,
    hero_time_scheduling_enabled: rot.time_scheduling ?? false,
    story_rotation_seconds: rot.story_seconds ?? 12,
  };
}

/**
 * The tag every page that prints a contact detail or a brand value carries.
 *
 * `/admin/settings` saves call `POST /api/revalidate` with this tag, which marks the cached
 * fetch - and every page rendered from it - stale immediately. Without it an administrator's
 * change waited for the 300-second ISR window (or, on a fully static page, for a redeploy).
 */
export const SITE_SETTINGS_TAG = "site-settings";

export async function getSettings(): Promise<Dict> {
  return flattenSettings((await apiOrNull<Dict>("/settings", 300, [SITE_SETTINGS_TAG])) ?? {});
}

/**
 * Controlled vocabularies (degree levels, confidence/eligibility states, pipeline stages).
 * These are defined once in the backend's app/models/base.py and served read-only, so the
 * UI never re-declares a list the engines also use. Cached for an hour: they change only
 * with a deploy, unlike /settings which an admin edits live.
 */
export async function getVocabularies(): Promise<Dict> {
  return (await apiOrNull<Dict>("/vocabularies", 3600)) ?? {};
}

/** Pull one vocabulary as {value,label}[], tolerating an unreachable API. */
export async function getOptions(name: string): Promise<Array<{ value: string; label: string }>> {
  const all = await getVocabularies();
  return (all[name] as Array<{ value: string; label: string }>) ?? [];
}

export function qs(params: Dict): string {
  const sp = new URLSearchParams();
  Object.entries(params).forEach(([k, v]) => {
    if (v === undefined || v === null || v === "" || v === "all") return;
    if (Array.isArray(v)) v.forEach((x) => sp.append(k, String(x)));
    else sp.append(k, String(v));
  });
  const s = sp.toString();
  return s ? `?${s}` : "";
}
