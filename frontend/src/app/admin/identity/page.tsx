"use client";

/**
 * User identity & email (Campaign 40).
 *
 * An account's email is a login identifier, so it is replaced only through a verified change: an
 * administrator proposes a new address, the *new* mailbox receives a single-use token, and the
 * current email stays authoritative until that token is confirmed. This screen inventories accounts
 * by identity state and drives the individual propose / cancel steps. It never shows a token, and
 * there is deliberately no bulk replacement — every change is one account, verified.
 */

import { useCallback, useEffect, useState } from "react";
import { adminFetch } from "@/lib/admin";

type Dict = Record<string, any>;

const STATUS_LABEL: Record<string, string> = {
  verified: "Verified",
  pending_verification: "Pending verification",
  unverified: "Unverified",
};

function StatusBadge({ status }: { status: string }) {
  const tone =
    status === "verified"
      ? "bg-emerald-50 text-emerald-700 ring-emerald-200"
      : status === "pending_verification"
        ? "bg-amber-50 text-amber-800 ring-amber-200"
        : "bg-slate-100 text-slate-600 ring-slate-200";
  return (
    <span className={`rounded-full px-2 py-0.5 text-[11px] font-semibold ring-1 ${tone}`}>
      {STATUS_LABEL[status] ?? status}
    </span>
  );
}

export default function IdentityPage() {
  const [data, setData] = useState<Dict | null>(null);
  const [error, setError] = useState("");
  const [onlyAttention, setOnlyAttention] = useState(false);
  const [role, setRole] = useState("");
  const [status, setStatus] = useState("");

  const load = useCallback(async () => {
    setError("");
    try {
      const sp = new URLSearchParams();
      if (onlyAttention) sp.set("needs_attention", "true");
      if (role) sp.set("role", role);
      if (status) sp.set("status", status);
      setData(await adminFetch<Dict>(`/identity/accounts?${sp.toString()}`));
    } catch (e: any) {
      setError(e?.message ?? "Could not load accounts.");
    }
  }, [onlyAttention, role, status]);

  useEffect(() => { load(); }, [load]);

  return (
    <div className="mx-auto max-w-5xl p-4 sm:p-6">
      <header className="mb-4">
        <h1 className="text-xl font-bold text-slate-900">User identity &amp; email</h1>
        <p className="mt-1 max-w-2xl text-sm text-slate-600">
          Replacing an account&apos;s email is a verified identity change. You propose the new address;
          the current email stays in place until the new mailbox confirms a single-use link. Role,
          password, MFA and account status are never changed by an email change. There is no bulk
          replace — each account is handled individually.
        </p>
      </header>

      {data && (
        <div className="mb-4 flex flex-wrap gap-3 text-sm">
          <span className="rounded-lg bg-slate-100 px-3 py-1.5">Accounts: <b>{data.counts.total}</b></span>
          <span className="rounded-lg bg-amber-50 px-3 py-1.5 text-amber-800">Needs attention: <b>{data.counts.needs_attention}</b></span>
          <span className="rounded-lg bg-slate-100 px-3 py-1.5">Pending: <b>{data.counts.pending}</b></span>
          <span className="rounded-lg bg-slate-100 px-3 py-1.5">Unverified: <b>{data.counts.unverified}</b></span>
        </div>
      )}

      <div className="mb-4 flex flex-wrap items-center gap-2 text-sm">
        <label className="flex items-center gap-1.5">
          <input type="checkbox" checked={onlyAttention} onChange={(e) => setOnlyAttention(e.target.checked)} />
          Needs attention only
        </label>
        <select value={role} onChange={(e) => setRole(e.target.value)} className="rounded-lg border border-slate-300 px-2 py-1.5">
          <option value="">All roles</option>
          {["ADMIN", "DATA_MANAGER", "SENIOR_COUNSELOR", "COUNSELOR", "APPLICATION_OFFICER", "STUDENT"].map((r) => (
            <option key={r} value={r}>{r}</option>
          ))}
        </select>
        <select value={status} onChange={(e) => setStatus(e.target.value)} className="rounded-lg border border-slate-300 px-2 py-1.5">
          <option value="">Any status</option>
          <option value="active">Active</option>
          <option value="inactive">Inactive</option>
        </select>
        <button type="button" onClick={load} className="rounded-lg border border-slate-300 px-3 py-1.5 font-semibold">Refresh</button>
      </div>

      {error && <p className="mb-4 rounded-lg bg-rose-50 p-3 text-sm text-rose-800 ring-1 ring-rose-200">{error}</p>}

      <div className="space-y-3">
        {(data?.items ?? []).map((u: Dict) => <AccountRow key={u.id} row={u} onChanged={load} />)}
        {data && data.items.length === 0 && <p className="text-sm text-slate-500">No accounts match.</p>}
      </div>
    </div>
  );
}

