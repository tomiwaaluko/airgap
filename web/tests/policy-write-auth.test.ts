import { readdirSync, readFileSync, statSync } from "node:fs";
import { join, relative } from "node:path";

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const broker = vi.hoisted(() => ({
  getPolicies: vi.fn(),
  putPolicy: vi.fn(),
}));

vi.mock("server-only", () => ({}));
vi.mock("@/lib/broker", () => broker);

import { PUT } from "@/app/api/policies/route";
import { DELETE, POST } from "@/app/api/session/route";
import { CSRF_COOKIE, CSRF_HEADER, SESSION_COOKIE } from "@/lib/operator-shared";

const ORIGIN = "http://127.0.0.1:3000";
const SECRET = "operator-secret-for-tests-only";
const UI_TOKEN = "broker-ui-token-never-in-the-browser";
const BODY = { tool_pattern: "db.drop_*", action: "block", min_dial: 10 };

type Session = { session: string; csrf: string; setCookies: string[] };

function cookieValue(setCookies: string[], name: string): string {
  const line = setCookies.find((item) => item.startsWith(`${name}=`));
  if (line === undefined) {
    throw new Error(`${name} not set`);
  }
  return decodeURIComponent(line.slice(name.length + 1).split(";")[0]);
}

async function login(secret: string = SECRET, origin: string = ORIGIN): Promise<Response> {
  return POST(
    new Request(`${ORIGIN}/api/session`, {
      method: "POST",
      headers: { "Content-Type": "application/json", Origin: origin },
      body: JSON.stringify({ secret }),
    }),
  );
}

async function session(): Promise<Session> {
  const response = await login();
  expect(response.status).toBe(200);
  const setCookies = response.headers.getSetCookie();
  return {
    session: cookieValue(setCookies, SESSION_COOKIE),
    csrf: cookieValue(setCookies, CSRF_COOKIE),
    setCookies,
  };
}

function put(headers: Record<string, string>): Request {
  return new Request(`${ORIGIN}/api/policies`, {
    method: "PUT",
    headers: { "Content-Type": "application/json", ...headers },
    body: JSON.stringify(BODY),
  });
}

function authed(auth: Session, extra: Record<string, string> = {}): Record<string, string> {
  return {
    Origin: ORIGIN,
    Cookie: `${SESSION_COOKIE}=${auth.session}; ${CSRF_COOKIE}=${auth.csrf}`,
    [CSRF_HEADER]: auth.csrf,
    ...extra,
  };
}

