"use client";

/**
 * Public email-change confirmation page (Campaign 40/43).
 *
 * The verification email sent to a proposed new address links here with `?token=...`. This page is not
 * an admin surface: the token *is* the proof of mailbox ownership, so it is confirmed without a session.
 * It reports the server's real result and never assumes success.
 */
import { Suspense, useCallback, useEffect, useRef, useState } from "react";
import { useSearchParams } from "next/navigation";

type State = "confirming" | "ok" | "error" | "missing";

function VerifyEmailInner() {
  const params = useSearchParams();
  const token = (params.get("token") || "").trim();
  const [state, setState] = useState<State>("confirming");
  const [message, setMessage] = useState<string>("");
  // The confirmation token is single-use. Guard so the POST fires exactly once even if the effect
  // runs twice (React StrictMode, a re-render): a second POST would consume-nothing-and-400 and
  // could turn a success into a confusing error afterwards.
  const fired = useRef(false);

  const confirm = useCallback(async (value: string) => {
    try {
      const res = await fetch("/api/v1/auth/email-change/confirm", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ token: value }),
        // The token must not leak as a Referer to any third party, and the answer must not be cached.
        referrerPolicy: "no-referrer",
        cache: "no-store",
      });
      let body: { detail?: string; email?: string; message?: string } = {};
      try {
        body = await res.json();
      } catch {
        body = {};
      }
      if (res.ok) {
        setState("ok");
        setMessage(
          body.email
            ? `This address (${body.email}) is now the sign-in email for the account.`
            : "Your new sign-in email is now confirmed.",
        );
      } else {
        setState("error");
        setMessage(
          typeof body.detail === "string"
            ? body.detail
            : "This verification link is not valid or has expired.",
        );
      }
    } catch {
      setState("error");
      setMessage("We could not reach Scholara. Please try the link again in a moment.");
    }
  }, []);

  useEffect(() => {
    if (!token) {
      setState("missing");
      return;
    }
    if (fired.current) return;
    fired.current = true;
    // Drop the token from the address bar so it is not kept in browser history nor sent as a
    // Referer to any resource the page loads later.
    try {
      if (typeof window !== "undefined") {
        window.history.replaceState(null, "", "/verify-email");
      }
    } catch {
      /* history is best-effort */
    }
    void confirm(token);
  }, [token, confirm]);

  return (
    <main className="mx-auto flex min-h-[70vh] max-w-lg flex-col justify-center px-6 py-16">
      <h1 className="text-2xl font-semibold tracking-tight">Confirm your new sign-in email</h1>

      {state === "confirming" && (
        <p className="mt-3 text-neutral-600">Confirming your new email address…</p>
      )}

      {state === "ok" && (
        <div className="mt-4 rounded-lg border border-green-200 bg-green-50 p-4 text-green-800">
          <p className="font-medium">Email confirmed</p>
          <p className="mt-1 text-sm">{message}</p>
          <p className="mt-1 text-sm">
            You can now sign in with this address. Your role, password and security settings are
            unchanged.
          </p>
        </div>
      )}

      {state === "error" && (
        <div className="mt-4 rounded-lg border border-red-200 bg-red-50 p-4 text-red-800">
          <p className="font-medium">Confirmation failed</p>
          <p className="mt-1 text-sm">{message}</p>
          <p className="mt-1 text-sm">
            The link may have expired or already been used. Ask a Scholara administrator to send a new
            one.
          </p>
        </div>
      )}

      {state === "missing" && (
        <div className="mt-4 rounded-lg border border-neutral-200 bg-neutral-50 p-4 text-neutral-700">
          <p className="font-medium">No verification token</p>
          <p className="mt-1 text-sm">
            Open the confirmation link from your email again; it should include a token.
          </p>
        </div>
      )}
    </main>
  );
}

export default function VerifyEmailPage() {
  return (
    <Suspense
      fallback={
        <main className="mx-auto flex min-h-[70vh] max-w-lg flex-col justify-center px-6 py-16">
          <p className="text-neutral-600">Loading…</p>
        </main>
      }
    >
      <VerifyEmailInner />
    </Suspense>
  );
}
