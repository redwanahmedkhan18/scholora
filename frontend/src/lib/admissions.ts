/**
 * Verified admissions links by degree level (Campaign 20), plus their admissions cycles
 * (Campaign 23).
 *
 * The API returns only pages whose provenance row is VERIFIED, one entry per level. A level that
 * was never verified is simply absent, and this module deliberately does **not** fall back to the
 * general page: telling a student "this is the undergraduate admissions page" when the university
 * never published one is the specific failure this campaign exists to prevent.
 *
 * The same rule applies to a cycle. The server sends a cycle only when a reviewer approved it, so
 * these helpers never infer one: a missing cycle is labelled "Cycle not confirmed", and a year is
 * shown exactly as the institution published it. An application window appears only when the
 * official source states dates, and its phase is derived from those dates here rather than trusted
 * from a stored flag that could have gone stale.
 */
export type AdmissionsLevel = "general" | "undergraduate" | "graduate" | "doctoral";

export type AdmissionsLink = {
  level: AdmissionsLevel;
  label: string;
  url: string;
  verified_at: string | null;
};

export const ADMISSIONS_LEVELS: { level: AdmissionsLevel; label: string }[] = [
  { level: "general", label: "General international admissions" },
  { level: "undergraduate", label: "Undergraduate admissions" },
  { level: "graduate", label: "Graduate admissions (master's)" },
  { level: "doctoral", label: "Doctoral admissions (PhD)" },
];

/**
 * Level to verified link, or null. Never substitutes one level for another.
 *
 * Takes the cycle-bearing shape too, so a level's own approved cycles travel with the link it
 * belongs to rather than being looked up by position somewhere else.
 */
export function admissionsByLevel(
  links: AdmissionsLinkWithCycle[] | undefined | null,
): Record<AdmissionsLevel, AdmissionsLinkWithCycle | null> {
  const out: Record<AdmissionsLevel, AdmissionsLinkWithCycle | null> = {
    general: null,
    undergraduate: null,
    graduate: null,
    doctoral: null,
  };
  for (const link of links ?? []) {
    if (link && link.level in out && link.url) out[link.level] = link;
  }
  return out;
}

/** Hostname for a link label, so the student can see where they are being sent. */
export function admissionsHost(url: string): string {
  try {
    return new URL(url).host.replace(/^www\./, "");
  } catch {
    return url;
  }
}

// ------------------------------------------------------------------ cycles
export type CycleLifecycle = "UPCOMING" | "OPEN" | "CLOSED" | "HISTORICAL" | "UNDETERMINED";

export type AdmissionsCycle = {
  label: string;
  normalized: string | null;
  format?: string | null;
  start_year?: number | null;
  end_year?: number | null;
  intake?: string | null;
  round?: string | null;
  lifecycle: CycleLifecycle;
  application_opens: string | null;
  application_closes: string | null;
  published_on?: string | null;
  last_verified_at?: string | null;
  source_url?: string | null;
  verification_status?: string;
  /** The approved cycle that replaced this one, when a reviewer recorded that. */
  superseded_by?: string | null;
};

export type AdmissionsLinkWithCycle = AdmissionsLink & {
  cycle?: AdmissionsCycle | null;
  cycles?: AdmissionsCycle[];
  needs_revalidation?: boolean;
  source_scope?: string | null;
};

export const CYCLE_UNCONFIRMED = "Cycle not confirmed";

/** The cycle a student is being shown, or null. Never substitutes a different cycle. */
export function currentCycle(link: AdmissionsLinkWithCycle | null): AdmissionsCycle | null {
  if (!link) return null;
  if (link.cycle) return link.cycle;
  const history = link.cycles ?? [];
  return history.length ? history[0] : null;
}

/** "{label} admissions cycle" - the institution's own wording, never a computed year. */
export function cycleHeading(cycle: AdmissionsCycle | null): string {
  if (!cycle || !cycle.label) return CYCLE_UNCONFIRMED;
  return `${cycle.label} admissions cycle`;
}

