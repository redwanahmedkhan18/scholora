/**
 * Bangladesh-specific eligibility (Campaign 24).
 *
 * "International admissions are open" is not an answer to "can I apply with HSC from Bangladesh".
 * The API therefore sends a status and its provenance, and this module renders exactly that: a
 * verified statement keeps its source link, and anything unverified is labelled as unverified
 * rather than being left to look like a yes.
 */
export type BangladeshStatus =
  | "VERIFIED_BANGLADESH_ELIGIBLE"
  | "INTERNATIONAL_ADMISSIONS_OPEN_BANGLADESH_UNCONFIRMED"
  | "BANGLADESH_ELIGIBILITY_NOT_VERIFIED"
  | "BANGLADESH_QUALIFICATION_RESTRICTED";

export type BangladeshEligibility = {
  status: BangladeshStatus;
  label: string;
  verified: boolean;
  scope: "university" | "program";
  source_url: string | null;
  verified_at: string | null;
  evidence?: string | null;
  programme_overrides?: (BangladeshEligibility & {
    programme: { id: number; name: string; slug: string };
  })[];
};

export const NOT_VERIFIED: BangladeshStatus = "BANGLADESH_ELIGIBILITY_NOT_VERIFIED";

/** A status with no verified claim is shown as not verified, whatever string it carries. */
export function bangladeshStatus(value: BangladeshEligibility | null | undefined): BangladeshStatus {
  if (!value || !value.verified) return NOT_VERIFIED;
  return value.status ?? NOT_VERIFIED;
}

/** The sentence a student reads. Never turns "unconfirmed" or "not verified" into an acceptance. */
export function bangladeshLabel(value: BangladeshEligibility | null | undefined): string {
  switch (bangladeshStatus(value)) {
    case "VERIFIED_BANGLADESH_ELIGIBLE":
      return "Bangladesh qualifications accepted (verified)";
    case "BANGLADESH_QUALIFICATION_RESTRICTED":
      return "Bangladeshi qualification restricted (official statement)";
    case "INTERNATIONAL_ADMISSIONS_OPEN_BANGLADESH_UNCONFIRMED":
      return "International admissions open — Bangladesh-specific eligibility not confirmed";
    default:
      return "Bangladesh eligibility not verified";
  }
}

/** Whether the state is one that must be visually flagged rather than shown as neutral. */
export function isBangladeshWarning(value: BangladeshEligibility | null | undefined): boolean {
  const status = bangladeshStatus(value);
  return status === "BANGLADESH_QUALIFICATION_RESTRICTED" ||
    status === "BANGLADESH_ELIGIBILITY_NOT_VERIFIED" ||
    status === "INTERNATIONAL_ADMISSIONS_OPEN_BANGLADESH_UNCONFIRMED";
}
