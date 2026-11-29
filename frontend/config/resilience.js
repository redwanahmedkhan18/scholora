/**
 * Retry, timeout and concurrency control for the server-side API client.
 *
 * WHY THIS EXISTS (2026-11-29 Vercel build failure)
 * -------------------------------------------------
 * The production build failed generating `/faculties/university-of-bedfordshire-faculty-of-
 * computer-science` with `API returned 502 for /faculties/...`. The backend was not broken:
 * it was saturated. A single catalogue request costs ~37 SQL round trips against a remote
 * pooled database (measured), so one faculty page takes ~8 s warm and ~80 s cold, and on the
 * free Render instance a burst of concurrent builds makes the edge gateway give up - it
 * answers 502/503 after roughly 32 s. Reproduced directly: 12 concurrent requests to that
 * endpoint produced three `503`s at 32.8 s, while the same request alone returns 200.
 *
 * Three things were wrong with the old client, and each is fixed here:
 *
 *   1. **No bound on concurrency.** Nothing limited how many requests a build process could
 *      have in flight, so a prerender burst queued deeper than the backend could drain.
 *      `createLimiter` caps it.
 *   2. **No timeout.** A stalled request held its slot until the platform killed it, and the
 *      retry that would have fixed it never ran. Each attempt is now bounded.
 *   3. **Too impatient to survive a drain.** 502/503/504 (the gateway's own "the upstream is
 *      busy" answer) were retried twice with 1.5 s and 4 s waits - far shorter than the ~32 s
 *      the gateway needs to time out, so the retry re-entered the same queue. Backoff is now
 *      longer than that, jittered so parallel build workers do not retry in lockstep, and it
 *      honours `Retry-After` when the server states one.
 *
 * What it deliberately does NOT do: turn a failure into success. A request that exhausts its
 * attempts returns the real error response (or throws), so `apiOrNull` can still distinguish
 * a clean 404 from an outage, and the build still fails loudly rather than shipping pages
 * with no content.
 *
 * Plain CommonJS with JSDoc types, like `config/api-base.js` and `config/sitemap.js`: the
 * client imports it, and `tests/api-resilience.test.ts` requires it directly with a fake
 * `fetch`, a fake clock and no Next runtime.
 */

/** Gateway answers that mean "busy/unreachable right now", never "not found". */
const TRANSIENT_STATUS = Object.freeze([502, 503, 504]);

/** Waits between attempts. The first is longer than the ~32 s gateway timeout seen in
 *  production only in aggregate - each wait alone is short; what matters is that the total
 *  budget (delays + attempts x timeout) exceeds one drain cycle. */
const DEFAULT_DELAYS_MS = Object.freeze([2_000, 8_000]);

/** A server-stated Retry-After is honoured, but never trusted beyond this. */
const RETRY_AFTER_CAP_MS = 15_000;

/**
 * A FIFO cap on in-flight work.
 *
 * Build-time prerendering issues requests from several render passes at once (a page body
 * and its `generateMetadata`), and the free backend drains slowly. Queueing here - in our
 * process, visibly - is better than queueing in the gateway, where the wait ends in a 502
 * after ~32 s with no chance to recover.
 *
 * @param {number} maxConcurrent
 * @returns {<T>(task: () => Promise<T>) => Promise<T>}
 */
function createLimiter(maxConcurrent) {
  const limit = Math.max(1, Math.floor(Number(maxConcurrent) || 1));
  /** @type {Array<() => void>} */
  const waiting = [];
  let active = 0;

  const release = () => {
    active -= 1;
    const next = waiting.shift();
    if (next) next();
  };

  return function limitTask(task) {
    return new Promise((resolve, reject) => {
      const start = () => {
        active += 1;
        // `Promise.resolve().then` keeps a synchronously-throwing task inside the queue.
        Promise.resolve()
          .then(task)
          .then(resolve, reject)
          .finally(release);
      };
      if (active < limit) start();
      else waiting.push(start);
    });
  };
}

/**
 * Parse `Retry-After` (seconds or HTTP-date) into milliseconds, capped.
 * @param {string | null} value
 * @returns {number | null}
 */