/**
 * Lifecycle wording, derived from the dates the source published.
 *
 * A stored "OPEN" is deliberately not trusted on its own: a page verified last year cannot make a
 * window open today. With no dates the honest answer is that nothing is published.
 */
export function cyclePhase(cycle: AdmissionsCycle | null, today: Date = new Date()): string {
  if (!cycle) return "";
  if (cycle.superseded_by) return `Superseded by the ${cycle.superseded_by} guide`;
  if (cycle.lifecycle === "HISTORICAL") return "Historical guide";
  const opens = cycle.application_opens ? new Date(cycle.application_opens) : null;
  const closes = cycle.application_closes ? new Date(cycle.application_closes) : null;
  if (opens && closes) {
    if (today < opens) return `Application window opens ${cycle.application_opens}`;
    if (today > closes) return `Application window closed ${cycle.application_closes}`;
    return `Application window open until ${cycle.application_closes}`;
  }
  if (closes) {
    return today > closes
      ? `Application window closed ${cycle.application_closes}`
      : `Application window closes ${cycle.application_closes}`;
  }
  if (opens) return `Application window opens ${cycle.application_opens}`;
  return "No application dates published";
}

/** Earlier verified cycles, newest first, excluding the one shown as current. */
export function previousCycles(link: AdmissionsLinkWithCycle | null): AdmissionsCycle[] {
  const history = link?.cycles ?? [];
  if (history.length <= 1) return [];
  return history.slice(1);
}

// ------------------------------------------------------------------ coverage state (Campaign 27)
/**
 * What a visitor may conclude about this institution's admissions information.
 *
 * The distinctions exist because "an admissions URL exists" is not "the institution's admissions are
 * verified", and neither is "we hold a record". A page that shows one green badge for all of them
 * teaches a student to trust the badge rather than the evidence, so the state is computed from the
 * verified links and the record's own provenance, and rendered as a sentence.
 */
export type AdmissionsCoverageState =
  | "verified-levels"
  | "identity-only"
  | "unverified"
  | "none-recorded";

export type AdmissionsCoverage = {
  state: AdmissionsCoverageState;
  levels: AdmissionsLevel[];
  label: string;
  detail: string;
};

const LEVEL_WORD: Record<AdmissionsLevel, string> = {
  general: "general international admissions",
  undergraduate: "undergraduate",
  graduate: "master's",
  doctoral: "doctoral (PhD)",
};

export function admissionsCoverage(
  links: AdmissionsLinkWithCycle[] | null | undefined,
  provenance: { verified?: boolean } | null | undefined,
): AdmissionsCoverage {
  const present = (links ?? []).filter((link) => link && link.url).map((link) => link.level);
  const ordered = (Object.keys(LEVEL_WORD) as AdmissionsLevel[]).filter((level) =>
    present.includes(level),
  );
  if (provenance?.verified !== true) {
    // The record itself is withheld. Naming the levels we hold would suggest they are usable.
    return {
      state: "unverified",
      levels: [],
      label: "Admissions information not verified",
      detail:
        "We hold a record for this institution, but our evidence has not been approved, so no " +
        "admissions details are shown. Confirm them on the university's own page.",
    };
  }
  if (ordered.length === 0) {
    return {
      state: "none-recorded",
      levels: [],
      label: "No verified admissions page yet",
      detail:
        "The institution's identity is verified, but no admissions page of its own has been " +
        "approved in our records yet. Nothing is assumed from a general website address.",
    };
  }
  if (!ordered.some((level) => level !== "general")) {
    return {
      state: "identity-only",
      levels: ordered,
      label: "Verified general admissions page only",
      detail:
        "Only a general international admissions page is verified. Undergraduate, master's and " +
        "doctoral routes are not verified separately, so they are not claimed.",
    };
  }
  return {
    state: "verified-levels",
    levels: ordered,
    label: `Verified admissions routes: ${ordered.map((level) => LEVEL_WORD[level]).join(", ")}`,
    detail:
      "Each route below is linked to the institution's own page and was approved by a reviewer. " +
      "A level that is missing was not verified, and is not inferred from another level.",
  };
}
