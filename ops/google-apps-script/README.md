# Scholara operations scheduler — Google Apps Script

An external, no-extra-cost clock for Scholara's maintenance jobs. It runs on Google's servers, wakes
the Render backend if it has slept, asks it to run the maintenance jobs that are due over an
authenticated endpoint, and alerts the owner by email if anything fails.

It is **genuine operational work** — source-link validation, admissions-source monitoring, index
consistency, job-queue health — driven on a schedule. It is **not** an empty heartbeat, and it makes
no promise about Supabase Free uptime (see [`SUPABASE_PAUSE_RECOVERY.md`](SUPABASE_PAUSE_RECOVERY.md)).

---

## What it calls

`POST https://scholara-cfch.onrender.com/internal/automation/google-run`

with three headers and a JSON body, all signed:

| Header | Meaning |
| --- | --- |
| `X-Scholara-Timestamp` | Unix seconds; refused if more than 5 minutes from server time |
| `X-Scholara-Request-Id` | A UUID for this run; also the idempotency key |
| `X-Scholara-Signature` | hex HMAC-SHA256 of `"{timestamp}.{requestId}.{body}"` |

The signature secret is shared between this script and the backend. It is stored **only** in Script
Properties here and in the backend's environment there. It is never written to this file, the repo,
a log line or an email.

The backend only runs an allowlist of maintenance tasks (`app/services/automation.py: SAFE_TASKS`).
None of them can approve evidence or edit a reviewer's decision.

---

## Setup (owner, one time)

You need a Google account and about ten minutes. Nothing here costs money.

1. **Open Google Apps Script.** Go to <https://script.google.com> and click **New project**.
2. **Name it.** Click "Untitled project" and rename it `Scholara Ops`.
3. **Replace the code.** Delete the sample `myFunction` and paste the entire contents of
   [`Code.gs`](Code.gs).
4. **Replace the manifest.** In the left rail click the gear **Project Settings**, tick
   *"Show `appsscript.json` manifest file in editor"*. Go back to the editor, open `appsscript.json`,
   and replace its contents with [`appsscript.json`](appsscript.json).
5. **Configure Script Properties.** Project Settings → **Script Properties** → *Add script property*,
   three times:

   | Property | Value |
   | --- | --- |
   | `SCHOLARA_BASE_URL` | `https://scholara-cfch.onrender.com` |
   | `SCHOLARA_AUTOMATION_SECRET` | the HMAC secret you generated for the backend (see below) |
   | `OWNER_EMAIL` | the address that should receive alerts |

   **Generating the shared secret** (do this once, on your own machine, and never paste it into a chat):

   ```bash
   python -c "import secrets; print(secrets.token_hex(32))"
   ```

   Put that value in **both** places: Render's environment variable `AUTOMATION_HMAC_SECRET`
   (Render dashboard → your service → Environment), and the `SCHOLARA_AUTOMATION_SECRET` Script
   Property above. They must match exactly or the backend will refuse every request.

6. **Authorise the script.** In the editor, choose the function `manualTest` and click **Run**. Google
   shows a permissions screen: *Review permissions* → choose your account → *Advanced* →
   *Go to Scholara Ops (unsafe)* → *Allow*. (The "unsafe" wording is normal for personal scripts that
   you wrote yourself.)
7. **Read the manual test result.** The **Execution log** should show `"status": "OK"` and the tasks
   that ran. If it shows a failure, jump to *Troubleshooting* below.

## Installing the triggers (owner)

After the manual test succeeds:

1. In the editor, choose the function `installTriggers` and click **Run** once.
2. The log prints `Installed 2 triggers (12-hourly run + weekly report).`
3. Open the left rail **Triggers** (clock icon) to confirm two time-driven triggers exist:
   - `scheduledRun` — every 12 hours
   - `weeklyReport` — Sundays at 06:00

Apps Script does not guarantee an exact minute; a late run is still a run, and the jobs are
idempotent, so a delayed trigger loses nothing.

**The triggers are not active until you have run `installTriggers` yourself.** This repository only
ships the code; the agent cannot authorise or install triggers on your Google account.

## Testing

| What you want to check | How |
| --- | --- |
| Manual run works | Run `manualTest` from the editor; check the Execution log |
| Signature accepted | The manual run returns `status: OK` (a `403 BAD_SIGNATURE` means the two secrets differ) |
| Triggers installed | The **Triggers** page lists two entries |
| Alerts work | Temporarily set a wrong secret, run `manualTest`, confirm the email arrives, then fix it |
| Backend recorded the run | Admin → Operations shows the run in the automation history |

## Troubleshooting

| Symptom | Meaning | Fix |
| --- | --- | --- |
| `403` / `BAD_SIGNATURE` | The two secrets differ | Re-enter `SCHOLARA_AUTOMATION_SECRET`; it must equal Render's `AUTOMATION_HMAC_SECRET` |
| `403` / `STALE_TIMESTAMP` | Server and script clocks disagree by > 5 min | Rare; re-run. If persistent, check the system clock of the account running the trigger |
| `503` / `SECRET_MISSING` | The backend has no `AUTOMATION_HMAC_SECRET` set | Add it in Render → Environment and redeploy |
| `BACKEND_UNREACHABLE` | Render did not answer after 3 wake attempts | The service may be suspended; open the Render dashboard |
| `SUPABASE_PAUSED` | Readiness shows the database is down | See `SUPABASE_PAUSE_RECOVERY.md` — resume the project in the Supabase dashboard |
| `JOB_FAILED` | The backend ran but a maintenance job errored | Open Admin → Operations for the failing job and its category |
| No email arrives | `MailApp` daily quota or missing `OWNER_EMAIL` | Set `OWNER_EMAIL`; consumer accounts can send 100 emails/day |

## Pausing or removing

- To stop operations: run `removeTriggers` once. The code stays; nothing runs.
- To delete: remove the triggers, then delete the Apps Script project. Nothing external depends on it.

## Quotas (current Google limits)

Consumer (gmail.com) accounts: 90 minutes of trigger runtime per day, 6 minutes maximum per execution,
20 triggers, 100 email recipients per day. A run does at most three ~60s wake attempts plus one
≤120s signed call, so two runs a day plus a weekly report sits far inside these limits. Workspace
accounts have higher limits. See <https://developers.google.com/apps-script/guides/services/quotas>.

No Google Cloud billing is required, and none is used.
