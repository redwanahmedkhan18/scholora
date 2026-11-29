/**
 * Build-time API resilience: bounded concurrency, bounded attempts, bounded waits.
 *
 * The failure these tests pin is real and reproduced. On 2026-11-29 the production build died
 * generating `/faculties/university-of-bedfordshire-faculty-of-computer-science` with
 * `API returned 502 for /faculties/...`. The backend was healthy but saturated: a single
 * catalogue request costs ~37 SQL round trips against a remote pooled database (measured), so a
 * faculty page takes ~8 s warm; twelve concurrent requests reproduced the failure exactly
 * (three `503`s at 32.8 s), while one request alone returned `200`.
 *
 * So the client must (a) not queue deeper than the backend can drain, (b) not hold a slot on a
 * stalled request, and (c) wait longer than one gateway cycle before retrying - while still
 * failing loudly when the data genuinely is not there.
 */
import test from "node:test";
import assert from "node:assert/strict";
import { createRequire } from "node:module";
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { dirname, join } from "node:path";

const here = dirname(fileURLToPath(import.meta.url));
const frontend = join(here, "..");
const require = createRequire(import.meta.url);

type RetryInfo = { attempt: number; status?: number; reason: string; delayMs: number };
type Resilience = {
  TRANSIENT_STATUS: ReadonlyArray<number>;
  DEFAULT_DELAYS_MS: ReadonlyArray<number>;
  RETRY_AFTER_CAP_MS: number;
  createLimiter: (max: number) => <T>(task: () => Promise<T>) => Promise<T>;
  fetchWithRetry: (options: {
    url: string;
    init?: RequestInit;
    fetchImpl?: unknown;
    timeoutMs?: number;
    delaysMs?: number[];
    onRetry?: (info: RetryInfo) => void;
    sleep?: (ms: number) => Promise<void>;
    random?: () => number;
  }) => Promise<Response>;
  parseRetryAfter: (value: string | null, now?: number) => number | null;
};

const { TRANSIENT_STATUS, DEFAULT_DELAYS_MS, RETRY_AFTER_CAP_MS, createLimiter, fetchWithRetry,
  parseRetryAfter } = require(join(frontend, "config", "resilience.js")) as Resilience;

/** A minimal Response stand-in: the client only reads status, headers and body.cancel(). */
function reply(status: number, body: Record<string, unknown> = { ok: true }, headers: Record<string, string> = {}) {
  return {
    status,
    ok: status >= 200 && status < 300,
    headers: { get: (name: string) => headers[name.toLowerCase()] ?? null },
    body: { cancel: async () => undefined },
    json: async () => body,
    text: async () => JSON.stringify(body),
  } as unknown as Response;
}

/** Records the waits a retry policy asked for, without actually waiting. */
function fakeClock() {
  const waits: number[] = [];
  return { waits, sleep: async (ms: number) => { waits.push(ms); } };
}

// ---------------------------------------------------------------- the production failure

test("a 502 from the gateway is retried and the page still renders", async () => {
  // Exactly the observed failure: the first attempt hits the saturated gateway.
  const statuses = [502, 200];
  const calls: string[] = [];
  const clock = fakeClock();
  const res = await fetchWithRetry({
    url: "https://api.example/api/v1/faculties/x",
    fetchImpl: async () => { calls.push("attempt"); return reply(statuses.shift()!); },
    sleep: clock.sleep,
    onRetry: () => undefined,
  });
  assert.equal(res.status, 200, "the successful retry must be handed back, not the 502");
  assert.equal(calls.length, 2);
  assert.equal(clock.waits.length, 1);
});

test("the wait between attempts outlasts one gateway drain cycle", () => {
  // The gateway answers 502/503 after ~32 s of queueing; retrying in 1.5 s (the old policy)
  // simply re-entered the same queue. Total budget must exceed one cycle.
  const budget = DEFAULT_DELAYS_MS.reduce((a, b) => a + b, 0) + DEFAULT_DELAYS_MS.length * 60_000;
  assert.ok(DEFAULT_DELAYS_MS[0] >= 2_000, "first wait is too short to let the backend drain");
  assert.ok(budget > 32_000, `retry budget ${budget}ms is shorter than the ~32s gateway timeout`);
});

