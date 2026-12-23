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
2. **E-2 and a NEVER whose `policy_changed` row cannot be written.** Read
   literally ("refused and changes nothing"), the block is not applied or
   stored; the human's DENY still stands and releases the caller. The tool is
   not blocked, which T4 would want, but the table never differs from what the
   chain records.
3. **E-2 audit-then-store.** When the audit row is written and the store write
   then fails, the edit is refused with `503`, but the chain keeps a
   `policy_changed` row for an edit that never took effect. No event records
   the refusal.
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
