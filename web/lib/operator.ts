import "server-only";

import { createHmac, randomBytes, timingSafeEqual } from "node:crypto";

import { CSRF_COOKIE, CSRF_HEADER, SESSION_COOKIE, readCookie } from "./operator-shared";

/**
 * The policy write is N-T8: whoever can make it can silence the device for a
 * pattern. The server holds the broker `ui` token, so this route is the only
 * thing between a local process and that token. It authenticates the operator
 * with a secret the browser never stores, then requires same-origin and a
 * session-bound double-submit CSRF token, all before touching the broker.
 */

const SESSION_TTL_S = 8 * 60 * 60;
const MIN_SECRET_LENGTH = 16;
const DEFAULT_ORIGINS = ["http://127.0.0.1:3000", "http://localhost:3000"];

export type OperatorCheck =
  | { ok: true }
  | { ok: false; status: 400 | 401 | 403 | 503; error: string };

export type MintedSession = {
  session: string;
  csrf: string;
  maxAge: number;
};

function operatorSecret(): string | null {
  const secret = process.env.AIRGAP_DASHBOARD_SECRET ?? "";
  return secret.length >= MIN_SECRET_LENGTH ? secret : null;
}

function signingKey(secret: string): Buffer {
  return createHmac("sha256", secret).update("airgap-dashboard-session-v1").digest();
}

function mac(key: Buffer, label: string, value: string): string {
  return createHmac("sha256", key).update(`${label}:${value}`).digest("hex");
}

function safeEqual(left: string, right: string): boolean {
  const a = Buffer.from(left);
  const b = Buffer.from(right);
  return a.length === b.length && timingSafeEqual(a, b);
}

/** A fixed allowlist, not the Host header: DNS rebinding controls Host. */
function allowedOrigins(): string[] {
  const configured = process.env.AIRGAP_DASHBOARD_ORIGINS ?? "";
  const listed = configured
    .split(",")
    .map((item) => item.trim())
    .filter((item) => item.length > 0);
  return listed.length > 0 ? listed : DEFAULT_ORIGINS;
}

export function isSameOrigin(request: Request): boolean {
  const origin = request.headers.get("origin");
  if (origin === null || !allowedOrigins().includes(origin)) {
    return false;
  }
  const site = request.headers.get("sec-fetch-site");
  return site === null || site === "same-origin";
}

function sessionNonce(token: string, key: Buffer, now: number): string | null {
  const parts = token.split(".");
  if (parts.length !== 3) {
    return null;
  }
  const [expires, nonce, signature] = parts;
  if (!safeEqual(signature, mac(key, "session", `${expires}.${nonce}`))) {
    return null;
  }
  const expiresAt = Number(expires);
  if (!Number.isSafeInteger(expiresAt) || expiresAt <= now) {
    return null;
  }
  return nonce;
}

export function hasOperatorSession(
  token: string | undefined,
  now: number = Date.now(),
): boolean {
  const secret = operatorSecret();
  if (secret === null || !token) {
    return false;
  }
  return sessionNonce(token, signingKey(secret), now) !== null;
}

export function checkOperatorLogin(request: Request, given: unknown): OperatorCheck {
  const secret = operatorSecret();
  if (secret === null) {
    return { ok: false, status: 503, error: "operator auth is not configured" };
  }
  if (!isSameOrigin(request)) {
    return { ok: false, status: 403, error: "same-origin request required" };
  }
  if (typeof given !== "string") {
    return { ok: false, status: 400, error: "secret required" };
  }
  const key = signingKey(secret);
  if (!safeEqual(mac(key, "secret", given), mac(key, "secret", secret))) {
    return { ok: false, status: 401, error: "operator secret rejected" };
  }
  return { ok: true };
}

export function mintOperatorSession(now: number = Date.now()): MintedSession | null {
  const secret = operatorSecret();
  if (secret === null) {
    return null;
  }
  const key = signingKey(secret);
  const nonce = randomBytes(24).toString("hex");
  const body = `${now + SESSION_TTL_S * 1000}.${nonce}`;
  return {
    session: `${body}.${mac(key, "session", body)}`,
    csrf: mac(key, "csrf", nonce),
    maxAge: SESSION_TTL_S,
  };
}

export function checkOperatorWrite(
  request: Request,
  now: number = Date.now(),
): OperatorCheck {
  const secret = operatorSecret();
  if (secret === null) {
    return { ok: false, status: 503, error: "operator auth is not configured" };
  }
  if (!isSameOrigin(request)) {
    return { ok: false, status: 403, error: "same-origin request required" };
  }
  const cookies = request.headers.get("cookie") ?? "";
  const key = signingKey(secret);
  const nonce = sessionNonce(readCookie(cookies, SESSION_COOKIE), key, now);
  if (nonce === null) {
    return { ok: false, status: 401, error: "operator session required" };
  }
  const expected = mac(key, "csrf", nonce);
  const header = request.headers.get(CSRF_HEADER) ?? "";
  if (!safeEqual(header, expected) || !safeEqual(readCookie(cookies, CSRF_COOKIE), expected)) {
    return { ok: false, status: 403, error: "csrf token required" };
  }
  return { ok: true };
}
