import { NextResponse } from "next/server";

import { checkOperatorLogin, isSameOrigin, mintOperatorSession } from "@/lib/operator";
import { CSRF_COOKIE, SESSION_COOKIE } from "@/lib/operator-shared";

export const dynamic = "force-dynamic";
export const runtime = "nodejs";

const NO_STORE = { "Cache-Control": "no-store" };

export async function POST(request: Request): Promise<NextResponse> {
  let body: { secret?: unknown };
  try {
    body = (await request.json()) as { secret?: unknown };
  } catch {
    body = {};
  }
  const check = checkOperatorLogin(request, body.secret);
  if (!check.ok) {
    return NextResponse.json({ error: check.error }, { status: check.status, headers: NO_STORE });
  }
  const minted = mintOperatorSession();
  if (minted === null) {
    return NextResponse.json(
      { error: "operator auth is not configured" },
      { status: 503, headers: NO_STORE },
    );
  }
  const response = NextResponse.json({ ok: true }, { headers: NO_STORE });
  response.cookies.set(SESSION_COOKIE, minted.session, {
    httpOnly: true,
    sameSite: "strict",
    path: "/",
    maxAge: minted.maxAge,
  });
  response.cookies.set(CSRF_COOKIE, minted.csrf, {
    httpOnly: false,
    sameSite: "strict",
    path: "/",
    maxAge: minted.maxAge,
  });
  return response;
}

export async function DELETE(request: Request): Promise<NextResponse> {
  if (!isSameOrigin(request)) {
    return NextResponse.json(
      { error: "same-origin request required" },
      { status: 403, headers: NO_STORE },
    );
  }
  const response = NextResponse.json({ ok: true }, { headers: NO_STORE });
  for (const name of [SESSION_COOKIE, CSRF_COOKIE]) {
    response.cookies.set(name, "", { path: "/", sameSite: "strict", maxAge: 0 });
  }
  return response;
}
