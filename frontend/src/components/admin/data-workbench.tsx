"use client";

import { useCallback, useRef, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { AuthError, adminFetch } from "@/lib/admin";
import {
  availableActions,
  consequenceText,
  planDecision,
  type ReviewAction,
} from "@/lib/review-actions";

type Dict = Record<string, any>;

function useResource<T = Dict>(path: string) {
  const queryClient = useQueryClient();
  const query = useQuery<T, Error>({ queryKey: ["admin", path], queryFn: () => adminFetch<T>(path) });
  const reload = useCallback(
    () => queryClient.invalidateQueries({ queryKey: ["admin", path] }),
    [queryClient, path],
  );
  const error = query.error
    ? query.error instanceof AuthError ? query.error.message : (query.error.message ?? "Could not load.")
    : "";
  return { data: query.data ?? null, error, loading: query.isPending, reload };
}

function Panel({ title, hint, action, children }: {
  title: string; hint?: string; action?: React.ReactNode; children: React.ReactNode;
}) {
  return (
    <section className="rounded-2xl bg-white p-5 shadow-sm ring-1 ring-slate-200">
      <div className="mb-3 flex flex-wrap items-start justify-between gap-3">
        <div>
          <h2 className="text-sm font-bold text-slate-900">{title}</h2>
          {hint && <p className="mt-0.5 max-w-2xl text-xs leading-relaxed text-slate-500">{hint}</p>}
        </div>
        {action}
      </div>
      {children}
    </section>
  );
}

function Btn({ children, onClick, tone = "brand", disabled, small }: {
  children: React.ReactNode; onClick?: () => void; tone?: "brand" | "ghost" | "danger";
  disabled?: boolean; small?: boolean;
}) {
  const tones = {
    brand: "bg-brand-900 text-white hover:bg-brand-800 disabled:bg-slate-300",
    ghost: "bg-white text-slate-700 ring-1 ring-slate-300 hover:bg-slate-50 disabled:text-slate-400",
    danger: "bg-rose-600 text-white hover:bg-rose-500 disabled:bg-slate-300",
  };
  return (
    <button type="button" onClick={onClick} disabled={disabled}
      className={`rounded-lg font-semibold transition ${small ? "px-2.5 py-1 text-[11px]" : "px-3.5 py-2 text-xs"} ${tones[tone]} disabled:cursor-not-allowed`}>
      {children}
    </button>
  );
}

const ACTION_TONE: Dict = {
  CREATE: "bg-emerald-100 text-emerald-800",
  UPDATE: "bg-sky-100 text-sky-800",
  CONFLICT: "bg-amber-100 text-amber-900",
  UNCHANGED: "bg-slate-100 text-slate-500",
  ERROR: "bg-rose-100 text-rose-800",
};

/* ====================================================== import workbench */
/**
 * Bulk loading that cannot violate the integrity policy.
 *
 * Nothing an operator uploads touches a live table. The file is parsed, matched against
 * existing records and diffed field by field; a value that contradicts an already-VERIFIED
 * record is flagged CONFLICT and left unapproved, because "conflicting sources are surfaced,
 * not silently overwritten" is a product rule, not a preference. Committing writes one
 * provenance row per changed field, so every figure on the public site traces to a URL.
 */
export function DataWorkbench() {
  const schemas = useResource<Dict>("/import/schemas");
  const batches = useResource<Dict>("/import/batches");
  const [entityType, setEntityType] = useState("university");
  const [content, setContent] = useState("");
  const [filename, setFilename] = useState("");
  const [sourceUrl, setSourceUrl] = useState("");
  const [sourceType, setSourceType] = useState("TIER_1_OFFICIAL_UNIVERSITY");
  const [notes, setNotes] = useState("");
  const [busy, setBusy] = useState(false);
  const [msg, setMsg] = useState("");
  const [openBatch, setOpenBatch] = useState<number | null>(null);
  const fileRef = useRef<HTMLInputElement>(null);

  const pickFile = (file?: File) => {
    if (!file) return;
    setFilename(file.name);
    const reader = new FileReader();
    reader.onload = () => setContent(String(reader.result ?? ""));
    reader.readAsText(file);
  };

  const loadTemplate = async () => {
    try {
      const res = await adminFetch<Dict>(`/import/template/${entityType}`);
      setContent(res.csv);
      setFilename(`${entityType}-template.csv`);
      setMsg("Template loaded — replace the example row with your data.");
    } catch (e: any) { setMsg(e?.message ?? "Could not load template."); }
  };

  const stage = async () => {
    setBusy(true); setMsg("");
    try {
      const res = await adminFetch<Dict>("/import/stage", {
        method: "POST",
        body: JSON.stringify({
          entity_type: entityType, content, filename,
          source_url: sourceUrl, source_type: sourceType, notes,
        }),
      });
      setMsg(`Staged ${res.reference}: ${res.created_rows} new, ${res.updated_rows} updates, ${res.conflict_rows} conflicts, ${res.skipped_rows} skipped. Nothing committed yet.`);
      setContent(""); setFilename("");
      setOpenBatch(res.id);
      await batches.reload();
    } catch (e: any) { setMsg(e?.message ?? "Staging failed."); }
    finally { setBusy(false); }
  };

  const types = schemas.data?.entity_types ?? [];
  const spec = types.find((t: Dict) => t.key === entityType);

  return (
    <div className="space-y-5">
      <Panel
        title="Stage an import"
        hint="CSV or JSON. Nothing is written to live tables until you review the diff and commit."
        action={<Btn tone="ghost" small onClick={loadTemplate}>Download template</Btn>}
      >
        <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-4">
          <label className="block">
            <span className="text-[11px] font-semibold text-slate-700">Record type</span>
            <select className="mt-1 w-full rounded-lg border border-slate-300 px-2.5 py-1.5 text-xs"
              value={entityType} onChange={(e) => setEntityType(e.target.value)}>
              {types.map((t: Dict) => <option key={t.key} value={t.key}>{t.label}</option>)}
            </select>
          </label>
          <label className="block">
            <span className="text-[11px] font-semibold text-slate-700">Source URL (batch default)</span>
            <input className="mt-1 w-full rounded-lg border border-slate-300 px-2.5 py-1.5 text-xs"
              placeholder="https://university.edu/admissions"
              value={sourceUrl} onChange={(e) => setSourceUrl(e.target.value)} />
          </label>
          <label className="block">
            <span className="text-[11px] font-semibold text-slate-700">Source tier</span>
            <select className="mt-1 w-full rounded-lg border border-slate-300 px-2.5 py-1.5 text-xs"
              value={sourceType} onChange={(e) => setSourceType(e.target.value)}>
              {(schemas.data?.source_types ?? []).map((s: string) =>
                <option key={s} value={s}>{s.replace(/_/g, " ").toLowerCase()}</option>)}
            </select>
          </label>
          <label className="block">
            <span className="text-[11px] font-semibold text-slate-700">Note</span>
            <input className="mt-1 w-full rounded-lg border border-slate-300 px-2.5 py-1.5 text-xs"
              placeholder="e.g. 2026 intake refresh" value={notes} onChange={(e) => setNotes(e.target.value)} />
          </label>
        </div>

        {spec && (
          <p className="mt-2 text-[10px] leading-snug text-slate-500">
            <span className="font-semibold">Required:</span> {spec.required.join(", ")} ·{" "}
            <span className="font-semibold">matched on:</span> {spec.natural_key}
          </p>
        )}

        <div className="mt-3 flex flex-wrap items-center gap-2">
          <input ref={fileRef} type="file" accept=".csv,.json,text/csv,application/json" className="hidden"
            onChange={(e) => pickFile(e.target.files?.[0])} />
          <Btn tone="ghost" small onClick={() => fileRef.current?.click()}>Choose file…</Btn>
          {filename && <span className="text-[11px] text-slate-600">{filename}</span>}
        </div>

        <textarea
          className="mt-2 h-40 w-full rounded-lg border border-slate-300 p-2.5 font-mono text-[11px]"
          placeholder="Paste CSV or JSON here, or choose a file above."
          value={content} onChange={(e) => setContent(e.target.value)} />

        <div className="mt-2 flex items-center gap-3">
          <Btn onClick={stage} disabled={busy || !content.trim()}>
            {busy ? "Staging…" : "Stage for review"}
          </Btn>
          {msg && <span className="text-[11px] text-slate-600">{msg}</span>}
        </div>
      </Panel>

      <Panel title="Batches" hint="Review the field-level diff, resolve conflicts, then commit.">
        {batches.error && <p className="text-xs text-rose-700">{batches.error}</p>}
        {(batches.data?.items ?? []).length === 0 && (
          <p className="py-6 text-center text-xs text-slate-500">No imports yet.</p>
        )}
        <div className="space-y-2">
          {(batches.data?.items ?? []).map((b: Dict) => (
            <div key={b.id} className="rounded-xl border border-slate-200">
              <button type="button" onClick={() => setOpenBatch(openBatch === b.id ? null : b.id)}
                className="flex w-full flex-wrap items-center justify-between gap-2 p-3 text-left">
                <span className="flex items-center gap-2">
                  <span className="font-mono text-xs font-bold text-slate-900">{b.reference}</span>
                  <span className="text-[11px] text-slate-500">{b.entity_type} · {b.row_count} rows</span>
                  <span className={`rounded px-1.5 py-0.5 text-[10px] font-bold ${
                    b.status === "COMMITTED" ? "bg-emerald-100 text-emerald-800"
                      : b.status === "DISCARDED" ? "bg-slate-100 text-slate-500"
                        : "bg-amber-100 text-amber-900"}`}>{b.status}</span>
                </span>
                <span className="flex items-center gap-1.5 text-[10px]">
                  {b.created_rows > 0 && <span className="rounded bg-emerald-100 px-1.5 py-0.5 text-emerald-800">{b.created_rows} new</span>}
                  {b.updated_rows > 0 && <span className="rounded bg-sky-100 px-1.5 py-0.5 text-sky-800">{b.updated_rows} upd</span>}
                  {b.conflict_rows > 0 && <span className="rounded bg-amber-100 px-1.5 py-0.5 text-amber-900">{b.conflict_rows} conflict</span>}
                  {b.skipped_rows > 0 && <span className="rounded bg-slate-100 px-1.5 py-0.5 text-slate-600">{b.skipped_rows} skip</span>}
                </span>
              </button>
              {openBatch === b.id && <BatchDetail id={b.id} onChanged={batches.reload} />}
            </div>
          ))}
        </div>
      </Panel>

      <VerificationQueue />
      <ChangeQueue />
      <IntegrityPanel />
    </div>
  );
}

function BatchDetail({ id, onChanged }: { id: number; onChanged: () => void }) {
  const { data, error, loading, reload } = useResource<Dict>(`/import/batches/${id}`);
  const [busy, setBusy] = useState(false);
  const [msg, setMsg] = useState("");

  const decide = async (rowId: number, decision: string) => {
    setBusy(true);
    try {
      await adminFetch(`/import/batches/${id}/decide`, {
        method: "POST", body: JSON.stringify({ decisions: { [rowId]: decision } }),
      });
      await reload();
    } catch (e: any) { setMsg(e?.message ?? "Failed."); }
    finally { setBusy(false); }
  };

  const act = async (what: "commit" | "discard") => {
    setBusy(true); setMsg("");
    try {
      const res = await adminFetch<Dict>(`/import/batches/${id}/${what}`, { method: "POST" });
      setMsg(what === "commit"
        ? `Committed: ${res.created} created, ${res.updated} updated, ${res.verifications} provenance records written.`
        : "Batch discarded.");
      await reload(); onChanged();
    } catch (e: any) { setMsg(e?.message ?? "Failed."); }
    finally { setBusy(false); }
  };

  if (loading) return <p className="p-3 text-xs text-slate-500">Loading…</p>;
  if (error) return <p className="p-3 text-xs text-rose-700">{error}</p>;

  const staged = data?.status === "STAGED";
  const approved = (data?.rows ?? []).filter((r: Dict) => r.decision === "APPROVE").length;

  return (
    <div className="border-t border-slate-200 p-3">
      {data?.source_url && (
        <p className="mb-2 text-[10px] text-slate-500">
          Batch source: <span className="font-mono">{data.source_url}</span> · {data.source_type}
        </p>
      )}
      <div className="max-h-96 overflow-auto rounded-lg ring-1 ring-slate-200">
        <table className="w-full text-left text-[11px]">
          <thead className="sticky top-0 bg-slate-50 text-[10px] uppercase tracking-wide text-slate-500">
            <tr><th className="p-1.5">#</th><th>Key</th><th>Action</th><th>Changes</th><th>Decision</th></tr>
          </thead>
          <tbody className="divide-y divide-slate-100">
            {(data?.rows ?? []).map((r: Dict) => (
              <tr key={r.id} className={r.action === "CONFLICT" ? "bg-amber-50/50" : ""}>
                <td className="p-1.5 text-slate-400">{r.line_number}</td>
                <td className="font-mono text-slate-700">{r.natural_key ?? "—"}</td>
                <td><span className={`rounded px-1.5 py-0.5 text-[10px] font-bold ${ACTION_TONE[r.action]}`}>{r.action}</span></td>
                <td className="py-1.5">
                  {r.errors?.length > 0 && (
                    <p className="text-rose-700">{r.errors.join("; ")}</p>
                  )}
                  {Object.entries(r.diff ?? {}).slice(0, 4).map(([field, c]: [string, any]) => (
                    <p key={field} className={c.conflict ? "text-amber-900" : "text-slate-600"}>
                      <span className="font-semibold">{field}</span>:{" "}
                      <span className="line-through opacity-60">{String(c.current ?? "—").slice(0, 28)}</span>
                      {" → "}
                      <span className="font-semibold">{String(c.incoming ?? "—").slice(0, 28)}</span>
                      {c.conflict && <span className="ml-1 font-bold">⚠ contradicts verified source</span>}
                    </p>
                  ))}
                  {Object.keys(r.diff ?? {}).length > 4 && (
                    <p className="text-slate-400">+{Object.keys(r.diff).length - 4} more fields</p>
                  )}
                  {r.message && <p className="text-emerald-700">{r.message}</p>}
                </td>
                <td>
                  {staged && !r.errors?.length ? (
                    <div className="flex gap-1">
                      <button type="button" disabled={busy} onClick={() => decide(r.id, "APPROVE")}
                        className={`rounded px-1.5 py-0.5 text-[10px] font-bold ${r.decision === "APPROVE"
                          ? "bg-emerald-600 text-white" : "bg-slate-100 text-slate-600 hover:bg-slate-200"}`}>
                        approve
                      </button>
                      <button type="button" disabled={busy} onClick={() => decide(r.id, "SKIP")}
                        className={`rounded px-1.5 py-0.5 text-[10px] font-bold ${r.decision === "SKIP"
                          ? "bg-slate-700 text-white" : "bg-slate-100 text-slate-600 hover:bg-slate-200"}`}>
                        skip
                      </button>
                    </div>
                  ) : (
                    <span className="text-[10px] text-slate-400">{r.applied ? "applied" : r.decision}</span>
                  )}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>

      <div className="mt-2 flex flex-wrap items-center gap-2">
        {staged && (
          <>
            <Btn small onClick={() => act("commit")} disabled={busy || approved === 0}>
              Commit {approved} approved row(s)
            </Btn>
            <Btn small tone="danger" onClick={() => act("discard")} disabled={busy}>Discard</Btn>
          </>
        )}
        {msg && <span className="text-[11px] font-semibold text-brand-800">{msg}</span>}
      </div>
    </div>
  );
}

/* ==================================================== verification queue */
const STATUS_TONE: Dict = {
  VERIFIED: "bg-emerald-100 text-emerald-800",
  NEEDS_REVIEW: "bg-amber-100 text-amber-900",
  CONFLICTING: "bg-rose-100 text-rose-800",
  OUTDATED: "bg-orange-100 text-orange-800",
  UNVERIFIED: "bg-slate-100 text-slate-600",
  WITHDRAWN: "bg-slate-200 text-slate-700",
  RETIRED: "bg-slate-200 text-slate-500",
};

const SCOPE_LABEL: Dict = {
  INSTITUTION: "institution",
  ADMISSIONS: "admissions",
  PROGRAMME: "programme",
  COHORT: "eligibility / condition",
};

const STATE_TONE: Dict = {
  VERIFIED: "bg-emerald-100 text-emerald-800",
  NEEDS_REVIEW: "bg-amber-100 text-amber-900",
  NO_REGISTER: "bg-slate-100 text-slate-600",
};

/** Days until a claim's review is due; negative means overdue. Null when no date is recorded. */
function daysUntil(iso: string | null | undefined): number | null {
  if (!iso) return null;
  const due = Date.parse(String(iso));
  if (Number.isNaN(due)) return null;
  return Math.round((due - Date.now()) / 86_400_000);
}

function FreshnessBadge({ due }: { due: string | null | undefined }) {
  const days = daysUntil(due);
  if (days === null) {
    return <span className="rounded bg-slate-100 px-1 py-0.5 text-[9px] font-bold text-slate-600">no review date</span>;
  }
  if (days < 0) {
    return (
      <span className="rounded bg-rose-100 px-1 py-0.5 text-[9px] font-bold text-rose-800">
        overdue {-days}d
      </span>
    );
  }
  if (days <= 30) {
    return (
      <span className="rounded bg-amber-100 px-1 py-0.5 text-[9px] font-bold text-amber-900">
        due in {days}d
      </span>
    );
  }
  return <span className="rounded bg-emerald-100 px-1 py-0.5 text-[9px] font-bold text-emerald-800">fresh</span>;
}

/**
 * The exact passage a reviewer is deciding on, kept inside the row (Campaign 77).
 *
 * A source URL alone asks a reviewer to trust that the page still says what it said when it was
 * captured. This shows the captured sentence, where on the page it sat, and the fingerprint of the
 * text - so an approval is visibly a decision about *these words*, and the fingerprint can be compared
 * with the claim's current capture. When nothing was captured the panel says so rather than implying
 * the value was read.
 */
function EvidenceDetail({ r }: { r: Dict }) {
  const excerpt = r.evidence_excerpt ? String(r.evidence_excerpt) : "";
  const hasAny = Boolean(
    excerpt || r.evidence_location || r.evidence_text_hash || r.evidence_scope || r.evidence_status,
  );
  if (!hasAny) {
    return (
      <p className="mt-1 max-w-[18rem] rounded bg-amber-50 px-1.5 py-1 text-[10px] leading-snug text-amber-900">
        No passage was captured for this claim. Read the source before approving — a URL is not a sentence.
      </p>
    );
  }
  return (
    <details className="mt-1 max-w-[20rem] rounded bg-slate-50 p-1.5 text-[10px] leading-snug text-slate-700">
      <summary className="cursor-pointer font-semibold text-slate-800">Evidence passage &amp; fingerprint</summary>
      {excerpt ? (
        <blockquote className="mt-1 border-l-2 border-brand-400 bg-white py-0.5 pl-2 italic text-slate-800">
          “{excerpt}”
        </blockquote>
      ) : (
        <p className="mt-1 text-rose-700">Passage not captured for this claim.</p>
      )}
      <dl className="mt-1 grid grid-cols-[auto_1fr] gap-x-2 gap-y-0.5">
        {r.evidence_location && (
          <>
            <dt className="text-slate-500">Heading trail</dt>
            <dd className="text-slate-700">{String(r.evidence_location)}</dd>
          </>
        )}
        {r.evidence_scope && (
          <>
            <dt className="text-slate-500">Section scope</dt>
            <dd className="text-slate-700">{String(r.evidence_scope)}</dd>
          </>
        )}
        {r.evidence_status && (
          <>
            <dt className="text-slate-500">Capture</dt>
            <dd className="text-slate-700">{String(r.evidence_status)}</dd>
          </>
        )}
        {r.evidence_text_hash && (
          <>
            <dt className="text-slate-500">Fingerprint</dt>
            <dd className="font-mono text-[9px] text-slate-600">{String(r.evidence_text_hash).slice(0, 16)}…</dd>
          </>
        )}
        {r.evidence_captured_at && (
          <>
            <dt className="text-slate-500">Captured</dt>
            <dd className="text-slate-700">{String(r.evidence_captured_at).slice(0, 10)}</dd>
          </>
        )}
      </dl>
    </details>
  );
}

function VerificationQueue() {
  const [filter, setFilter] = useState("");
  const path = `/verification/queue${filter ? `?status=${filter}` : ""}`;
  const { data, error, loading, reload } = useResource<Dict>(path);
  const [busy, setBusy] = useState(0);
  // The note is per row, because two decisions on two claims are two records with two reasons. It is
  // required for every non-approval: the API refuses "not approved" without one, and the reason is
  // what a later dispute examines (Campaign 28).
  const [notes, setNotes] = useState<Dict>({});
  const [problem, setProblem] = useState<{ id: number; text: string } | null>(null);
  // Every decision is a two-step action: choosing an action only *arms* it; the reviewer sees the
  // consequence and must confirm. A single stray click cannot record a verification decision.
  const [confirming, setConfirming] = useState<{ id: number; action: ReviewAction } | null>(null);

  const arm = (row: Dict, action: ReviewAction) => {
    setProblem(null);
    setConfirming({ id: Number(row.id), action });
  };

  const decide = async (row: Dict, action: ReviewAction) => {
    const plan = planDecision(
      Number(row.id), action, String(notes[row.id] ?? ""), String(row.status ?? ""),
    );
    if (!plan.ok) {
      setProblem({ id: Number(row.id), text: plan.reason });
      setConfirming(null);
      return;
    }
    setBusy(Number(row.id));
    setProblem(null);
    try {
      await adminFetch(plan.request.path, {
        method: "POST", body: JSON.stringify(plan.request.body),
      });
      setNotes((current) => ({ ...current, [row.id]: "" }));
      setConfirming(null);
      await reload();
    } catch (err) {
      setProblem({
        id: Number(row.id),
        text: err instanceof AuthError ? err.message : (err as Error)?.message ?? "The decision failed.",
      });
    } finally { setBusy(0); }
  };

  const readiness = data?.readiness;

  return (
    <Panel
      title="Verification queue"
      hint="Each row is one piece of evidence awaiting a person's decision. Approving marks this field as certified; a record becomes presentable only when every registered field is approved and nothing is pending. Choosing an action asks you to confirm it first."
      action={
        <select className="rounded-lg border border-slate-300 px-2 py-1 text-xs"
          value={filter} onChange={(e) => setFilter(e.target.value)}
          aria-label="Filter the queue by claim status">
          <option value="">All statuses</option>
          {Object.keys(STATUS_TONE).map((s) => <option key={s} value={s}>{s}</option>)}
        </select>
      }
    >
      {readiness && !readiness.can_decide && (
        <div role="status" aria-live="polite"
          className="mb-3 rounded-xl border border-amber-300 bg-amber-50 p-3 text-[11px] leading-relaxed text-amber-900">
          <p className="font-bold">You can inspect the queue, but a decision will not be accepted yet.</p>
          <p className="mt-1">{readiness.message}</p>
          <p className="mt-1 text-amber-800">
            Required: an account with the DATA_MANAGER role (or ADMIN), a unique unpublished password,
            and an enrolled authenticator app. The owner provisions the account; you enrol your own
            authenticator. Nothing here approves a claim on your behalf.
          </p>
        </div>
      )}
      {readiness && readiness.can_decide && (
        <div role="status" className="mb-3 rounded-xl border border-emerald-200 bg-emerald-50 p-2.5 text-[11px] text-emerald-900">
          Your account may decide claims. Every action below records your identity, the time and your reason.
        </div>
      )}

      {error && <p className="text-xs text-rose-700">{error}</p>}
      {loading && <p className="py-6 text-center text-xs text-slate-500">Loading…</p>}

      {data && (
        <>
          <div className="mb-3 flex flex-wrap gap-1.5">
            {Object.entries(data.counts ?? {}).map(([k, v]) => (
              <span key={k} className={`rounded px-2 py-0.5 text-[10px] font-bold ${STATUS_TONE[k] ?? "bg-slate-100"}`}>
                {k} {v as number}
              </span>
            ))}
            {Object.keys(data.counts ?? {}).length === 0 && (
              <span className="text-[11px] text-slate-500">
                Nothing in the queue — provenance records appear here as data is imported or edited.
              </span>
            )}
          </div>

          <div className="max-h-96 overflow-auto">
            <table className="w-full text-left text-[11px]">
              <caption className="sr-only">
                Verification claims awaiting a decision, with their institution, scope, evidence and source.
              </caption>
              <thead className="sticky top-0 bg-slate-50 text-[10px] uppercase tracking-wide text-slate-500">
                <tr>
                  <th scope="col" className="p-1.5">Record</th>
                  <th scope="col">Claim &amp; scope</th>
                  <th scope="col">Value</th>
                  <th scope="col">Evidence</th>
                  <th scope="col">Status</th>
                  <th scope="col"><span className="sr-only">Decision</span></th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-100">
                {(data.items ?? []).map((r: Dict) => (
                  <tr key={r.id} className="align-top">
                    <td className="p-1.5 text-slate-600">
                      <span className="block font-semibold text-slate-800">{r.entity_label ?? `${r.entity_type} #${r.entity_id}`}</span>
                      <span className="block text-[10px] text-slate-500">
                        {r.destination ?? r.entity_type} · {r.entity_type} #{r.entity_id}
                      </span>
                      {r.entity_state && (
                        <span className={`mt-1 inline-block rounded px-1 py-0.5 text-[9px] font-bold ${STATE_TONE[r.entity_state] ?? "bg-slate-100"}`}
                          title="Register-derived state of the whole record, not of this one claim">
                          record: {r.entity_state}
                        </span>
                      )}
                    </td>
                    <td className="text-slate-800">
                      <span className="block font-semibold">{r.field_name}</span>
                      <span className="block text-[10px] uppercase tracking-wide text-slate-500">
                        {SCOPE_LABEL[r.scope] ?? r.scope ?? "—"}
                      </span>
                    </td>
                    <td className="max-w-[16rem] break-words text-slate-700">{r.field_value}</td>
                    <td className="max-w-[16rem] text-slate-600">
                      {r.source_url
                        ? <a href={r.source_url} target="_blank" rel="noopener noreferrer nofollow"
                            className="break-all text-brand-800 hover:underline">{r.source_url}</a>
                        : <span className="text-rose-600">no source recorded</span>}
                      <span className="mt-0.5 block text-[10px] text-slate-500">{r.source_type}</span>
                      {r.retrieved_at && <span className="block text-[10px] text-slate-500">retrieved {String(r.retrieved_at).slice(0, 10)}</span>}
                      {r.verified_at && r.verified_by && (
                        <span className="block text-[10px] text-slate-500">verified {String(r.verified_at).slice(0, 10)} by {r.verified_by}</span>
                      )}
                      {r.conflict_with && (
                        <p className="text-[10px] text-rose-700">
                          was {String(r.conflict_with.previous_value).slice(0, 30)} (from {r.conflict_with.previous_source ?? "?"})
                        </p>
                      )}
                      <div className="mt-1 flex flex-wrap items-center gap-1">
                        <FreshnessBadge due={r.review_due_at} />
                        {r.evidence_scope && (
                          <span className="rounded bg-sky-100 px-1 py-0.5 text-[9px] font-bold text-sky-800">
                            scope: {String(r.evidence_scope)}
                          </span>
                        )}
                      </div>
                      <EvidenceDetail r={r} />
                    </td>
                    <td>
                      <span className={`rounded px-1.5 py-0.5 text-[10px] font-bold ${STATUS_TONE[r.status] ?? ""}`}>{r.status}</span>
                    </td>
                    <td className="min-w-[12rem]">
                      <textarea
                        className="mb-1 w-44 rounded border border-slate-300 px-1.5 py-1 text-[10px]"
                        rows={2}
                        placeholder="What did you check? (required unless approving)"
                        value={String(notes[r.id] ?? "")}
                        onChange={(e) => setNotes((n) => ({ ...n, [r.id]: e.target.value }))}
                        aria-label={`Decision note for claim ${r.id}`}
                      />
                      <div className="flex flex-wrap gap-1">
                        {availableActions(String(r.status ?? "")).map((action) => (
                          <button
                            key={action}
                            type="button"
                            disabled={busy === r.id || (readiness && !readiness.can_decide)}
                            title={consequenceText(action, String(r.status ?? ""))}
                            aria-label={`${action} claim ${r.id}`}
                            onClick={() => arm(r, action)}
                            className={
                              action === "VERIFIED"
                                ? "rounded bg-emerald-600 px-1.5 py-0.5 text-[10px] font-bold text-white hover:bg-emerald-500 disabled:bg-slate-300"
                                : action === "WITHDRAW" || action === "RETIRE"
                                  ? "rounded bg-rose-600 px-1.5 py-0.5 text-[10px] font-bold text-white hover:bg-rose-500 disabled:bg-slate-300"
                                  : "rounded bg-slate-200 px-1.5 py-0.5 text-[10px] font-bold text-slate-700 hover:bg-slate-300 disabled:text-slate-400"
                            }
                          >
                            {{
                              VERIFIED: "verify",
                              NEEDS_REVIEW: "send back",
                              OUTDATED: "outdated",
                              CONFLICTING: "conflicting",
                              WITHDRAW: "withdraw",
                              RETIRE: "retire as non-evidence",
                            }[action]}
                          </button>
                        ))}
                      </div>
                      {confirming?.id === Number(r.id) && (
                        <div role="alertdialog" aria-label={`Confirm ${confirming.action} for claim ${r.id}`}
                          className="mt-1 max-w-[16rem] rounded-lg border border-slate-300 bg-slate-50 p-2">
                          <p className="text-[10px] font-semibold text-slate-800">
                            Confirm {confirming.action.replace("_", " ").toLowerCase()} for claim {r.id}?
                          </p>
                          <p className="mt-0.5 text-[10px] leading-snug text-slate-600">
                            {consequenceText(confirming.action, String(r.status ?? ""))}
                          </p>
                          <p className="mt-0.5 text-[10px] text-rose-700">
                            This records your identity and the time as a real decision.
                          </p>
                          <div className="mt-1 flex gap-1">
                            <button type="button" disabled={busy === r.id}
                              onClick={() => decide(r, confirming.action)}
                              className="rounded bg-brand-900 px-1.5 py-0.5 text-[10px] font-bold text-white hover:bg-brand-800 disabled:bg-slate-300">
                              Confirm
                            </button>
                            <button type="button" onClick={() => setConfirming(null)}
                              className="rounded bg-white px-1.5 py-0.5 text-[10px] font-bold text-slate-700 ring-1 ring-slate-300 hover:bg-slate-100">
                              Cancel
                            </button>
                          </div>
                        </div>
                      )}
                      {problem?.id === Number(r.id) && (
                        <p className="mt-1 max-w-[16rem] text-[10px] leading-snug text-rose-700" role="alert">{problem.text}</p>
                      )}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </>
      )}
    </Panel>
  );
}

/* ================================================ pending catalogue changes */
const CLASS_TONE: Dict = {
  MATERIAL: "bg-amber-100 text-amber-900",
  SUSPICIOUS: "bg-rose-100 text-rose-800",
};

function ChangeQueue() {
  const { data, error, loading, reload } = useResource<Dict>("/verification/changes?status=PENDING");
  const [busy, setBusy] = useState(0);
  const [note, setNote] = useState<Dict>({});
  const [msg, setMsg] = useState("");

  const decide = async (id: number, status: "APPROVED" | "REJECTED") => {
    const reason = (note[id] ?? "").trim();
    if (status === "REJECTED" && !reason) {
      setMsg("A rejection needs a reason: say why the new value is not acceptable.");
      return;
    }
    setBusy(id);
    setMsg("");
    try {
      await adminFetch(`/verification/changes/${id}/decide`, {
        method: "POST", body: JSON.stringify({ status, note: reason }),
      });
      await reload();
    } catch (err) {
      setMsg(err instanceof Error ? err.message : "Could not record that decision.");
    } finally { setBusy(0); }
  };

  return (
    <Panel
      title="Pending catalogue changes"
      hint="A new value from a source, waiting for a decision. Approving records the evidence; it does not by itself mark the field verified."
    >
      {error && <p className="text-xs text-rose-700">{error}</p>}
      {loading && <p className="py-6 text-center text-xs text-slate-500">Loading…</p>}
      {msg && <p className="mb-2 text-xs font-semibold text-rose-700">{msg}</p>}
      {data && (
        (data.items ?? []).length === 0 ? (
          <p className="py-4 text-center text-[11px] text-slate-500">
            No changes are waiting. A change appears when an import proposes a different value.
          </p>
        ) : (
          <div className="max-h-96 overflow-auto">
            <table className="w-full text-left text-[11px]">
              <thead className="sticky top-0 bg-slate-50 text-[10px] uppercase tracking-wide text-slate-500">
                <tr><th className="p-1.5">Record</th><th>Field</th><th>Was</th><th>Now</th><th>Class</th><th>Source</th><th>Decision</th></tr>
              </thead>
              <tbody className="divide-y divide-slate-100">
                {(data.items ?? []).map((c: Dict) => (
                  <tr key={c.id}>
                    <td className="p-1.5 text-slate-600">{c.entity_type} #{c.entity_id}<span className="ml-1 text-[10px] text-slate-400">v{c.version}</span></td>
                    <td className="font-semibold text-slate-800">{c.field_name}</td>
                    <td className="max-w-[10rem] truncate text-slate-500">{c.previous_value ?? "—"}</td>
                    <td className="max-w-[10rem] truncate text-slate-900">{c.new_value ?? "—"}</td>
                    <td><span className={`rounded px-1.5 py-0.5 text-[10px] font-bold ${CLASS_TONE[c.classification] ?? "bg-slate-100"}`}>{c.classification}</span></td>
                    <td className="max-w-[14rem] truncate">
                      {c.source_url
                        ? <a href={c.source_url} target="_blank" rel="noopener noreferrer nofollow"
                            className="text-brand-800 hover:underline">{c.source_url}</a>
                        : <span className="text-rose-600">none</span>}
                    </td>
                    <td>
                      <div className="flex flex-col gap-1">
                        <input className="w-40 rounded border border-slate-300 px-1 py-0.5 text-[10px]"
                          placeholder="reason (required to reject)"
                          value={note[c.id] ?? ""}
                          onChange={(e) => setNote({ ...note, [c.id]: e.target.value })} />
                        <div className="flex gap-1">
                          <button type="button" disabled={busy === c.id} onClick={() => decide(c.id, "APPROVED")}
                            className="rounded bg-emerald-600 px-1.5 py-0.5 text-[10px] font-bold text-white hover:bg-emerald-500">
                            approve
                          </button>
                          <button type="button" disabled={busy === c.id} onClick={() => decide(c.id, "REJECTED")}
                            className="rounded bg-rose-600 px-1.5 py-0.5 text-[10px] font-bold text-white hover:bg-rose-500">
                            reject
                          </button>
                        </div>
                      </div>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )
      )}
    </Panel>
  );
}

/* ================================================== catalogue integrity */
function IntegrityPanel() {
  const { data, error, loading } = useResource<Dict>("/catalogue/integrity");

  return (
    <Panel
      title="Catalogue integrity"
      hint="Structural problems only. Passing every check does not make a figure official — that still needs a source and a reviewer."
    >
      {error && <p className="text-xs text-rose-700">{error}</p>}
      {loading && <p className="py-6 text-center text-xs text-slate-500">Checking…</p>}
      {data && (
        <>
          <div className="mb-3 flex flex-wrap gap-1.5">
            <span className="rounded bg-slate-900 px-2 py-0.5 text-[10px] font-bold text-white">
              {data.total_findings} finding(s)
            </span>
            <span className="rounded bg-rose-100 px-2 py-0.5 text-[10px] font-bold text-rose-800">
              {data.critical_or_high} high
            </span>
            {Object.entries(data.counts ?? {}).filter(([, v]) => (v as number) > 0).map(([k, v]) => (
              <span key={k} className="rounded bg-slate-100 px-2 py-0.5 text-[10px] font-bold text-slate-700">
                {k} {v as number}
              </span>
            ))}
          </div>
          {(data.truncated ?? []).length > 0 && (
            <p className="mb-2 text-[10px] text-amber-800">
              Bounded sample: {(data.truncated ?? []).join("; ")}
            </p>
          )}
          <div className="max-h-72 overflow-auto">
            <table className="w-full text-left text-[11px]">
              <thead className="sticky top-0 bg-slate-50 text-[10px] uppercase tracking-wide text-slate-500">
                <tr><th className="p-1.5">Severity</th><th>Category</th><th>Record</th><th>Detail</th></tr>
              </thead>
              <tbody className="divide-y divide-slate-100">
                {(data.findings ?? []).slice(0, 60).map((f: Dict, i: number) => (
                  <tr key={`${f.category}-${f.entity_type}-${f.entity_id}-${i}`}>
                    <td className="p-1.5">
                      <span className={`rounded px-1.5 py-0.5 text-[10px] font-bold ${
                        f.severity === "HIGH" || f.severity === "CRITICAL" ? "bg-rose-100 text-rose-800"
                          : f.severity === "MEDIUM" ? "bg-amber-100 text-amber-900"
                            : "bg-slate-100 text-slate-600"}`}>{f.severity}</span>
                    </td>
                    <td className="font-semibold text-slate-800">{f.category}</td>
                    <td className="text-slate-600">{f.entity_type} #{f.entity_id ?? "—"}</td>
                    <td className="max-w-[24rem] truncate text-slate-700">{f.detail}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </>
      )}
    </Panel>
  );
}