test("every transient gateway status is retried", async () => {
  for (const status of TRANSIENT_STATUS) {
    let attempts = 0;
    const res = await fetchWithRetry({
      url: "https://api.example/x",
      fetchImpl: async () => { attempts += 1; return reply(attempts === 1 ? status : 200); },
      sleep: async () => undefined,
    });
    assert.equal(res.status, 200, `${status} was not retried`);
    assert.equal(attempts, 2);
  }
});

test("a timeout is treated as transient, not as a result", async () => {
  let attempts = 0;
  const res = await fetchWithRetry({
    url: "https://api.example/x",
    fetchImpl: async () => {
      attempts += 1;
      if (attempts === 1) {
        const err = new Error("The operation timed out");
        err.name = "TimeoutError";
        throw err;
      }
      return reply(200);
    },
    sleep: async () => undefined,
  });
  assert.equal(res.status, 200);
  assert.equal(attempts, 2);
});

// ------------------------------------------------------- failure stays a failure (no masking)

test("a persistent 502 surfaces as a 502, never as success or empty content", async () => {
  const res = await fetchWithRetry({
    url: "https://api.example/x",
    fetchImpl: async () => reply(502),
    sleep: async () => undefined,
    delaysMs: [1, 1],
  });
  assert.equal(res.status, 502, "the real status must reach the caller so the build fails");
  assert.equal(res.ok, false);
});

test("a persistent transport failure throws instead of returning a response", async () => {
  await assert.rejects(
    () => fetchWithRetry({
      url: "https://api.example/x",
      fetchImpl: async () => { throw new TypeError("fetch failed"); },
      sleep: async () => undefined,
      delaysMs: [1],
    }),
    /fetch failed/,
  );
});

test("a clean 404 is never retried and never delayed", async () => {
  const clock = fakeClock();
  let attempts = 0;
  const res = await fetchWithRetry({
    url: "https://api.example/x",
    fetchImpl: async () => { attempts += 1; return reply(404, { detail: "Not Found" }); },
    sleep: clock.sleep,
  });
  assert.equal(res.status, 404);
  assert.equal(attempts, 1, "a missing record must not be retried");
  assert.equal(clock.waits.length, 0);
});

test("an application error is not retried either", async () => {
  for (const status of [400, 401, 403, 429, 500]) {
    let attempts = 0;
    const res = await fetchWithRetry({
      url: "https://api.example/x",
      fetchImpl: async () => { attempts += 1; return reply(status); },
      sleep: async () => undefined,
    });
    assert.equal(res.status, status);
    assert.equal(attempts, 1, `${status} was retried but repeating it cannot help`);
  }
});

// ------------------------------------------------------------------- bounded concurrency

test("the limiter never exceeds its cap and still runs every task", async () => {
  const limit = createLimiter(3);
  let inFlight = 0;
  let peak = 0;
  const order: number[] = [];
  await Promise.all(
    Array.from({ length: 20 }, (_, i) =>
      limit(async () => {
        inFlight += 1;
        peak = Math.max(peak, inFlight);
        order.push(i);
        await new Promise((r) => setTimeout(r, 2));
        inFlight -= 1;
      })),
  );
  assert.equal(peak, 3, `peak concurrency ${peak} exceeded the cap`);
  assert.equal(order.length, 20, "every queued task must run");
});

test("the limiter releases its slot when a task rejects", async () => {
  const limit = createLimiter(1);
  await assert.rejects(() => limit(async () => { throw new Error("boom"); }), /boom/);
  // A leaked slot would hang this second task forever.
  assert.equal(await limit(async () => 42), 42);
});

test("a cap below one is coerced to one, so a bad env value cannot freeze the build", async () => {
  const limit = createLimiter(0);
  assert.equal(await limit(async () => "ran"), "ran");
});

// ----------------------------------------------------------------------- Retry-After

test("Retry-After is honoured but never trusted beyond the cap", () => {
  assert.equal(parseRetryAfter("3"), 3_000);
  assert.equal(parseRetryAfter("3600"), RETRY_AFTER_CAP_MS, "an absurd Retry-After must be capped");
  assert.equal(parseRetryAfter("0"), 0);
  assert.equal(parseRetryAfter(null), null);
  assert.equal(parseRetryAfter("not-a-number"), null);
  const now = Date.parse("2026-11-29T12:00:00Z");
  assert.equal(parseRetryAfter("Sun, 29 Nov 2026 12:00:05 GMT", now), 5_000);
  assert.equal(parseRetryAfter("Sun, 29 Nov 2026 11:00:00 GMT", now), null, "a past date is no delay");
});

