# Airgap dashboard

Next.js reader for the live queue, audit trail, and policy table.

There is **no approve control**. Verdicts are produced on the device. This app
holds the broker `ui` token on the server (BFF) and never exposes it to page JS.

Policy edits are the one write, and they widen authority (N-T8), so
`PUT /api/policies` refuses any caller that is not a signed-in operator. The
operator signs in on the policy page with `AIRGAP_DASHBOARD_SECRET` (16+
characters). That sets an HttpOnly, SameSite=Strict session cookie and a
session-bound CSRF token. Every write must also come from an allowlisted
origin (`AIRGAP_DASHBOARD_ORIGINS`, default `http://127.0.0.1:3000` and
`http://localhost:3000`). With no secret set, policy writes return 503.

## Run

```bash
cd web
npm install
set AIRGAP_BROKER_URL=http://127.0.0.1:8741
set AIRGAP_UI_TOKEN=<ui token>
set AIRGAP_CSRF_SECRET=<optional; otherwise read from GET /pending cookie>
set AIRGAP_DASHBOARD_SECRET=<operator secret for policy edits; 16+ chars>
npm run dev
```

Binds `127.0.0.1:3000`. Live updates come from same-origin SSE that polls the
broker every second — the broker has no event stream.

## Verify

```bash
npm run test
npm run lint
npm run build
```
