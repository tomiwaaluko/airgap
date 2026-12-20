import { cookies } from "next/headers";
import type { ReactElement } from "react";

import { Dashboard } from "@/components/Dashboard";
import { PolicyEditor } from "@/components/PolicyEditor";
import { getPolicies, loadSnapshot } from "@/lib/broker";
import { hasOperatorSession } from "@/lib/operator";
import { SESSION_COOKIE } from "@/lib/operator-shared";
import type { PolicyRow } from "@/lib/types";

export const dynamic = "force-dynamic";

export default async function PoliciesPage(): Promise<ReactElement> {
  const [initial, rows, cookieStore] = await Promise.all([
    loadSnapshot(),
    settlePolicies(),
    cookies(),
  ]);
  const authenticated = hasOperatorSession(cookieStore.get(SESSION_COOKIE)?.value);
  return (
    <Dashboard initial={initial} active="policy">
      <PolicyEditor rows={rows} authenticated={authenticated} />
    </Dashboard>
  );
}

async function settlePolicies(): Promise<PolicyRow[]> {
  try {
    return await getPolicies();
  } catch {
    return [];
  }
}
