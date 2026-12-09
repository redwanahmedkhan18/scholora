"use client";

import { useQuery } from "@tanstack/react-query";
import { adminFetch } from "@/lib/admin";

type Dict = Record<string, any>;

const BD_TONE: Record<string, string> = {
  VERIFIED: "bg-emerald-100 text-emerald-800",
  NEEDS_REVIEW: "bg-amber-100 text-amber-900",
  CONFLICTING: "bg-rose-100 text-rose-800",
  OUTDATED: "bg-orange-100 text-orange-800",
  SOURCE_NOT_FOUND: "bg-slate-100 text-slate-600",
  NOT_APPLICABLE: "bg-slate-100 text-slate-500",
};

const BD_LABEL: Record<string, string> = {
  VERIFIED: "verified",
  NEEDS_REVIEW: "needs review",
  CONFLICTING: "conflicting",
  OUTDATED: "outdated",
  SOURCE_NOT_FOUND: "no source",
  NOT_APPLICABLE: "n/a",
};

/**
 * Evidence-backed coverage across all destination scopes (Campaign 77).
 *
 * Every figure here names its denominator. The top line reads "N of 17 scopes ..." and never a
 * bare percentage, because "80% verified" without saying 80% of *what* is exactly the number this
 * page exists to stop people quoting. Bangladesh evidence is a separate column, never merged with
 * general institutional coverage.
 */
export function CoverageDashboard() {
  const query = useQuery<Dict, Error>({
    queryKey: ["admin", "/coverage/destinations"],
    queryFn: () => adminFetch<Dict>("/coverage/destinations"),
  });
  const data = query.data;
  const error = query.error ? query.error.message : "";
  const loading = query.isPending;

  return (
    <div className="space-y-4">
      <section className="rounded-2xl bg-white p-5 shadow-sm ring-1 ring-slate-200">
        <h1 className="text-base font-bold text-slate-900">Destination coverage</h1>
        <p className="mt-1 max-w-3xl text-xs leading-relaxed text-slate-500">
          How much of Scholara is actually evidenced, per destination. An institution counts toward
          coverage only when its identity carries an official institutional source — a row named after
          a university is not coverage. Bangladesh evidence is tracked on its own axis and is never
          merged into the general figure.
        </p>
        {error && <p className="mt-3 text-xs text-rose-700">{error}</p>}
        {loading && <p className="mt-3 text-xs text-slate-500">Loading coverage…</p>}
        {data && (
          <div className="mt-4 grid gap-3 sm:grid-cols-2">
            <div className="rounded-xl bg-slate-50 p-3">
              <p className="text-[11px] font-semibold uppercase tracking-wide text-slate-500">
                Institutional coverage
              </p>
              <p className="mt-1 text-sm font-bold text-slate-900">{data.summary?.coverage_statement}</p>
            </div>
            <div className="rounded-xl bg-slate-50 p-3">
              <p className="text-[11px] font-semibold uppercase tracking-wide text-slate-500">
                Bangladesh evidence
              </p>
              <p className="mt-1 text-sm font-bold text-slate-900">{data.summary?.bangladesh_statement}</p>
            </div>
          </div>
        )}
      </section>

      {data && (
        <section className="overflow-hidden rounded-2xl bg-white shadow-sm ring-1 ring-slate-200">
          <div className="overflow-x-auto">
            <table className="w-full text-left text-[12px]">
              <caption className="sr-only">
                Coverage by destination scope, with numerator and denominator for each dimension.
              </caption>
              <thead className="bg-slate-50 text-[10px] uppercase tracking-wide text-slate-500">
                <tr>
                  <th className="p-2">Scope</th>
                  <th className="p-2 text-right">Institutions</th>
                  <th className="p-2 text-right">With official source</th>
                  <th className="p-2 text-right">Programmes</th>
                  <th className="p-2 text-right">Verified</th>
                  <th className="p-2 text-right">Needs review</th>
                  <th className="p-2 text-right">Outdated</th>
                  <th className="p-2 text-right">Conflict</th>
                  <th className="p-2">Bangladesh evidence</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-100">
                {(data.scopes ?? []).map((s: Dict) => (
                  <tr key={s.iso2} className="tabular-nums">
                    <td className="p-2">
                      <span className="font-semibold text-slate-800">{s.name}</span>
                      <span className="ml-1 font-mono text-[10px] text-slate-400">{s.iso2}</span>
                      {!s.present_in_catalogue && (
                        <span className="ml-1 rounded bg-rose-100 px-1 py-0.5 text-[9px] font-bold text-rose-800">
                          not in catalogue
                        </span>
                      )}
                    </td>
                    <td className="p-2 text-right text-slate-700">{s.institutions}</td>
                    <td className="p-2 text-right">
                      <span className={s.institutions_with_official_source > 0 ? "font-bold text-emerald-700" : "text-slate-400"}>
                        {s.institutions_with_official_source}
                      </span>
                      <span className="text-[10px] text-slate-400"> / {s.institutions}</span>
                    </td>
                    <td className="p-2 text-right text-slate-700">{s.programmes}</td>
                    <td className="p-2 text-right text-emerald-700">{s.verified_claims}</td>
                    <td className="p-2 text-right text-amber-700">{s.needs_review_claims}</td>
                    <td className="p-2 text-right text-orange-700">{s.outdated_claims}</td>
                    <td className="p-2 text-right text-rose-700">{s.conflicting_claims}</td>
                    <td className="p-2">
                      <span className={`rounded px-1.5 py-0.5 text-[10px] font-bold ${BD_TONE[s.bangladesh_evidence] ?? ""}`}>
                        {BD_LABEL[s.bangladesh_evidence] ?? s.bangladesh_evidence}
                      </span>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </section>
      )}

      {data && (data.additional_destinations_in_catalogue ?? []).length > 0 && (
        <section className="rounded-2xl bg-slate-50 p-4 text-[11px] leading-relaxed text-slate-700 ring-1 ring-slate-200">
          <p className="font-bold text-slate-900">In the catalogue, but not a product scope</p>
          <p className="mt-1">
            These are seeded country records that are not one of the seventeen destination scopes. They
            are shown so the absence is a statement, not an oversight — and they are never counted in
            any coverage figure.
          </p>
          <ul className="mt-1 list-disc space-y-0.5 pl-4">
            {(data.additional_destinations_in_catalogue ?? []).map((e: Dict) => (
              <li key={e.iso2 ?? e.name}>
                <span className="font-semibold">{e.name}</span>
                {e.iso2 ? <span className="ml-1 font-mono text-[10px] text-slate-400">{e.iso2}</span> : null}
                {e.known_out_of_scope ? " — known out-of-scope seed; adding it as a destination is a product decision." : ""}
              </li>
            ))}
          </ul>
        </section>
      )}

      {data && (
        <section className="rounded-2xl bg-amber-50 p-4 text-[11px] leading-relaxed text-amber-900 ring-1 ring-amber-200">
          <p className="font-bold">What these numbers do not say</p>
          <ul className="mt-1 list-disc space-y-0.5 pl-4">
            <li>An institution with an official source is <em>covered</em>, not <em>complete</em>: programme-level figures can still be missing.</li>
            <li>“No source” for Bangladesh means no evidence was captured — it never means the university is ineligible.</li>
            <li>Scotland (GB-SCT) is a region of the UK, counted once; the denominator is the seventeen product scopes.</li>
            <li>This is a baseline across the approved destinations, not a claim of worldwide university coverage.</li>
          </ul>
        </section>
      )}
    </div>
  );
}
