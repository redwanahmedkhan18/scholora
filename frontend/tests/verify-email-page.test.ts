/**
 * Guards on the public email-change confirmation page (`/verify-email`).
 *
 * Campaign 43 found the owner-side journey incomplete: the confirmation email carried a relative
 * link and no page consumed the token. The page must (a) POST the token to the existing confirm API,
 * (b) never log or leak the token, (c) confirm the token exactly once, and (d) not be an admin-only
 * surface. These are source assertions on purpose (same style as admin-login.test.ts): the guarantees
 * are structural, and a rendering test would need a browser to prove StrictMode behaviour.
 */
import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { dirname, join } from "node:path";

const here = dirname(fileURLToPath(import.meta.url));
const src = readFileSync(join(here, "..", "src", "app", "verify-email", "page.tsx"), "utf8");

test("the confirmation page exists and is a client component", () => {
  assert.match(src, /^"use client";/m);
});

test("it posts the token to the existing confirm API with POST", () => {
  assert.match(src, /fetch\(\s*["']\/api\/v1\/auth\/email-change\/confirm["']/);
  assert.match(src, /method:\s*["']POST["']/);
  assert.match(src, /body:\s*JSON\.stringify\(\{\s*token/);
});

test("the token cannot leak: no-referrer, no-store, and no console logging", () => {
  assert.match(src, /referrerPolicy:\s*["']no-referrer["']/);
  assert.match(src, /cache:\s*["']no-store["']/);
  assert.doesNotMatch(src, /console\.(log|debug|info|warn|error)/);
});

test("the token is dropped from the address bar after it is read", () => {
  assert.match(src, /history\.replaceState\([^)]*["']\/verify-email["']/);
});

test("confirmation fires exactly once (single-use token guard)", () => {
  assert.match(src, /useRef\(/);
  assert.match(src, /fired\.current\s*=\s*true/);
});

test("useSearchParams is Suspense-wrapped (Next.js requirement) and needs no admin layout", () => {
  assert.match(src, /<Suspense[\s>]/);
  assert.match(src, /<VerifyEmailInner\s*\/>/);
  assert.doesNotMatch(src, /require_role|adminFetch|useAuth/);
});

test("it does not claim success unless the backend response is ok", () => {
  assert.match(src, /if\s*\(\s*res\.ok\s*\)/);
});
