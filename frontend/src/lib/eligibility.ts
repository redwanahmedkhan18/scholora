/**
 * Eligibility assessment presentation (Campaign 75).
 *
 * The rule this file exists to enforce: a verdict is rendered as strongly as the engine earned it,
 * and no stronger. Only `ELIGIBLE` is green. `NOT_ELIGIBLE` is red. Everything else - unknown,
 * missing information, conflicting evidence, conditional - is neutral or amber, because "we cannot
 * determine this from official evidence" is not a rejection and must never look like one.
 *
 * There is deliberately no confidence score, percentage or probability anywhere in this module:
 * no validated model produces one, so displaying one would be an invented number.
 */

export type EligibilityVerdict =
  | "ELIGIBLE"
  | "NOT_ELIGIBLE"
  | "CONDITIONALLY_ELIGIBLE"
  | "INSUFFICIENT_INFORMATION"
  | "UNKNOWN"
  | "CONFLICTING_EVIDENCE";

export type EvidenceStatus =
  | "VERIFIED"
  | "NEEDS_REVIEW"
  | "OUTDATED"
  | "CONFLICTING"
  | "NOT_FOUND"
  | "NOT_COMPARABLE"
  | "UNKNOWN";

export type DimensionOutcome =
  | "SATISFIED"
  | "NOT_SATISFIED"
  | "INSUFFICIENT_INFORMATION"
  | "UNKNOWN"
  | "CONFLICTING_EVIDENCE"
  | "CONDITIONAL"
  | "NOT_APPLICABLE";

export type EligibilityDimension = {
  key: string;
  label: string;
  scope: string;
  mandatory: boolean;
  requirement: { value?: string | null; source_url?: string | null };
  evidence_status: EvidenceStatus;
  applicant_status: string;
  outcome: DimensionOutcome;
  missing_information: string[];
  notes: string[];
  /** What the applicant's own answers contributed (never evidence about a rule). */
  provided?: Record<string, unknown>;
  evidence: {
    source_url?: string | null;
    verified_at?: string | null;
    verified_by?: string | null;
    /** The sentence the reviewer read. NULL means none was captured - never invented text. */
    evidence_excerpt?: string | null;
    /** The country section a passage sits in (e.g. "Bangladesh") when a page groups by country. */
    evidence_scope?: string | null;
  };
};

export type EligibilityAssessment = {
  verdict: EligibilityVerdict;
  verdict_label?: string;
  explanation?: string;
  dimensions: EligibilityDimension[];
  missing_information: Array<{ dimension: string; label: string; ask: string }>;
  citations: Array<{ label: string; url: string; verified_at?: string | null }>;
  conflicts?: string[];
  evaluator_version?: string;
  policy_version?: string;
  computed_at?: string;
  /** Present when reading a *stored* assessment whose evidence has changed since it was made. */
  stale?: boolean;
  stored_verdict?: EligibilityVerdict;
  current_verdict?: EligibilityVerdict;
};

/** Display weight per verdict. Green is reserved for the one verdict that earned it. */
export const VERDICT_STYLE: Record<EligibilityVerdict, { label: string; className: string }> = {
  ELIGIBLE: {
    label: "Every verified requirement is satisfied",
    className: "bg-emerald-50 text-emerald-900 ring-emerald-300",
  },
  NOT_ELIGIBLE: {
    label: "A verified requirement is not met",
    className: "bg-rose-50 text-rose-900 ring-rose-300",
  },
  CONDITIONALLY_ELIGIBLE: {
    label: "Conditional on a published condition",
    className: "bg-amber-50 text-amber-900 ring-amber-300",
  },
  INSUFFICIENT_INFORMATION: {
    label: "More of your information is needed",
    className: "bg-sky-50 text-sky-900 ring-sky-300",
  },
  UNKNOWN: {
    label: "Unknown — official evidence is missing",
    className: "bg-slate-100 text-slate-800 ring-slate-300",
  },
  CONFLICTING_EVIDENCE: {
    label: "Official sources disagree — review required",
    className: "bg-violet-50 text-violet-900 ring-violet-300",
  },
};

export const OUTCOME_LABEL: Record<DimensionOutcome, string> = {
  SATISFIED: "Satisfied",
  NOT_SATISFIED: "Not satisfied",
  INSUFFICIENT_INFORMATION: "Your information is missing",
  UNKNOWN: "Unknown",
  CONFLICTING_EVIDENCE: "Sources disagree",
  CONDITIONAL: "Conditional",
  NOT_APPLICABLE: "Not applicable",
};

export const EVIDENCE_LABEL: Record<EvidenceStatus, string> = {
  VERIFIED: "Requirement verified",
  NEEDS_REVIEW: "Requirement not yet verified",
  OUTDATED: "Requirement needs re-checking",
  CONFLICTING: "Sources conflict",
  NOT_FOUND: "No requirement recorded",
  NOT_COMPARABLE: "Not comparable",
  UNKNOWN: "Unknown",
};

export const OUTCOME_STYLE: Record<DimensionOutcome, string> = {
  SATISFIED: "bg-emerald-50 text-emerald-800 ring-emerald-200",
  NOT_SATISFIED: "bg-rose-50 text-rose-800 ring-rose-200",
  INSUFFICIENT_INFORMATION: "bg-sky-50 text-sky-800 ring-sky-200",
  UNKNOWN: "bg-slate-100 text-slate-700 ring-slate-200",
  CONFLICTING_EVIDENCE: "bg-violet-50 text-violet-800 ring-violet-200",
  CONDITIONAL: "bg-amber-50 text-amber-800 ring-amber-200",
  NOT_APPLICABLE: "bg-slate-50 text-slate-500 ring-slate-200",
};

/** The verdict of an assessment, or `UNKNOWN` when the payload is not shaped like one. */
export function verdictOf(value: EligibilityAssessment | null | undefined): EligibilityVerdict {
  const verdict = value?.verdict as EligibilityVerdict | undefined;
  return verdict && verdict in VERDICT_STYLE ? verdict : "UNKNOWN";
}

/** True only for the verdict that permits green styling. */
export function isEligible(value: EligibilityAssessment | null | undefined): boolean {
  return verdictOf(value) === "ELIGIBLE";
}

/** Dimensions a student can read without being told they are a decision about them. */
export function dimensionsToShow(value: EligibilityAssessment | null | undefined): EligibilityDimension[] {
  return (value?.dimensions ?? []).filter(
    (dim) => dim.outcome !== "NOT_APPLICABLE" && (dim.requirement?.value || dim.notes?.length),
  );
}

/**
 * Whether a stored assessment must be re-run before it is relied on.
 *
 * The API sets `stale` when the evidence behind a stored verdict has changed. A stale assessment is
 * never presented as current, whatever its stored verdict said.
 */
export function reassessmentRequired(value: EligibilityAssessment | null | undefined): boolean {
  return Boolean(value?.stale);
}

/** The country scope a dimension's evidence was recorded under, when the source states one. */
export function evidenceScope(value: EligibilityDimension | null | undefined): string | null {
  return value?.evidence?.evidence_scope ?? null;
}