describe("dashboard policy write requires an authenticated same-origin operator", () => {
  beforeEach(() => {
    vi.stubEnv("AIRGAP_DASHBOARD_SECRET", SECRET);
    vi.stubEnv("AIRGAP_UI_TOKEN", UI_TOKEN);
    broker.getPolicies.mockReset().mockResolvedValue([]);
    broker.putPolicy.mockReset().mockResolvedValue([]);
  });

  afterEach(() => {
    vi.useRealTimers();
    vi.unstubAllEnvs();
  });

  it("refuses an unauthenticated local client and never reaches the broker", async () => {
    const response = await PUT(put({ Origin: ORIGIN }));
    expect(response.status).toBe(401);
    const bare = await PUT(put({}));
    expect(bare.status).toBe(403);
    expect(broker.putPolicy).not.toHaveBeenCalled();
  });

  it("refuses a cross-origin or origin-less write even with a valid session", async () => {
    const auth = await session();
    for (const headers of [
      authed(auth, { Origin: "http://evil.example:3000" }),
      authed(auth, { Origin: ORIGIN, "Sec-Fetch-Site": "cross-site" }),
    ]) {
      expect((await PUT(put(headers))).status).toBe(403);
    }
    const noOrigin = authed(auth);
    delete noOrigin.Origin;
    expect((await PUT(put(noOrigin))).status).toBe(403);
    expect(broker.putPolicy).not.toHaveBeenCalled();
  });

  it("requires the session-bound CSRF token in both header and cookie", async () => {
    const auth = await session();
    const other = await session();
    const cases: Record<string, string>[] = [
      authed(auth, { [CSRF_HEADER]: "" }),
      authed(auth, { [CSRF_HEADER]: other.csrf }),
      {
        ...authed(auth),
        Cookie: `${SESSION_COOKIE}=${auth.session}; ${CSRF_COOKIE}=${other.csrf}`,
        [CSRF_HEADER]: other.csrf,
      },
    ];
    for (const headers of cases) {
      expect((await PUT(put(headers))).status).toBe(403);
    }
    expect(broker.putPolicy).not.toHaveBeenCalled();
  });

  it("rejects a forged or expired session", async () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date("2026-12-19T10:00:00Z"));
    const auth = await session();
    const [expires, nonce] = auth.session.split(".");
    const forged = { ...auth, session: `${expires}.${nonce}.${"0".repeat(64)}` };
    expect((await PUT(put(authed(forged)))).status).toBe(401);
    const stretched = { ...auth, session: `${Number(expires) + 1}.${nonce}.${auth.session.split(".")[2]}` };
    expect((await PUT(put(authed(stretched)))).status).toBe(401);
    vi.setSystemTime(new Date("2026-12-19T18:00:01Z"));
    expect((await PUT(put(authed(auth)))).status).toBe(401);
    expect(broker.putPolicy).not.toHaveBeenCalled();
  });

  it("lets an authenticated same-origin operator write", async () => {
    const auth = await session();
    const response = await PUT(put(authed(auth, { "Sec-Fetch-Site": "same-origin" })));
    expect(response.status).toBe(200);
    expect(broker.putPolicy).toHaveBeenCalledTimes(1);
    expect(broker.putPolicy.mock.calls[0][0]).toBe("db.drop_*");
  });

  it("fails closed when no operator secret is configured", async () => {
    const auth = await session();
    vi.stubEnv("AIRGAP_DASHBOARD_SECRET", "");
    expect((await PUT(put(authed(auth)))).status).toBe(503);
    expect((await login()).status).toBe(503);
    vi.stubEnv("AIRGAP_DASHBOARD_SECRET", "short");
    expect((await login("short")).status).toBe(503);
    expect(broker.putPolicy).not.toHaveBeenCalled();
  });

  it("sign-in checks the secret and origin, and the session cookie is HttpOnly", async () => {
    const wrong = await login("not-the-operator-secret");
    expect(wrong.status).toBe(401);
    expect(wrong.headers.getSetCookie()).toEqual([]);
    expect((await login(SECRET, "http://evil.example:3000")).status).toBe(403);

    const auth = await session();
    const sessionLine = auth.setCookies.find((item) => item.startsWith(`${SESSION_COOKIE}=`));
    expect(sessionLine).toMatch(/HttpOnly/i);
    expect(sessionLine).toMatch(/SameSite=Strict/i);
    for (const line of auth.setCookies) {
      expect(line).not.toContain(SECRET);
      expect(line).not.toContain(UI_TOKEN);
    }
  });

  it("sign-out clears both cookies and is same-origin only", async () => {
    const cross = await DELETE(
      new Request(`${ORIGIN}/api/session`, {
        method: "DELETE",
        headers: { Origin: "http://evil.example:3000" },
      }),
    );
    expect(cross.status).toBe(403);
    const response = await DELETE(
      new Request(`${ORIGIN}/api/session`, { method: "DELETE", headers: { Origin: ORIGIN } }),
    );
    expect(response.status).toBe(200);
    const cleared = response.headers.getSetCookie();
    expect(cleared.some((line) => line.startsWith(`${SESSION_COOKIE}=;`))).toBe(true);
    expect(cleared.some((line) => line.startsWith(`${CSRF_COOKIE}=;`))).toBe(true);
  });
});

describe("browser-shipped code holds no broker or operator credential", () => {
  const WEB_ROOT = join(__dirname, "..");

  function walk(target: string): string[] {
    if (statSync(target).isFile()) {
      return [target];
    }
    return readdirSync(target).flatMap((entry) => walk(join(target, entry)));
  }

  it("client components never read process.env or the credential names", () => {
    const hits: string[] = [];
    for (const file of walk(join(WEB_ROOT, "components"))) {
      const text = readFileSync(file, "utf8");
      for (const needle of ["process.env", "AIRGAP_UI_TOKEN", "AIRGAP_DASHBOARD_SECRET"]) {
        if (text.includes(needle)) {
          hits.push(`${relative(WEB_ROOT, file)}: ${needle}`);
        }
      }
    }
    expect(hits).toEqual([]);
  });

  it("modules that read credentials are server-only", () => {
    for (const file of ["lib/broker.ts", "lib/operator.ts"]) {
      expect(readFileSync(join(WEB_ROOT, file), "utf8")).toMatch(/^import "server-only";/);
    }
  });
});
