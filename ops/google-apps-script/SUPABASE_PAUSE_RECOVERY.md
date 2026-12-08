# Supabase Free-plan pause — detection and recovery runbook

Scholara runs on a **Supabase Free** project. Supabase pauses Free projects that receive too little
**real database activity over a 7-day window**. A paused project keeps all of its data and settings,
but every request fails until an owner resumes it from the dashboard.

Source: <https://supabase.com/docs/guides/platform/free-project-pausing>

## What we do not claim

- We do **not** claim the Google Apps Script scheduler guarantees the project never pauses. Supabase
  states that a few real requests per day *usually* keep a project active, but explicitly does not
  guarantee it.
- We do **not** run an empty "ping" to fake activity. The scheduler drives genuine maintenance jobs
  (source-link checks, admissions-source monitoring, index consistency). When there is real work, it
  runs; when there is none, the run records that and generates no artificial load.
- We never create a replacement database, never change `DATABASE_URL`, and never attempt destructive
  recovery. Resuming a paused Free project is an owner action in the Supabase dashboard.

## Detection

The external scheduler distinguishes failure types rather than reporting "server down":

| Category | Detected when |
| --- | --- |
| `SUPABASE_PAUSED` | `/api/health/ready` returns `503` with `checks.database.ok == false` |
| `DATABASE_UNAVAILABLE` | The signed run's database access fails but readiness was OK |
| `BACKEND_UNREACHABLE` | Three bounded wake attempts all failed |
| `JOB_FAILED` | The endpoint returned `200` with `status: FAILED` |

Readiness (`GET /api/health/ready`) is the primary signal. It reports per-dependency health
(`database`, `redis`, `schema`, ...) and returns `503` when any required dependency is down, so a
paused database shows up as `database.ok == false` rather than a generic outage.

## Owner recovery steps (after a pause)

1. Open <https://supabase.com/dashboard>, select the organization and the paused **Scholara** project.
2. Click **Resume project** and confirm. The project returns with its data and configuration intact
   (there is a ~1-year restore window).
3. Wait for the project status to read **Active**.
4. Verify readiness from your machine:

   ```bash
   curl -fsS https://scholara-cfch.onrender.com/api/health/ready
   ```

   Expect `"ready": true`. If `checks.schema` fails, the deployed migration head is behind; see the
   deployment notes — do **not** hand-edit schema.
5. Confirm the migration head is the current release candidate, then re-run the scheduler once:
   in Google Apps Script run `manualTest`, or simply wait for the next trigger.
6. Reconcile missed work. The maintenance jobs are **idempotent** and resumable:
   - `check_source_links` re-checks due links only;
   - `monitor_admissions_sources` resumes from its stored cursor and lease;
   - `reindex_knowledge` rebuilds the index from current data.

   Nothing needs to be "replayed by hand". A job that missed its window simply runs on the next pass.
7. Confirm the automation history in Admin → Operations shows a fresh `OK` run.

## What not to do

- Do **not** change `DATABASE_URL` to a new project. That orphans the data.
- Do **not** run migrations against production to "fix" a pause — a pause is not a schema problem.
- Do **not** delete and recreate the project. You have a year to resume it.

## Prevention

- Keep the two scheduled runs per day active (they generate genuine database activity doing real work).
- If uninterrupted availability matters, the durable fix is a paid Supabase plan, which is out of
  scope for a zero-cost deployment. This runbook exists so a pause is a known, recoverable event
  rather than an outage with an unexplained cause.
