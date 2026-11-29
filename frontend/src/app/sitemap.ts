import type { MetadataRoute } from "next";
import { apiOrNull, getSettings, publishedOrigin } from "@/lib/api";
// The list-building rules are a pure module so they can be tested without a Next runtime;
// see config/sitemap.js for why every static page, slug and duplicate is handled there.
import { buildSitemapEntries, SITEMAP_CACHE_TAG } from "../../config/sitemap";

type Dict = Record<string, any>;

/**
 * Hourly revalidation, and a cache tag so an administrative change can flush the sitemap on
 * demand (see app/api/revalidate/route.ts).
 *
 * Caching is deliberate and bounded rather than disabled: this route is hit by crawlers, and
 * rendering it from the database on every request would put the catalogue behind a crawler's
 * request rate. A transient backend outage during revalidation makes the render fail, and a
 * failed render does NOT replace the last good copy - Next keeps serving the previous sitemap
 * until the next successful render, so an outage cannot poison the cache with an empty
 * sitemap. The next success within the hour replaces it.
 */
export const revalidate = 3600;

export default async function sitemap(): Promise<MetadataRoute.Sitemap> {
  const [settings, data] = await Promise.all([
    getSettings(),
    apiOrNull<Dict>("/sitemap-data", 600, [SITEMAP_CACHE_TAG]),
  ]);

  // `null` here means the API answered a clean JSON 404 for a documented endpoint, i.e. the
  // deployment in front of us does not ship the feed this sitemap is built from. Publishing
  // only the static pages in that case would advertise a catalogue-free site, so it fails
  // loudly instead: a build or a render that cannot see the data must not look like a small
  // site. Any other failure (outage, 5xx, non-JSON edge response) already throws inside
  // apiOrNull, so it reaches the same place.
  if (!data) {
    throw new Error(
      "The API does not serve /api/v1/sitemap-data. Refusing to publish a sitemap that " +
        "describes no catalogue; the frontend and backend releases do not match.",
    );
  }

  const base = publishedOrigin(settings);
  return buildSitemapEntries({ base, data }) as MetadataRoute.Sitemap;
}
