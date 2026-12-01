/**
 * The decision a reviewer is about to record, and whether the review API will accept it (Campaign 28).
 *
 * The backend enforces these rules (`app/services/review.py`); this module mirrors them so the button
 * that would be refused is disabled and the reason is shown *before* the click, instead of the reviewer
 * learning the rule from a 400. It is a mirror, not the authority: the server still decides.
 *
 * The rules, and why each exists:
 *
 *   * **A non-verified decision needs a note.** "Not approved" without a reason is a decision a later
 *     dispute cannot examine - and the measured symptom was worse than that: the admin panel's
 *     "outdated" button sent no note at all, so it could never succeed.
 *   * **Withdrawal and retirement need a reason**, because they change what evidence the register is
 *     allowed to use, and the reason is the only record of why.
 *   * **A verified row can be withdrawn but never retired**: retirement says a row never was evidence,
 *     and an approval says it was.
 *   * **Retirement is not allowed on a verified row** for the same reason in the other direction.
 */
export type ReviewAction =
  | "VERIFIED"
  | "NEEDS_REVIEW"
  | "OUTDATED"
  | "CONFLICTING"
  | "WITHDRAW"
  | "RETIRE";

export type DecisionRequest = {
  path: string;
  body: Record<string, string>;
};

export type DecisionPlan =
  | { ok: true; request: DecisionRequest }
  | { ok: false; reason: string };

const NOTE_REQUIRED: ReviewAction[] = ["NEEDS_REVIEW", "OUTDATED", "CONFLICTING"];

export function planDecision(
  claimId: number,
  action: ReviewAction,
  note: string,
  currentStatus?: string | null,
): DecisionPlan {
  const text = (note ?? "").trim();
  if (!Number.isInteger(claimId) || claimId <= 0) {
    return { ok: false, reason: "This row has no claim id, so there is nothing to decide." };
  }
  const status = String(currentStatus ?? "").toUpperCase();

  if (action === "WITHDRAW") {
    if (!text) return { ok: false, reason: "Withdrawing needs a reason: it is kept as the history of this evidence." };
    return { ok: true, request: { path: `/verification/${claimId}/withdraw`, body: { reason: text } } };
  }
  if (action === "RETIRE") {
    if (status === "VERIFIED") {
      return { ok: false, reason: "A verified field can only be withdrawn; retiring would erase an approval." };
    }
    if (!text) return { ok: false, reason: "Retiring needs a reason: it says this row was never evidence." };
    return { ok: true, request: { path: `/verification/${claimId}/retire`, body: { reason: text } } };
  }

  if (NOTE_REQUIRED.includes(action) && !text) {
    return {
      ok: false,
      reason: "A decision that is not an approval needs a note - the note is what a later dispute examines.",
    };
  }
  const body: Record<string, string> = { status: action };
  if (text) body.note = text;
  return { ok: true, request: { path: `/verification/${claimId}/resolve`, body } };
}

/** Which actions make sense for a row in this state - so the UI cannot offer the wrong one. */
export function availableActions(currentStatus?: string | null): ReviewAction[] {
  const status = String(currentStatus ?? "").toUpperCase();
  if (status === "WITHDRAWN" || status === "RETIRED") return [];
  if (status === "VERIFIED") return ["WITHDRAW"];
  return ["VERIFIED", "NEEDS_REVIEW", "OUTDATED", "CONFLICTING", "WITHDRAW", "RETIRE"];
}

/** What a decision will do to the institution, in words a reviewer can act on. */
export function consequenceText(
  action: ReviewAction,
  currentStatus?: string | null,
): string {
  const status = String(currentStatus ?? "").toUpperCase();
  switch (action) {
    case "VERIFIED":
      return "Approving marks this field's evidence as certified. The record becomes presentable only when every registered field is approved and no change is pending.";
    case "NEEDS_REVIEW":
      return "Sends the field back to the queue. The record stays withheld until the field is decided.";
    case "OUTDATED":
      return "Records that the source no longer supports the current value. The record is withheld.";
    case "CONFLICTING":
      return "Records that sources disagree. The record is withheld and the conflict stays visible.";
    case "WITHDRAW":
      return "Retracts the evidence (history kept). The field keeps withholding the record.";
    case "RETIRE":
      return status === "VERIFIED"
        ? "Not available for an approved field."
        : "Removes a row that was never evidence from the register's reasoning. It cannot promote anything: the record must still be approved field by field.";
    default:
      return "";
  }
}