function AccountRow({ row, onChanged }: { row: Dict; onChanged: () => void }) {
  const [proposed, setProposed] = useState("");
  const [busy, setBusy] = useState(false);
  const [msg, setMsg] = useState("");
  const [err, setErr] = useState("");

  const propose = async () => {
    if (!proposed.trim()) return;
    if (!window.confirm(`Propose changing account #${row.id} (${row.email}) to ${proposed.trim()}?\n\n` +
      "The current email stays in place until the new address confirms the verification link.")) return;
    setBusy(true); setErr(""); setMsg("");
    try {
      const res = await adminFetch<Dict>(`/identity/users/${row.id}/email-change`, {
        method: "POST", body: JSON.stringify({ email: proposed.trim() }),
      });
      setMsg(res.verification_sent
        ? `Verification email sent to ${res.pending_email}. Awaiting confirmation.`
        : `Pending ${res.pending_email}, but email delivery is not configured — no verification email was sent.`);
      setProposed("");
      onChanged();
    } catch (e: any) {
      setErr(e?.message ?? "Could not propose the change.");
    } finally {
      setBusy(false);
    }
  };

  const cancel = async () => {
    if (!window.confirm(`Cancel the pending email change for account #${row.id}?`)) return;
    setBusy(true); setErr(""); setMsg("");
    try {
      await adminFetch(`/identity/users/${row.id}/email-change`, { method: "DELETE" });
      setMsg("Pending change cancelled.");
      onChanged();
    } catch (e: any) {
      setErr(e?.message ?? "Could not cancel.");
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="rounded-xl border border-slate-200 bg-white p-4">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div>
          <div className="flex items-center gap-2">
            <span className="font-semibold text-slate-900">#{row.id} {row.email}</span>
            <StatusBadge status={row.identity_status} />
          </div>
          <div className="mt-1 text-xs text-slate-500">
            {row.role} · {row.is_active ? "active" : "inactive"} · MFA {row.mfa_enrolled ? "enrolled" : "not enrolled"}
            {row.email_verified_at ? ` · verified ${row.email_verified_at.slice(0, 10)}` : ""}
          </div>
        </div>
      </div>

      {row.pending_email && (
        <div className="mt-3 rounded-lg bg-amber-50 p-3 text-sm text-amber-900 ring-1 ring-amber-200">
          <div>Pending change to <b>{row.pending_email}</b>{row.pending_email_expires_at ? ` (expires ${row.pending_email_expires_at.slice(0, 10)})` : ""}.</div>
          <button type="button" onClick={cancel} disabled={busy}
            className="mt-2 rounded-lg border border-amber-300 bg-white px-3 py-1 text-xs font-semibold text-amber-900 disabled:opacity-60">
            Cancel pending change
          </button>
        </div>
      )}

      <div className="mt-3 flex flex-wrap items-center gap-2">
        <input
          type="email"
          value={proposed}
          onChange={(e) => setProposed(e.target.value)}
          placeholder="new.address@example.com"
          className="min-w-0 flex-1 rounded-lg border border-slate-300 px-3 py-1.5 text-sm outline-none focus:border-brand-600"
        />
        <button type="button" onClick={propose} disabled={busy || !proposed.trim()}
          className="rounded-lg bg-brand-800 px-4 py-1.5 text-sm font-bold text-white disabled:opacity-60">
          {busy ? "Working…" : "Propose change"}
        </button>
      </div>

      {msg && <p className="mt-2 text-xs text-emerald-700">{msg}</p>}
      {err && <p className="mt-2 text-xs text-rose-700">{err}</p>}
    </div>
  );
}
