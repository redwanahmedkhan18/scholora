/**
 * Admissions *availability* for the UI (Campaign 77).
 *
 * This is deliberately a different dimension from eligibility. A student with perfect grades cannot
 * apply while recruitment is paused, and a student who fails every threshold can still apply when it
 * is open. The backend answers the two questions separately (`app/services/availability.py`); this
 * module renders the availability answer and, above all, never lets a PAUSED or CLOSED route read as
 * "you are not eligible".
 *
 * The states are fixed. Anything the server sends that is not one of them is treated as UNKNOWN, so a
 * future server-side state cannot leak into the UI as an unintended label.
 */
export type AvailabilityState =
  | "OPEN"
  | "PAUSED"
  | "CLOSED"
  | "NOT_YET_ANNOUNCED"
  | "UNKNOWN";

export type AvailabilityReading = {
  state: AvailabilityState | string;
  label?: string;
  reason?: string;
  scope?: {
    institution_id?: number;
    programme_id?: number | null;
    applicant_country_iso2?: string | null;
    evidence_scope?: string | null;
  };
  evidence?: {
    state?: string | null;
    scope?: string | null;
    applies_to?: string | null;
    source_url?: string | null;
    source_type?: string | null;
    verified_at?: string | null;
    verified_by?: string | null;
    evidence_excerpt?: string | null;
    evidence_location?: string | null;
    intake?: string | null;
    opens?: string | null;
    closes?: string | null;
    origin?: string | null;
  } | null;
  scoped_states?: Array<{ state?: string | null; scope?: string | null; source_url?: string | null }>;
  checked_at?: string | null;
  is_academic_verdict?: boolean;
  note?: string | null;
};

export const STATES: AvailabilityState[] = ["OPEN", "PAUSED", "CLOSED", "NOT_YET_ANNOUNCED", "UNKNOWN"];

const KNOWN = new Set<string>(STATES);

/** Whatever the server said, narrowed to a state we are willing to render. Unknown strings => UNKNOWN. */
export function availabilityState(reading: AvailabilityReading | null | undefined): AvailabilityState {
  const raw = String(reading?.state ?? "").toUpperCase();
  return (KNOWN.has(raw) ? raw : "UNKNOWN") as AvailabilityState;
}

/** The student's sentence. Never an eligibility verdict, never a probability. */
export function availabilityLabel(reading: AvailabilityReading | null | undefined): string {
  switch (availabilityState(reading)) {
    case "OPEN":
      return "Applications currently open";
    case "PAUSED":
      return "Recruitment temporarily paused";
    case "CLOSED":
      return "Applications closed for this intake";
    case "NOT_YET_ANNOUNCED":
      return "Next intake not yet announced";
    default:
      return "Current availability not verified";
  }
}

/** A subtle visual class per state. PAUSED and CLOSED are amber/neutral, never red rejection tones. */
export function availabilityTone(state: AvailabilityState): string {
  switch (state) {
    case "OPEN":
      return "bg-emerald-50 text-emerald-900 ring-emerald-200";
    case "PAUSED":
      return "bg-amber-50 text-amber-900 ring-amber-200";
    case "CLOSED":
      return "bg-slate-100 text-slate-800 ring-slate-200";
    case "NOT_YET_ANNOUNCED":
      return "bg-sky-50 text-sky-900 ring-sky-200";
    default:
      return "bg-slate-50 text-slate-700 ring-slate-200";
  }
}

/** Whether the route is scoped to one applicant country rather than everyone. */
export function isScoped(reading: AvailabilityReading | null | undefined): boolean {
  const applies = (reading?.evidence?.applies_to ?? "").toLowerCase();
  return applies.startsWith("applicants");
}

/**
 * The one-line "why" under the label.
 *
 * It states the scope in plain words so a Bangladesh-scoped pause is not read as a general fact, and
 * it spells out the availability/eligibility separation every time the answer is not OPEN, because
 * that is exactly the moment a student is most likely to conclude "so I'm rejected".
 */
export function availabilityDetail(reading: AvailabilityReading | null | undefined): string {
  const state = availabilityState(reading);
  const evidence = reading?.evidence ?? null;
  const scope = (evidence?.applies_to ?? "").trim();

  if (state === "PAUSED") {
    return `The institution states recruitment is paused${scope ? ` for ${scope}` : ""}. This is an ` +
      "availability fact, not a judgement about your qualifications — there is simply no application " +
      "to make at the moment.";
  }
  if (state === "CLOSED") {
    const dates = [evidence?.opens && `opened ${evidence.opens}`, evidence?.closes && `closed ${evidence.closes}`]
      .filter(Boolean).join(", ");
    return `Applications are closed for this intake${dates ? ` (${dates})` : ""}. A closed intake is ` +
      "not a rejection; check back for the next one.";
  }
  if (state === "OPEN") {
    return `Applications are being accepted${scope ? ` ${scope}` : ""}. Whether an application would ` +
      "succeed still depends on the academic requirements, which are checked separately.";
  }
  if (state === "NOT_YET_ANNOUNCED") {
    return "The institution has not yet published the next intake, so we cannot say whether " +
      "applications are open.";
  }
  // UNKNOWN — say precisely which kind of unknown, never guess.
  const reason = String(reading?.reason ?? "").toUpperCase();
  if (reason === "CAPTURED_NOT_REVIEWED") {
    return "We have captured a statement but a reviewer has not yet approved it, so it is not shown " +
      "as current availability.";
  }
  if (reason === "EVIDENCE_OUTDATED") {
    return "The availability evidence we hold is out of date, so we will not state a status until it " +
      "is refreshed.";
  }
  if (reason === "SOURCES_DISAGREE") {
    return "Our sources disagree about current availability, so we give no status until a reviewer " +
      "resolves the conflict.";
  }
  if (reason === "PASSAGE_CHANGED") {
    return "The source page has changed since a reviewer approved it, so the status is withheld until " +
      "the new wording is read.";
  }
  if ((reading?.scoped_states ?? []).length > 0) {
    return "We hold an availability statement that applies only to applicants from one country, and " +
      "nothing that covers every applicant. Confirm your own situation with a counselor.";
  }
  return "We do not hold verified evidence about current availability, so we will not guess.";
}

/** ISO date only, for the "checked/verified on" line. Returns null when there is nothing to show. */
export function availabilityCheckedOn(reading: AvailabilityReading | null | undefined): string | null {
  const stamp = reading?.evidence?.verified_at ?? reading?.checked_at ?? null;
  if (!stamp) return null;
  return String(stamp).slice(0, 10);
}
