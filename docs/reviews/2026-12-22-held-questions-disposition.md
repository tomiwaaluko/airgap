# Held questions E-1 to E-4, I-9 and L-1 to L-4 — disposition

**Accepted by:** the repository owner on 2026-12-22: "Yeah you good to merge
them. And I approve of the spec." This accepts every recommendation in
[`docs/proposals/2026-12-22-held-questions.md`](../proposals/2026-12-22-held-questions.md),
its proposed diffs, and "Yes" on E-3's one open choice: a request matched by
any `relay_gated` row runs the relay cycle.

## Applied

The approved diffs were applied as written, with `YYYY-MM-DD` set to
2026-12-22 and the banners of items that touch one document merged into one
bump.

| Document | Version | Items |
|---|---|---|
| `spec/00-overview.md` | v1.2 | E-4 |
| `spec/02-supervisor.md` | v1.2 | E-1 |
| `spec/03-broker-api.md` | v1.2 | E-1, E-2, E-4, L-1, L-3 |
| `spec/05-data-model.md` | v1.1 | E-2, E-3, L-2 |
| `DESIGN.md` | unchanged (1.4) | E-1 (D8b), I-9 (§9), L-3 (T4, NF12), L-4 (§8 F15) |
| `AGENTS.md` | — | E-4 |

Code in the same change: the `policy_changed` event and stored dashboard
edits (E-2), the strictest-matching-row rule (E-3), and the inbound ceiling
and pending cap (L-3). E-1, E-4, I-9, L-1 and L-2 needed no further code.

## Deferred

- **spec/02 Rule 5 drain-stall trigger (L-4 option 2).** The proposal makes it
  conditional on L-3's ceiling. L-3 lands here, so it is unblocked, but it is
  a separate Rule 5 edit and is not applied.
- **`unstored_blocks` in `GET /health` (L-2).** Optional wording; not applied.

## Open points the approved text leaves to a human

1. **E-3 dwell.** "Its dwell is the smallest `dwell_s` among those rows" is
   read as the smallest among the matching *relay-gated* rows. Read as all
   matching rows, a non-gated `*` row's default 60 s would cap every gated
   cycle.
2. **E-2 and a NEVER whose `policy_changed` row cannot be written.** Changed
   after review of #29. Read literally, the block was not applied and was
   then forgotten: with a `db.*` row letting the Warden auto-approve below
   the dial, the tool's next retries came back `approved` by `warden_auto`.
   The block now stays pending until its row is written. `pump` retries it
   before arming, and only once the row lands is the block applied, are the
   queued requests it covers refused, and is it stored. Until then no request
   for the tool is auto-approved or armed: one decided meanwhile is escalated
   and held in the queue, which arms other tools past it, and the landed
   block refuses it. `request_created` failing does not cover this, because
   the store can recover between a failed retry and a new request. A stored
   `PUT` to the block's pattern cancels it, and the held requests go to a
   human under the edit. The table still never differs from what the chain
   records. Left to a human: a block still pending at a restart is lost,
   since it never had an audit row, and held requests count towards the
   pending cap until the block lands or they expire.
3. **E-2 audit-then-store.** Changed after review of #29 for `PUT`: the
   `policy_changed` row and the stored row are written in one transaction,
   the audit row first (`audit.append_in`), with the policy write's lock and
   statement timeouts set after it. A refused store keeps neither, and
   `GET /audit` lists the row only once it is committed. This reads "written
   before the edit takes effect and before the row is stored" (spec/05) as
   inserted first and committed together, so no stored row lacks its audit
   row. Not applied to NEVER: there "the block takes effect in the running
   broker first; a failed write is logged and retried" (spec/05), so its row
   must commit before, and apart from, the store write. A NEVER
   `policy_changed` row always records a block that took effect in the
   running broker; only a restart before a retry stores it leaves the chain
   ahead of the table, and that is logged.
4. **E-2 coverage.** `scripts/seed_demo.py` inserts missing `policies` rows
   with no `policy_changed` row, and the payload's `source` admits only `ui`
   and `never`.
5. **Versions outside the approved wording.** `DESIGN.md` stays at 1.4, and
   `PLAN.md`'s "Covers:" line still names the old spec versions.

## Tickets whose criteria are now stale (PLAN §10 4d)

`docs/tickets/tickets.yaml` was not edited.

- **AIR-17** (`tickets.yaml:740`): Rule 4b listed as "close once, release the
  caller"; spec/02 v1.2 releases first (E-1).
- **AIR-9** (`tickets.yaml:403`): the inbound limit is now also a 30/min
  ceiling and a 20-request pending cap (L-3); `PUT` is audited, stored, and
  refused with `503` when either fails (E-2).
- **AIR-11**: the resolver combines every matching row (E-3).
- **AIR-12**: `check_policy` reports that combination (E-3).
- **AIR-13** (`tickets.yaml:542`): edits are audited as `policy_changed` by
  the broker; the dashboard should expect `503`.
- **AIR-16**: `AuditEvent` gains `policy_changed`.