test("a stated Retry-After replaces the default backoff", async () => {
  const clock = fakeClock();
  await fetchWithRetry({
    url: "https://api.example/x",
    fetchImpl: async () => reply(503, {}, { "retry-after": "7" }),
    sleep: clock.sleep,
    delaysMs: [5],
  });
  assert.deepEqual(clock.waits, [7_000]);
});

// --------------------------------------------------------------- per-attempt time budget

test("each attempt carries an abort timeout", async () => {
  let seen: RequestInit | undefined;
  await fetchWithRetry({
    url: "https://api.example/x",
    init: { headers: { Accept: "application/json" } },
    fetchImpl: async (_url: string, init: RequestInit) => { seen = init; return reply(200); },
    timeoutMs: 1_234,
    sleep: async () => undefined,
  });
  assert.ok(seen?.signal instanceof AbortSignal, "a stalled request must be abortable");
  assert.deepEqual(seen?.headers, { Accept: "application/json" }, "request options are preserved");
});

test("a zero timeout leaves the request untouched", async () => {
  let seen: RequestInit | undefined;
  await fetchWithRetry({
    url: "https://api.example/x",
    fetchImpl: async (_url: string, init: RequestInit) => { seen = init; return reply(200); },
    timeoutMs: 0,
    sleep: async () => undefined,
  });
  assert.equal(seen?.signal, undefined);
});

// -------------------------------------------------------------------- wiring, not just unit

const apiSource = readFileSync(join(frontend, "src", "lib", "api.ts"), "utf8");

test("api.ts actually uses the limiter, the retry policy and per-render deduplication", () => {
  assert.match(apiSource, /createLimiter\(envInt\("API_MAX_CONCURRENCY"/);
  assert.match(apiSource, /fetchWithRetry\(\{/);
  assert.match(apiSource, /import \{ cache \} from "react"/);
  assert.match(apiSource, /const loadApiJson = cache\(/, "the detail-page double fetch must collapse");
  // The 404/outage distinction that keeps a throttled build from publishing "not found" pages.
  assert.match(apiSource, /if \(type\.includes\("application\/json"\)\) return \{ missing: true \}/);
});

test("the retry delays are configurable but have a safe default", () => {
  assert.match(apiSource, /envDelays\("API_RETRY_DELAYS_MS", \[2_000, 8_000\]\)/);
  assert.match(apiSource, /envInt\("API_FETCH_TIMEOUT_MS", 120_000\)/);
});

/**
 * The two build budgets must not fight each other.
 *
 * A 60 s default for either one failed the real production build: `/api/v1/homepage` answers in
 * ~78 s and a cold collection page in ~86 s on the free backend (both measured), so a 60 s client
 * timeout aborted a response the platform would have delivered, and Next's 60 s page budget then
 * failed `/` outright with the API perfectly healthy. Slow-but-correct data must be waited for;
 * only failures should fail the build.
 */
test("the client timeout exceeds the measured slowest endpoint, and Next's page budget exceeds it", () => {
  const clientTimeout = Number(
    /envInt\("API_FETCH_TIMEOUT_MS", ([\d_]+)\)/.exec(apiSource)?.[1]?.replace(/_/g, ""),
  );
  assert.ok(clientTimeout >= 90_000, `client timeout ${clientTimeout}ms is below the ~86s worst case`);

  const config = readFileSync(join(frontend, "next.config.ts"), "utf8");
  const pageBudget = Number(
    /staticPageGenerationTimeout: Number\(process\.env\.NEXT_STATIC_PAGE_TIMEOUT \?\? ([\d_]+)\)/.exec(config)?.[1]
      ?.replace(/_/g, ""),
  );
  // Next's `staticPageGenerationTimeout` is in SECONDS; the client timeout is in milliseconds.
  assert.ok(pageBudget * 1_000 > clientTimeout,
    `Next would abort a page at ${pageBudget}s while a request may still be in flight for ${clientTimeout / 1000}s`);
});

test("retries are logged once per attempt, so build pressure is visible", () => {
  assert.match(apiSource, /console\.warn\(/);
  assert.match(apiSource, /attempt \$\{attempt \+ 1\} failed/);
});