function parseRetryAfter(value, now = Date.now()) {
  if (!value) return null;
  const seconds = Number(value.trim());
  let ms = null;
  if (Number.isFinite(seconds) && seconds >= 0) {
    ms = seconds * 1000;
  } else {
    const at = Date.parse(value);
    if (!Number.isNaN(at)) ms = at - now;
  }
  if (ms === null || ms < 0) return null;
  return Math.min(ms, RETRY_AFTER_CAP_MS);
}

/**
 * Fetch with a bounded attempt budget.
 *
 * Returns the final `Response` when attempts run out (so the caller reports the real status),
 * and throws the final transport error when every attempt failed in transport.
 *
 * @param {object} options
 * @param {string} options.url
 * @param {RequestInit} [options.init]
 * @param {typeof fetch} [options.fetchImpl]
 * @param {number} [options.timeoutMs] per-attempt timeout; 0 disables
 * @param {number[]} [options.delaysMs]
 * @param {ReadonlyArray<number>} [options.retryStatuses]
 * @param {(info: {attempt: number, status?: number, reason: string, delayMs: number}) => void} [options.onRetry]
 * @param {(ms: number) => Promise<void>} [options.sleep]
 * @param {() => number} [options.random]
 * @returns {Promise<Response>}
 */
async function fetchWithRetry({
  url,
  init = {},
  fetchImpl = fetch,
  timeoutMs = 60_000,
  delaysMs = DEFAULT_DELAYS_MS,
  retryStatuses = TRANSIENT_STATUS,
  onRetry,
  sleep,
  random = Math.random,
}) {
  const wait = sleep ?? ((ms) => new Promise((resolve) => setTimeout(resolve, ms)));
  const retryable = new Set(retryStatuses);
  let lastError;

  for (let attempt = 0; attempt <= delaysMs.length; attempt += 1) {
    const isLast = attempt === delaysMs.length;
    let response;
    try {
      response = await fetchImpl(url, withTimeout(init, timeoutMs));
    } catch (cause) {
      // A transport failure or our own timeout is exactly the transient case; the request
      // may succeed against a warmer/simpler path next time.
      lastError = cause;
      if (isLast) break;
      const delayMs = jitter(delaysMs[attempt], random);
      onRetry?.({ attempt, reason: describeError(cause), delayMs });
      await wait(delayMs);
      continue;
    }

    if (!retryable.has(response.status) || isLast) return response;

    // Free the connection before waiting; an unread body can keep a socket busy.
    try {
      await response.body?.cancel();
    } catch {
      /* the body may already be consumed or locked; nothing to do */
    }
    const stated = parseRetryAfter(response.headers.get("retry-after"));
    const delayMs = stated ?? jitter(delaysMs[attempt], random);
    onRetry?.({ attempt, status: response.status, reason: `HTTP ${response.status}`, delayMs });
    await wait(delayMs);
  }

  throw lastError instanceof Error
    ? lastError
    : new Error(`The API did not respond after ${delaysMs.length + 1} attempts`);
}

/**
 * Attach an abort timeout to a request, preserving a caller-supplied signal.
 * @param {RequestInit} init
 * @param {number} timeoutMs
 * @returns {RequestInit}
 */
function withTimeout(init, timeoutMs) {
  if (!timeoutMs || typeof AbortSignal === "undefined" || !AbortSignal.timeout) return init;
  const timeout = AbortSignal.timeout(timeoutMs);
  const caller = init.signal;
  const signal = caller && AbortSignal.any ? AbortSignal.any([caller, timeout]) : timeout;
  return { ...init, signal };
}

/**
 * @param {number} baseMs
 * @param {() => number} random
 * @returns {number}
 */
function jitter(baseMs, random) {
  // +/- 30%: parallel build workers must not retry in lockstep.
  return Math.round(baseMs * (0.7 + random() * 0.6));
}

/**
 * @param {unknown} cause
 * @returns {string}
 */
function describeError(cause) {
  if (cause && typeof cause === "object" && "name" in cause) {
    const name = String(cause.name);
    if (name === "TimeoutError" || name === "AbortError") return "timeout";
    return name;
  }
  return "fetch failed";
}

module.exports = {
  TRANSIENT_STATUS,
  DEFAULT_DELAYS_MS,
  RETRY_AFTER_CAP_MS,
  createLimiter,
  fetchWithRetry,
  parseRetryAfter,
};
