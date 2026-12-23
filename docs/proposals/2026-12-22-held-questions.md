# Proposal: held questions E-1 to E-4, I-9, and the unratified limits

**Status:** proposed. Awaiting the owner's accept or reject on each item.
**Base:** `260719d` on `orch/safety-remediation-13`.
**Protocol:** `PLAN.md` §10. Nothing in `docs/spec/`, `docs/DESIGN.md` or
`docs/PLAN.md` was edited. Each diff below applies cleanly on its own to the
frozen text at the base commit, which this branch leaves unchanged
(`git apply --check --cached` passes for every one), and is for a human to
apply, with the version bump and sibling sweep listed beside it. Where two
accepted items touch the same file, merge their version banners into one
bump. `YYYY-MM-DD` is the date of the human edit. Code line numbers marked
*at the base* are at `260719d`; every other one is at this branch's head.

The code in the same PR implements only what the frozen contracts already
allow, and loosens no safety behaviour: fail-closed, the consent boundary and
the 30 s press age are untouched. `supervisor.py` gains one read-only query,
`can_write_now` (I-9); nothing in its owed-ack or ping-vouching logic was
changed.

## Decisions at a glance

| ID | Recommendation, in plain language | Needs a human edit to | Code in this PR |
|---|---|---|---|
| E-1 | Keep what the code does: record the human's approval, release the agent, then close the relay. Fix the table in spec/02 that lists the close first, and the sentence under it that numbers the verdict's step. | spec/02, spec/03, DESIGN D8b | A test that pins the current order |
| E-2 | Add one audit event, `policy_changed`, written before any policy edit takes effect. Store dashboard edits in the database only together with that audit row. | spec/05, spec/03 | Only the `smallint` bound on edits. The event name must exist in spec/05 before `vocab.py` can carry it |
| E-3 | When several policy rows match a tool, the strictest decides, so a block, NEVER included, always wins. The full rule needs one decision from you on the relay (below). | spec/05 | The "a matching block always wins" half, and NEVER rows that escape every glob metacharacter (`x[y]`, `*`, `x?`) |
| E-4 | A device reset is a denial: verdict `denied`, reason `device_reset`, decided by `system`. Reword the two sentences that say otherwise. | spec/00, spec/03, AGENTS.md | None. The code already does this |
| I-9 | An auto-approval never changes the LCD while any request is waiting for a human, arming waits one second after an auto-approval's LCD write, and an LCD that Rule 3 would queue is not sent. | DESIGN §9 (clarification) | Yes |
| L-1 | Keep the request size and depth bounds as they are and write them into spec/03. Every refusal reaches the agent as a `DENIED:` text, never as an error. | spec/03 | The MCP refusal mapping, and a 1 KiB bound on a tool name's NEVER pattern |
| L-2 | NEVER survives a restart, as DESIGN §12 Q1 already decided. | spec/05 (one paragraph) | Yes: write-through to `policies`, each block retried on its own until stored, with lock and statement timeouts, changing only the action of a stored row; queued requests for the tool are refused before they can arm |
| L-3 | Keep 6/min per tool per actor, and add an overall ceiling and a cap on pending requests, so changing the actor string no longer gets around the limit. | spec/03, DESIGN T4 and NF12 | None. These are new contract values |
| L-4 | Keep counting ticks that have arrived; today's behaviour fails closed. Document the stuck-drain case now, and add a long stuck-drain trigger only once L-3's ceiling exists. | DESIGN §8 now, spec/02 Rule 5 later | None |

---

## E-1. Rule 4a and the Rule 4b table disagree on close versus release

**What the spec says now.**

- `docs/spec/02-supervisor.md:90-94`, Rule 4a: a passing interlock first
  resolves the request in-process and writes the audit row, *then* sends
  `relay(closed=True)` if the request is relay-gated.
- `docs/spec/02-supervisor.md:117-118`, Rule 4b table: step 1 sends the close,
  step 2 returns `approved` to the caller. `:126`, under the table, says "the
  verdict happens at step 2".
- Everything else sides with Rule 4a: the test list (`02-supervisor.md:221`,
  audit row before the close), the audit order in
  `docs/spec/05-data-model.md:57` (`resolved` before `relay_closed`),
  `docs/DESIGN.md:509-514` (7.1b: resolved, release, close), and
  `docs/DESIGN.md:367-370` (D8b, "released at step 2", numbered against the
  table).

**What the code does.** `Supervisor._rule_4a` (`src/airgap/supervisor.py:861-871`
at the base) calls `_ensure_human_resolved` (`:1019-1033`). That audits
`button` and `resolved` and calls `on_resolve`, which the broker turns into
`_finalize`, then `row.event.set()`, which releases the caller. Only then is
the close dispatched (`:864-866`). `relay_closed` is audited when the close
is acked. So the code follows Rule 4a and 7.1b, and only the 4b table has
rows 1 and 2 swapped.

**Realistic risk.** Low, and mostly in the documentation. The behaviour the
table hides is real but already accepted: the agent can hold `APPROVED` while
the contact never closes. That happens when the relay rate limit refuses the
close, the ack comes back `ok:false`, or the ack times out and the safe state
follows. The code records each case: `relay_opened {"fault": "close_failed"}`
via `_close_failed` (`supervisor.py:873-899`), or `safe_state`. The actor is
not told. D8b accepts that window and DESIGN §12 Q5 leaves it open.

**Options.**

1. Fix the table to match Rule 4a. No code change.
2. Change the code to close first and release on the close ack. This adds up
   to 100 ms to NF2 and changes nothing the agent sees: the verdict is already
   `approved` in the audit chain and cannot be withdrawn.
3. Tell the agent the close failed. That needs a second channel, which D10
   rules out.

**Recommendation: option 1.** The record of the human's decision has to exist
before the world moves (invariant 5), and releasing the caller at the verdict
is NF14. The table should say what the code, the audit order and DESIGN
already say.

**Implemented here.** No behaviour change.
`tests/test_broker.py::test_relay_gated_approve_releases_the_caller_before_the_close_frame`
pins the order at the broker level: at the moment the close frame is written,
the caller's row already reads `approved` and its release event is set, and
`resolved` comes before the close, which comes before `relay_closed`.

**Proposed diff.** Sibling sweep: spec/02's own sentence under the table
(`:126`), spec/03 (`:51`, "Rule 4b step 2") and DESIGN D8b (`:367`) all number
the release step against the table, and all three move in the diff below.
Tickets whose criteria go stale: AIR-17 (the Rule 4b ordering test;
`tickets.yaml:740` lists the close before the release), AIR-9 (release at the
verdict).

````diff
--- a/docs/spec/02-supervisor.md
+++ b/docs/spec/02-supervisor.md
@@ -1,4 +1,10 @@
-# Supervisor — FROZEN CONTRACT v1.1
+# Supervisor — FROZEN CONTRACT v1.2
+
+> **v1.2 (YYYY-MM-DD), held question E-1.** Rule 4b's table listed the
+> close before the caller's release, against Rule 4a, the test list,
+> `spec/05`'s audit order and `DESIGN.md` 7.1b, which all resolve and
+> release first. The table, and the step the sentence below it names for
+> the verdict, now match them. No behaviour changed.
 
 > **v1.1 (2026-08-23), plan review C1.** The test obligations at the foot of this
 > document still described v1.1-of-`DESIGN.md` behaviour that Rules 4b and 4c
@@ -114,8 +120,8 @@
 
 | Step | Action |
 |---|---|
-| 1 | Send `relay(closed=True)` — the one Rule-4-gated command |
-| 2 | Return `approved` to the blocked MCP caller **immediately**; do not wait for the cycle to finish |
+| 1 | Return `approved` to the blocked MCP caller **immediately** -- Rule 4a has already written the audit row. Do not wait for the close or the cycle |
+| 2 | Send `relay(closed=True)` — the one Rule-4-gated command. A close that is refused or fails is audited (`relay_opened` with a fault, or `safe_state`); the verdict stays `approved` |
 | 3 | Start renewing with `relay_renew` every **3000 ms** |
 | 4 | Start the **dwell timer**: `policies.dwell_s`, default **60 s** |
 | 5 | On dwell expiry, send `relay(closed=False)` and stop renewing |
@@ -123,8 +129,8 @@
 | 7 | Observe `btns == 0` in a tick, then wait the 2 s dead time, then the next queued request may arm |
 
 Renewal **stops** on any of: dwell expiry, explicit open, safe state, or disarm.
-It does **not** stop on verdict — the verdict happens at step 2, well before the
-contact reopens. That was the v1.1 contradiction.
+It does **not** stop on verdict — Rule 4a records the verdict and step 1 returns
+it, well before the contact reopens. That was the v1.1 contradiction.
 
 The dwell is the actuation window: "you have 60 seconds to run the pump." There
 is no completion signal from the actor, deliberately — `DESIGN.md` D10 keeps the
--- a/docs/spec/03-broker-api.md
+++ b/docs/spec/03-broker-api.md
@@ -48,7 +48,7 @@
 
 Blocks. No server-side timeout by default; see *Timeouts* below. Returns as soon
 as the verdict exists -- for a relay-gated request that is before the dwell
-window closes, not after (`spec/02` Rule 4b step 2).
+window closes, and before the close is sent (`spec/02` Rule 4b step 1).
 
 ### There is no `/decide` endpoint
 
--- a/docs/DESIGN.md
+++ b/docs/DESIGN.md
@@ -364,7 +364,7 @@
 
 There is no completion signal from the actor — D10 keeps the tool surface to one
 call, deliberately — so a bounded actuation window is the honest mechanism:
-*"you have 60 seconds to run the pump."* The MCP caller is released at step 2 of
+*"you have 60 seconds to run the pump."* The MCP caller is released at step 1 of
 the cycle, as soon as the verdict is durable, not when the dwell ends; making an
 agent wait 60 s for a lamp would be a worse trade than the small window in which
 the verdict is known and the contact is still closing.
````

---

## E-2. Policy edits must be audited, and spec/05 has no event for it

**What the spec and DESIGN say now.**

- `docs/DESIGN.md:182` (N-T8): "Policy edits are audited." `docs/DESIGN.md:723`
  (R7): "v1 audits policy edits."
- `docs/tickets/tickets.yaml:541-544` (AIR-13): "every edit is written to the
  audit log with who made it."
- `docs/spec/05-data-model.md:57`: the closed list of `audit_log.event` values
  has no policy-edit event. `policy_override` is the resolver narrowing the
  Warden for one request (`DESIGN.md` 7.2), not a table edit. `vocab.py` is
  tied to that list by `tests/test_spec_lint.py`.

**What the code does.** `Broker.upsert_policy` (`src/airgap/broker.py:915-931`
at the base) rewrites the in-memory table and audits nothing. `PUT
/policies/{pattern}` (`:1302-1308`) calls it. The NEVER path, `_block_tool`
(`:838-864`), audits nothing either. The press is traceable through its own
`button` and `resolved` rows, but the table change is not. Dashboard edits
are also never stored: `scripts/run_broker.py:127` loads `policies` once at
startup and nothing writes the table back, so a dashboard edit disappears on
restart.

**Realistic risk.** Moderate. N-T8 already concedes that anything holding the
`ui` token can widen `db.drop_*` to `auto_approve`. The promised mitigation is
that the widening is visible after the fact, and today it is not: the audit
chain shows auto-approved requests with no record of who widened the policy
or when. A dashboard *block* that disappears on restart is also a quiet
fail-open.

**Options.**

1. Add a `policy_changed` event to spec/05, written before the edit takes
   effect, with before and after rows, `updated_by`, and the source.
2. Reuse `policy_override`. That overloads a name that already means something
   else in the same chain. This is the vocabulary drift AIR-16 exists to stop.
3. Log edits to the application log only. That is not tamper-evident and does
   not meet N-T8.

**Recommendation: option 1, and store dashboard edits in the same step.**
Audit first, then write the row, then apply it. Refuse the edit (`503`, live
table unchanged) if either write fails, matching F8 ("no audit means no
approval"). Do not store dashboard edits before the audit event exists:
storing them earlier would make an unaudited widening survive restarts.

**Implemented here.** Only the bound: `PolicyUpdate.min_dial` and `dwell_s`
are limited to `smallint` (`broker.py:286`), so an out-of-range edit is a
`422` and never reaches the live table. It could not wait for this item: an
unbounded value in the live table broke L-2's NEVER write-through (see
there). The audit event is not implemented: `AuditEvent` cannot gain a value
that spec/05 does not list. After the edit: add `POLICY_CHANGED` to
`vocab.py`, audit in `upsert_policy` and `_block_tool`, and store `PUT` edits
with a writer that replaces the whole row. L-2's `policy_writer` deliberately
changes only `action` on a row the table already holds, so it must not be
reused for `PUT` as it is. Two more things the `PUT` writer must do: a stored
`PUT` on a pattern must cancel any NEVER block for that pattern still waiting
in the retry set (`Broker._unwritten_blocks`), or the retry later overwrites
the newer edit; and the path pattern needs the same `MAX_TOOL_PATTERN_BYTES`
bound as a NEVER row (L-1), or it can be unstorable in the same way.

**Proposed diff.** Sibling sweep: `vocab.py` and `tests/test_spec_lint.py`
(same commit as the code), DESIGN N-T8 and R7 (already correct), AIR-13
(already asks for this). Tickets to reopen: AIR-9 (`PUT` semantics), AIR-13,
AIR-16 (vocabulary).

````diff
--- a/docs/spec/05-data-model.md
+++ b/docs/spec/05-data-model.md
@@ -1,4 +1,8 @@
-# Data Model — FROZEN CONTRACT v1
+# Data Model — FROZEN CONTRACT v1.1
+
+> **v1.1 (YYYY-MM-DD), held question E-2.** `DESIGN.md` N-T8 and R7, and
+> AIR-13, require policy edits to be audited, and this table had no event
+> to record one. Added `policy_changed`.
 
 Postgres. SQLAlchemy 2.x declarative models in `src/airgap/models.py`, Alembic
 migrations in `migrations/`. SQLite is acceptable for local tests only; nothing
@@ -54,11 +58,21 @@
 |---|---|---|
 | `seq` | `bigserial` PK | |
 | `at` | `timestamptz` | |
-| `event` | `text` | `request_created`, `warden_verdict`, `policy_override`, `armed`, `button`, `relay_closed`, `relay_opened`, `lease_expired`, `resolved`, `safe_state`. A successful relay-gated approve emits exactly: `request_created`, `warden_verdict`, `armed`, `button`, `resolved`, `relay_closed`, `relay_opened`. A consent-channel approve omits the last two |
+| `event` | `text` | `request_created`, `warden_verdict`, `policy_override`, `policy_changed`, `armed`, `button`, `relay_closed`, `relay_opened`, `lease_expired`, `resolved`, `safe_state`. A successful relay-gated approve emits exactly: `request_created`, `warden_verdict`, `armed`, `button`, `resolved`, `relay_closed`, `relay_opened`. A consent-channel approve omits the last two |
 | `request_id` | `char(8)` NULL | |
 | `payload` | `jsonb` | |
 | `prev_hash` | `char(64)` | sha256 of the previous row's `row_hash`; genesis is 64 zeros |
 | `row_hash` | `char(64)` | `sha256(prev_hash ‖ seq ‖ at_iso ‖ event ‖ request_id ‖ canonical_json(payload))` |
+
+`policy_changed` records a write to `policies`, never a verdict. It is
+written **before** the edit takes effect and before the row is stored
+(invariant 5); an edit whose audit row cannot be written is refused and
+changes nothing. Payload: `{"source": "ui" | "never", "updated_by":
+text, "tool_pattern": text, "before": row | null, "after": row}`, where a
+row is `{action, min_dial, relay_gated, dwell_s}`. `request_id` is the
+pressed request for `source=never` and null for `source=ui`. It is not
+`policy_override`, which records the resolver narrowing the Warden for
+one request.
 
 Canonical JSON is: sorted keys, no whitespace, UTF-8. The exact function lives in
 `src/airgap/audit.py` and has its own test with a pinned known-good vector, so
--- a/docs/spec/03-broker-api.md
+++ b/docs/spec/03-broker-api.md
@@ -1,4 +1,7 @@
-# Broker API — FROZEN CONTRACT v1.1
+# Broker API — FROZEN CONTRACT v1.2
+
+> **v1.2 (YYYY-MM-DD), held question E-2.** `PUT /policies/{pattern}` is
+> audited as `policy_changed` before it takes effect, and stored.
 
 > **v1.1 (2026-08-23), plan review I3.** Added the `ui_ro` scope. The terminal
 > reader would otherwise have held a token that can rewrite the policy table.
@@ -92,6 +95,11 @@
 reachable **only** with `ui`, and a `ui_ro` token presented to it is rejected with
 `403` — not silently ignored, and not downgraded to a no-op.
 
+An accepted `PUT /policies/{pattern}` is audited as `policy_changed`
+(`spec/05`) with `updated_by` set to the scope, then written to the
+`policies` table, then applied. If the audit row or the write fails, the
+edit is refused with `503` and the live table is unchanged.
+
 Hardening:
 
 - Bind `127.0.0.1` only. Never `0.0.0.0`.
````

---

## E-3. Which matching policy row wins

**What the spec says now.** `docs/spec/05-data-model.md:74` makes
`tool_pattern` a glob primary key. `:82-104` defines no-match, `relay_gated`,
and narrowing, but nothing says which row governs when several patterns match
one tool. The table has no order column.

**What the code did at the base.** First match in list order everywhere:
`Broker._current_rule` and `_match_policy` (`broker.py:783-798`) and the
Warden's `_find_rule` (`warden.py:314-318`). The live broker builds that list
with `select(Policy)` and no `ORDER BY` (`scripts/run_broker.py:127`), so the
winner depended on the order Postgres returned rows in, and an UPDATE moves a
row in heap order. The base tests pinned the shadowing as the open question:
`tests/test_broker.py:2456` (`shadowed_by_an_earlier_broader_row`, expected
`escalate` after NEVER) and `:2688` ("an earlier broader row stays the winner
(E-3)").

**Realistic risk.** High for NEVER, moderate for misconfiguration.

- With `db.*` ahead of the NEVER row for `db.drop_table`, the press changed
  nothing, so the retry loop T4 says NEVER stops ("Holds: Always") kept going.
  If the broader row is `auto_approve` behind a `min_dial`, turning the dial
  down later auto-approves the tool a human said NEVER to.
- A NEVER press on a tool whose name contains `[`, `*` or `?` wrote a glob for
  other names. `x[y]` blocks `xy`, not `x[y]`. An agent that picks such a name
  makes NEVER ineffective against its own retries.
- With `lamp.*` (`auto_approve`) ahead of `lamp.on` (`escalate`,
  `relay_gated`), `lamp.on` auto-approves and returns `APPROVED` with no relay
  cycle. That is the silent enforcement failure D12 calls the worst kind.

**Options.**

1. Strictest matching row decides, order-independent: any block blocks; any
   escalate, relay-gated, or dial-reached row forces escalate; only if every
   match permits auto-approve. It cannot widen anything relative to first
   match, and it survives an unordered table. It gives up carving an
   `auto_approve` exception out of a broader `escalate` row. That only worked
   through constructor order anyway: `PUT` appends, and Postgres has no order.
2. A matching block always wins, else first match. This fixes NEVER and every
   explicit block, but leaves the `lamp.*` case and unordered loading.
3. Most specific pattern wins. Glob specificity is ill-defined, and a specific
   `auto_approve` row would override a broad block, which widens.
4. Add an explicit priority column. This is a schema change, and an operator
   who orders rows wrongly gets first-match failures back.

**Recommendation: option 1.** One decision is yours. Under option 1, a tool
matched by any `relay_gated` row can never be auto-approved. When a human
approves it, should the relay cycle run?

- **Yes (recommended):** the request is relay-gated if any matching row is,
  with the smallest `dwell_s`. A misconfigured glob can then close the contact
  for a tool its own row called consent-only, but only after a human pressed
  APPROVE on a request the reader shows as `relay_gated: true`.
- **No:** take the relay settings from one row. `lamp.on` behind a non-gated
  `lamp.*` then returns `APPROVED` while the lamp stays dark.

The diff below writes the recommended answer.

**Implemented here (option 2 only, because it needs no spec text and only
narrows).**

- `airgap.policy.governing_rule` (`src/airgap/policy.py:45`): a matching
  `block` row governs wherever it sits; otherwise the first match. The broker
  (`Broker._current_rule`, `broker.py:879`), the Warden (`_find_rule`,
  `warden.py:314`) and the demo loader use it, so the Warden's snapshot and
  the broker's re-resolution agree.
- `airgap.policy.literal_pattern` (`policy.py:33`): a NEVER row's pattern
  matches the pressed name and no other. Every `*`, `?` and `[` is written as
  a one-character set. An earlier version kept a name that already matched
  itself as written, so NEVER on a tool named `*` stored a row that blocked
  every tool, durably, and `x?` blocked `xa`. A broader row that happens to
  match the name, such as an operator's `db.drop_*`, is no longer edited by a
  NEVER on a tool literally named `db.drop_*`; that tool gets its own
  `db.drop_[*]` row.
- Tests: `tests/test_policy.py:289-403`, including Hypothesis properties that
  `governing_rule` is never more permissive than first match, and that any
  matching block blocks for every row order, Warden verdict and dial.
  `tests/test_broker.py` NEVER cases now expect `block` behind a broader
  `escalate` or `auto_approve` row and for `x[y]`, and expect a NEVER on a
  tool named `*`, `x?` or `db.drop_*` to leave every other tool where it was.
  The NEVER property test asserts the pressed tool is blocked at every dial.
  `tests/test_policy.py::test_literal_pattern_holds_on_metacharacter_dense_names`
  checks, over names drawn from `*?[]!-^\`, that the pattern matches its own
  name and no other.
  `tests/test_warden.py::test_check_policy_and_resolution_see_a_block_behind_a_broader_row`
  covers the Warden side.
- Not implemented until you decide: escalate, `min_dial` and `relay_gated`
  narrowing across all matches, and the relay-cycle question above.

**Proposed diff.** Sibling sweep: DESIGN §12 Q1 ("Stored in `policies` as
`action=block`") stays true; DESIGN D6 is unaffected (narrowing only).
Tickets to reopen: AIR-11 (resolver), AIR-12 (Warden `check_policy`), AIR-9
(NEVER).

````diff
--- a/docs/spec/05-data-model.md
+++ b/docs/spec/05-data-model.md
@@ -1,4 +1,9 @@
-# Data Model — FROZEN CONTRACT v1
+# Data Model — FROZEN CONTRACT v1.1
+
+> **v1.1 (YYYY-MM-DD), held question E-3.** Said nothing about which row
+> governs when several patterns match one tool, so an earlier broader row
+> could shadow a NEVER block, and the answer depended on the order
+> Postgres returned rows in.
 
 Postgres. SQLAlchemy 2.x declarative models in `src/airgap/models.py`, Alembic
 migrations in `migrations/`. SQLite is acceptable for local tests only; nothing
@@ -100,6 +105,21 @@
 tools must not be given `auto_approve`; this is a convention in v1, not an
 enforced constraint, and is tracked as `DESIGN.md` §12 R8.
 
+**More than one row may match a tool, and every matching row narrows.** Any
+matching `block` row blocks. Otherwise, if any matching row is `escalate`, is
+`relay_gated`, or has a `min_dial` the dial has reached, the policy action is
+`escalate`. Only when every matching row permits it is the policy action
+`auto_approve`. The request is relay-gated if any matching row is, and its
+dwell is the smallest `dwell_s` among those rows. The table has no order
+column, and nothing may depend on the order rows are stored or returned in.
+
+A NEVER press writes a `block` row whose `tool_pattern` matches the pressed
+tool name and no other: each `*`, `?` and `[` in the name is written as a
+one-character set (`x[y]` as `x[[]y]`, `db.drop_*` as `db.drop_[*]`), so a
+tool whose name looks like a glob blocks only itself. A row already bearing
+that escaped pattern is edited in place; a broader row that happens to match
+the name, such as `db.drop_*`, is left as it is.
+
 Policy rows are evaluated **after** the Warden and can only narrow its proposal.
 The resolution table:
 
````

---

## E-4. spec/00 and spec/01 disagree on `device_reset`

**What the spec says now.**

- `docs/spec/00-overview.md:56-61`, invariant 2: "`link_lost`, `expired`, and
  `denied`/`device_reset` are not interchangeable, and none of them is 'denied
  with a reason string'." `AGENTS.md:51-55` repeats this.
- `docs/spec/01-serial-protocol.md:161-164`: a reset mid-request "resolves that
  request as `denied` with reason `device_reset`". `docs/spec/04-firmware.md:53-54`
  says the same, as does `docs/DESIGN.md:582` (F3). `docs/spec/05-data-model.md:21`
  has no `device_reset` verdict.
- `docs/spec/03-broker-api.md:70` lists `device_reset` beside `expired` and
  `link_lost`, as if it were a verdict.

**What the code does.** `Broker._on_boot` (`broker.py:652-658` at the base)
resolves the armed request with `Verdict.DENIED`, reason `"device_reset"`,
`decided_by=system`. That matches spec/01, spec/04, spec/05 and F3.

**Realistic risk.** Low at runtime, real for the next implementer. Read
literally, spec/00 says a device reset is *not* a denial with a reason
string, and that invites a sixth verdict. `test_spec_lint` would catch a new
`Verdict` member, but not a dashboard or reader that treats the denial as
something else.

**Options.**

1. Reword spec/00 invariant 2 and the spec/03 row to match the four documents
   that agree.
2. Make `device_reset` its own verdict. That contradicts "a power cycle is a
   denial" in spec/01, spec/04 and DESIGN F3, and changes spec/05, `vocab.py`
   and the code.

**Recommendation: option 1.** A device reset is the one system refusal that
is a denial. Human and system denials are told apart by `decided_by`, not by
the verdict.

**Implemented here.** Nothing; the code is already right.

**Proposed diff.** Sibling sweep: `AGENTS.md` §2 mirrors spec/00, so change it
in the same commit. Tickets: none with a stale criterion (AIR-14 already says
`denied` / `device_reset`).

````diff
--- a/docs/spec/00-overview.md
+++ b/docs/spec/00-overview.md
@@ -4,6 +4,10 @@
 `vocab.py` added to the layout. AIR-1 stubs "the modules named in `spec/00`" and
 must also demonstrate `import airgap.vocab`, which wave 1 could not do while the
 frozen overview did not name the file.
+**v1.2 (YYYY-MM-DD), held question E-4:** invariant 2 called a device
+reset a peer of `link_lost` that is not "denied with a reason string",
+while `spec/01`, `spec/04`, `spec/05` and `DESIGN.md` F3 all record it as
+exactly that. Reworded to match them.
 **Owner:** Tomiwa Aluko
 
 ## What this is
@@ -56,9 +60,11 @@
 2. **Fail closed, with the right verdict.** Loss of serial, broker crash,
    timeout, device reset, and unparseable frames all leave the relay **open** and
    release every blocked caller with a refusal. The *verdict* recorded differs and
-   the distinction matters for the audit trail: `link_lost`, `expired`, and
-   `denied`/`device_reset` are not interchangeable, and none of them is "denied
-   with a reason string" (`spec/05`).
+   the distinction matters for the audit trail: `link_lost` and `expired` are
+   verdicts in their own right and are never `denied` with a reason string
+   (`spec/05`). A device reset is the one system refusal that *is* a denial:
+   verdict `denied`, reason `device_reset`, `decided_by=system`, because a power
+   cycle is a denial and never a resumption (`spec/01` rule 5).
 3. **The autonomy dial is read-only to software.** The firmware reports `A0`;
    nothing in the system can set it. This is the point of the dial.
 4. **The Warden cannot approve what the policy engine blocks.** Deterministic
--- a/docs/spec/03-broker-api.md
+++ b/docs/spec/03-broker-api.md
@@ -67,7 +67,7 @@
 |---|---|---|
 | `human` | Supervisor, after Rule 4a | in-process |
 | `policy` / `warden_auto` | Policy engine, after resolution | in-process |
-| `system` (`expired`, `link_lost`, `device_reset`) | Broker timers and the Supervisor's safe state | in-process |
+| `system` (verdicts `expired`, `link_lost`; `denied` with reason `device_reset`) | Broker timers, the Supervisor's safe state, and the device's `boot` event | in-process |
 
 ### Token scopes
 
--- a/AGENTS.md
+++ b/AGENTS.md
@@ -51,8 +51,9 @@
 2. **Fail closed, with the right verdict.** Lost serial link, crashed broker,
    timeout, device reset, and unparseable frames all leave the relay **open** and
    release every blocked caller with a refusal. The *verdict* recorded differs and
-   the distinction matters: `link_lost`, `expired`, and `denied`/`device_reset`
-   are peers, and none of them is "denied with a reason string" (`spec/05`).
+   the distinction matters: `link_lost` and `expired` are verdicts, never
+   "denied with a reason string" (`spec/05`). A device reset is a denial:
+   verdict `denied`, reason `device_reset`, `decided_by=system`.
 3. **The autonomy dial is read-only to software.** Firmware reports `A0`. Nothing
    in the system can set it. That is the entire point of having a physical dial.
 4. **The policy engine can only narrow the Warden's verdict.** See the resolution
````

---

## I-9. An auto-approval's LCD replaced the armed request's text

**What DESIGN says now.** `docs/DESIGN.md:608`: an auto-approved request shows
"action, briefly" on the LCD, with the LED off and unchanged. `:624-625`:
"Auto-approvals are visually silent. LCD only." `:645-648`: the LCD never
carries the only copy of a distinction. No spec document mentions the
auto-approve LCD.

**What the code did at the base.** `Broker._decide` (`broker.py:515-530`) sent
`lcd(l1=tool_name)` on every auto-approval, whatever else was on screen. The
broker never writes an idle, `APPROVED` or `DENIED` screen, so "briefly" was
never true either: the text stayed until the next LCD write.

**Realistic risk.** Moderate, and an agent can trigger it without any Z2
compromise once the auto-approve envelope is not empty. With request A armed
and the flag up, an auto-approved B repaints the LCD with B's tool name. The
human sees B's name, presses APPROVE, and approves A. For a high-risk A, the
short code the human needs to cross-check against the reader is gone. With a
glob in the envelope (`fs.read_*`), the agent picks 16 characters of the
replacement text. There was a second route: spec/02 Rule 3 drops a third LCD
frame within a second, so two auto-approvals just before an arm got A's own
LCD dropped, leaving B's name on screen under A's flag.

**Options.**

1. Skip the auto-approve LCD while any request is armed, queued or still in
   triage, or while spec/02 Rule 3 would queue the frame rather than write it,
   and hold arming one LCD window (1 s) after any auto-approve LCD write. This
   stays inside DESIGN §9 and spec/02 Rule 3.
2. Show it briefly, then restore the armed display. A press during the window
   still binds to a request the screen does not describe.
3. Never write an auto-approve LCD. This drops a row of DESIGN §9.

**Recommendation: option 1.** The screen must never describe a request other
than the one a press would approve. The 1 s hold can delay an arm, and so
NF1's 500 ms target, only when an auto-approval wrote the LCD while nothing
else was pending.

**Implemented here.** `Broker._show_auto_approved` (`broker.py:586`),
`LCD_WINDOW_S = 1.0` (`broker.py:69`), and `Supervisor.can_write_now`
(`supervisor.py:189`), a read-only query the LCD is sent only under. A frame
Rule 3 queues is written on some later send or tick, after whatever ran in
between, so a hold timed from the send did not cover it: a queued LCD could
be written once a request had armed, the arm's own LCD could then be the
third in a second and be dropped, and a send that first wrote the queue
could outlast the hold. Sent only when it is written at once, the frame
reaches the port before anything else runs. Tests in `tests/test_broker.py`:
`test_auto_approve_never_repaints_the_lcd_of_an_armed_request`,
`..._while_a_request_is_queued`, and
`test_auto_approve_lcd_writes_cannot_crowd_out_the_next_arm_display`. Each
fails against the base code. The crowding test also fails with the guard
alone, without the hold.
`test_auto_approve_lcd_over_the_global_rate_is_skipped_not_written_later`,
`test_auto_approve_lcds_drained_late_cannot_crowd_out_the_arm_display` and
`test_auto_approve_lcd_cannot_land_after_an_arm_made_during_its_send` cover
the queue; each fails with the guard and the hold alone.
`test_auto_approve_sends_no_led_flag_tone_relay_or_arm` still shows the LCD
on an idle device. One accepted remainder: during a
relay-gated dwell, after the human has approved, an auto-approval may repaint
the LCD. No press can bind then, because the approve is consumed and the
request already resolved.

**Proposed diff (clarification only; the code needs no edit to be
contract-consistent).**

````diff
--- a/docs/DESIGN.md
+++ b/docs/DESIGN.md
@@ -605,7 +605,7 @@
 | System state | LED | Flag | Tone | LCD |
 |---|---|---|---|---|
 | Idle, no pending request | off | down | — | `AIRGAP READY` / dial level |
-| **Auto-approved** | **off — unchanged** | down | — | action, briefly |
+| **Auto-approved** | **off — unchanged** | unchanged | — | action, briefly, and only while no request is armed, queued or in triage and the frame can be written at once; otherwise nothing |
 | Pending, low risk | amber | up | `alert` ×1 | action / blast radius |
 | Pending, high risk | red | up | `alert` ×3 | short code + `SEE READER` |
 | Approved by human | green, 2 s | down | `ok` ×2 | `APPROVED` |
@@ -623,6 +623,13 @@
   principle exists to prevent.
 - **Auto-approvals are visually silent.** LCD only. If the device lights up for
   things nobody needs to see, the signal that matters gets discounted.
+- **An auto-approval never repaints a request a human is deciding.** With the
+  flag up for request A, an LCD naming auto-approved B binds a press to A while
+  the screen describes B. And because `spec/02` Rule 3 drops a third LCD frame
+  within a second, arming waits one second after an auto-approval's LCD write,
+  so the armed request's own display is never the frame dropped. An
+  auto-approval's LCD that Rule 3 would queue is not sent at all: written
+  later, it could land on a request armed in the meantime.
 - **The device alerts once per request; it never nags.** A pattern may contain
   several beeps (`alert` ×3 is one alert), but the device does not re-alert on a
   timer. A device that keeps beeping gets muted, and a muted safety device is
````

---

## L-1. Request bounds: nesting depth 32, 64 KiB record, 256 KiB body

**What the spec says now.** `docs/spec/03-broker-api.md:35-38` and
`:132` give `tool_args` as an object; `docs/spec/05-data-model.md:18` stores it
verbatim in `jsonb`. No size or depth bound is stated.

**What the code does.** `MAX_TOOL_ARGS_DEPTH = 32`, `MAX_RECORD_BYTES = 64 KiB`,
`MAX_BODY_BYTES = 256 KiB` (`broker.py:71-73`), enforced by `ApprovalIn`
(`:214-274`) and the `_BodyLimit` middleware (`:1268-1311`). Commits
`d08b065`, `9671d26` and `c43ad14` record why: each bound sits below a reader
that otherwise faulted, and a fault was a Rule 5 trip that released every
pending request as `link_lost`. Separately, at the base `mcp_server.py:155` called
`raise_for_status()`, so a `413` or a `429` reached the agent as a tool
*error* rather than spec/03's single `DENIED:` text block.

**Realistic risk.** For the bounds, availability only: a legitimate 100 KiB
argument (a long email body, a migration script) is refused, which fails
closed. Without them, one oversized request could put the whole broker into
the safe state. For the MCP error, an actor reads a tool error as transient
and retries, which is the opposite of what a refusal should cause.

**Options.** Ratify as-is; raise the bounds; make them configurable.
Configurable bounds tempt someone to raise one above a reader.

**Recommendation: ratify the current values and the `DENIED:` rule.**

**Implemented here.** `_REFUSALS` and the non-success mapping in
`src/airgap/mcp_server.py:32,163`: `413` becomes `DENIED: invalid request: too
large to record`, `429` becomes `DENIED: rate limited`, and anything else
becomes `DENIED: broker refused the request (HTTP n)`. A success status whose
body is not a JSON verdict, such as a `204`, becomes `DENIED: (no reason
given)`; parsing it raised. Tests in `tests/test_mcp_server.py`
(`test_rate_limited_call_...`, `test_oversized_call_...`,
`test_any_other_broker_refusal_...`,
`test_a_success_status_without_a_json_verdict_...`) fail against the base
code. This is consistent with spec/03 as written ("Returns a single
text block"), so it needed no edit.

**Also implemented here: a bound on `tool_name`.** `MAX_TOOL_PATTERN_BYTES =
1 KiB` (`broker.py:74`), checked by `ApprovalIn._blockable_name`
(`broker.py:233`) on the escaped pattern a NEVER would store, in UTF-8, so a
`*`, `?` or `[` counts three bytes. `policies.tool_pattern` is a btree primary
key, and PostgreSQL refuses an entry over 2704 bytes: a tool name of a few KB
of incompressible text made its NEVER row unstorable ("index row size 4016
exceeds btree version 4 maximum 2704 for index policies_pkey"), so the block
held only until the next restart. The refusal is a `422` with "too large to
record", which the MCP server already maps to a `DENIED:` text. Tests:
`tests/test_broker.py::test_largest_blockable_tool_name_passes_the_boundary`,
`::test_a_tool_name_whose_never_row_cannot_be_stored_is_refused`, and, against
real Postgres,
`tests/test_seed_demo.py::test_the_longest_accepted_tool_name_has_a_storable_never_row`,
which also shows the 4000-byte row failing. The 64 KiB boundary test no longer
covers `tool_name`, which has this tighter bound instead.

````diff
--- a/docs/spec/03-broker-api.md
+++ b/docs/spec/03-broker-api.md
@@ -1,4 +1,8 @@
-# Broker API — FROZEN CONTRACT v1.1
+# Broker API — FROZEN CONTRACT v1.2
+
+> **v1.2 (YYYY-MM-DD), held limits L-1.** Ratified the request bounds the
+> broker already enforces, and said that every refusal reaches the actor as
+> a `DENIED:` text block.
 
 > **v1.1 (2026-08-23), plan review I3.** Added the `ui_ro` scope. The terminal
 > reader would otherwise have held a token that can rewrite the policy table.
@@ -98,6 +102,17 @@
 - `POST /request_approval` requires `Content-Type: application/json` and rejects
   any request carrying an `Origin` header — no legitimate agent sends one, and it
   closes the simple-cross-origin path.
+- A `POST /request_approval` body over **256 KiB** is refused with `413` before
+  it is parsed. A request whose `actor`, `tool_name`, `tool_args` and
+  `justification` exceed **64 KiB** in `spec/05` canonical JSON, whose
+  `tool_name` exceeds **1 KiB** in UTF-8 once each `*`, `?` and `[` is
+  written as a one-character set (so its NEVER row fits the key), whose
+  `tool_args` nest objects or arrays deeper than **32** (the top-level object
+  is depth 1), or that carries a non-finite number, or a C0 control character
+  or text that is not valid Unicode in any string, is refused with `422`. A
+  refused request is never created, audited or armed, and touches no other
+  request. The bounds sit below every reader of `tool_args`, so nothing
+  accepted can fault the broker later.
 - The dashboard is a browser and **does** send `Origin`, so `ui`-scope routes
   check it against an allowlist instead of rejecting it, and `PUT /policies`
   additionally requires a double-submit CSRF token. v1.1's blanket `Origin`
@@ -138,6 +153,10 @@
 ```
 
 Returns a single text block: `"APPROVED: <reason>"` or `"DENIED: <reason>"`.
+Every refusal by the broker -- invalid or oversized arguments, the rate limit,
+or any other non-success status -- is returned as `DENIED: <reason>`, never as
+a tool error, which an actor would read as transient and retry. So is a
+success status whose body is not a JSON verdict.
 
 The description matters more than usual — it is the only thing telling the actor
 agent to call this *before* acting rather than after. Do not shorten it.
````

---

## L-2. NEVER does not survive a restart

**What DESIGN says now.** `docs/DESIGN.md:730-732` (§12 Q1, resolved): "Yes,
persists. T4 depends on it ... Stored in `policies` as `action=block`."
`docs/DESIGN.md:127` (T4): NEVER blocks the class persistently, "Always".

**What the code did at the base.** `_block_tool` (`broker.py:838-864`)
changed only the in-memory list built at `broker.py:310-319`.
`scripts/run_broker.py:123-130` read `policies` once at startup and never
wrote it. After any broker restart, every NEVER was forgotten.

**Realistic risk.** High for T4. A crash, a deploy, or the restart-on-fault
loop that Rule 5 invites all quietly revive every class a human rejected.

**Recommendation: write NEVER through to `policies`, as Q1 decided.**

**Implemented here (consistent with Q1 and the spec/05 table as written).**

- `Broker(..., on_policy_write=...)` and `create_app(..., on_policy_write=...)`
  (`broker.py:317,1404`). `_block_tool` (`broker.py:956`) applies the block in
  memory. `_apply_supervisor_resolve` (`broker.py:772`) then applies the
  human's verdict, refuses every queued request the block now covers
  (`_resolve_blocked_queue`, `broker.py:916`), and only then stores the block
  (`_persist_block`, `broker.py:987`), so a slow or failing store never holds
  the pressed request's caller. The press writes only its own block. A write
  the store refuses is logged and retried from `pump` every
  `POLICY_WRITE_RETRY_S` (5 s) until it is taken (`_write_blocks`,
  `broker.py:998`); each block is tried on its own, so one the store can
  never take does not keep any other from being stored, as it did when the
  loop returned at the first refusal. The block holds in memory meanwhile,
  and nothing the store does can delay or undo it.
- An unstored block is visible only in the log: each refusal is logged with
  its traceback, then one `ERROR` line names every block still unstored and
  says a restart would lose it. spec/03 fixes the `/health` body, so no field
  was added; the proposed wording is below.
- `scripts/run_broker.py:135` `policy_writer(factory)`: one
  `INSERT ... ON CONFLICT (tool_pattern) DO UPDATE` per row, `updated_by =
  "system"`. A missing row is inserted whole; a stored row changes only
  `action`, `updated_at` and `updated_by`, because the broker's copy of its
  other columns was read at startup and may be stale. Wired at
  `run_broker.py:311`. The write runs on the event loop inside the press,
  before the disarm is sent, so its transaction sets `lock_timeout = 100ms`
  and `statement_timeout = 250ms` (`set_config(..., true)`, local to that
  transaction). A row lock held elsewhere froze the loop there; now the write
  fails and is retried. The bound is per write, so a `pump` retry of k
  unstored blocks can hold the loop for up to k times 250 ms. Opening a new
  connection is not covered by either timeout; see "Found along the way".
- `scripts/seed_demo.py` `seed_policies` inserts only rows the table lacks
  (`ON CONFLICT DO NOTHING`), so a re-run cannot put a NEVER back to
  `escalate`.
- Tests: `tests/test_broker.py::test_never_is_written_through_once_it_already_blocks`
  (new row, and an in-place edit that keeps `relay_gated` and `min_dial`),
  `::test_a_failed_never_write_still_blocks_the_tool_until_restart` (the
  block holds while the store refuses it),
  `::test_a_failed_never_write_is_retried_until_the_store_takes_it`,
  `::test_a_never_the_store_always_refuses_cannot_stop_later_nevers_persisting`,
  `::test_never_records_the_verdict_before_the_write_through_runs`,
  `::test_a_queued_duplicate_of_a_never_pressed_tool_never_arms`,
  `::test_a_queued_duplicate_is_still_refused_when_its_refusal_cannot_be_audited`
  and `::test_a_never_press_that_failed_to_record_cannot_make_a_later_deny_never`.
  Against real Postgres:
  `tests/test_seed_demo.py::test_a_written_never_block_survives_a_restart_behind_a_broader_row`
  (reloaded in both orders), `::test_rerunning_the_seed_keeps_a_persisted_never_block`,
  `::test_never_from_a_broker_with_a_stale_table_keeps_the_stored_settings`
  `::test_an_out_of_range_edit_cannot_stop_never_surviving_a_restart`,
  `::test_a_never_write_behind_a_held_row_lock_fails_fast_and_a_retry_stores_it`
  (SQLSTATE `55P03`), `::test_the_statement_timeout_bounds_a_never_write_on_its_own`
  (`57014`) and `::test_the_longest_accepted_tool_name_has_a_storable_never_row`.
  `::test_live_broker_wires_the_policy_write_through` checks the production
  wiring, both timeouts and the `ON CONFLICT` clause.
- Deliberately not done: storing dashboard `PUT` edits. That waits for E-2's
  audit event, as explained there.

**Proposed wording for an unstored block in `/health`**, for a human to apply
if wanted. It is not in the spec/05 diff below and needs no code beyond
reporting `len(Broker._unwritten_blocks)`:

````diff
--- a/docs/spec/03-broker-api.md
+++ b/docs/spec/03-broker-api.md
@@ -115,7 +115,12 @@
 
 ### `GET /health`
 
-`{"ok": true, "link": "up"|"down", "pending": 2}`
+`{"ok": true, "link": "up"|"down", "pending": 2, "unstored_blocks": 0}`
+
+`unstored_blocks` counts NEVER blocks that hold in the running broker but
+that the `policies` table has not yet stored; a restart would lose them. The
+broker retries each until it is stored. `ok` is `false` while it is above
+zero.
 
 ## MCP tool contract
 
````

````diff
--- a/docs/spec/05-data-model.md
+++ b/docs/spec/05-data-model.md
@@ -1,4 +1,7 @@
-# Data Model — FROZEN CONTRACT v1
+# Data Model — FROZEN CONTRACT v1.1
+
+> **v1.1 (YYYY-MM-DD), held limits L-2.** `DESIGN.md` §12 Q1 decided that
+> NEVER persists; this table did not say how.
 
 Postgres. SQLAlchemy 2.x declarative models in `src/airgap/models.py`, Alembic
 migrations in `migrations/`. SQLite is acceptable for local tests only; nothing
@@ -100,6 +103,14 @@
 tools must not be given `auto_approve`; this is a convention in v1, not an
 enforced constraint, and is tracked as `DESIGN.md` §12 R8.
 
+A NEVER press upserts its `block` row into this table with
+`updated_by = 'system'`, so it survives a broker restart (`DESIGN.md` §12
+Q1). On a row the table already holds it changes only `action`,
+`updated_at` and `updated_by`, because the broker's copy of the other
+columns may be stale. The block takes effect in the running broker first; a
+failed write is logged and retried until it is stored. Nothing that seeds
+this table rewrites a row it already holds.
+
 Policy rows are evaluated **after** the Warden and can only narrow its proposal.
 The resolution table:
 
````

---

## L-3. The inbound rate limit is keyed per actor

**What the spec says now.** `docs/spec/03-broker-api.md:155`: "6/min per
`tool_name` per actor". `docs/DESIGN.md:669` (NF12) says the same.
`docs/DESIGN.md:127` (T4) promises "rate limit and dedup"; dedup is not
specified anywhere and not implemented.

**What the code does.** `Broker._rate_limited` and `_note_rate`
(`broker.py:840-846`) key on `(tool_name, actor)`. `actor` is a field of the
request body (`ApprovalIn.actor`, `broker.py:220`), chosen by the caller. The
MCP server mints a random `mcp/<8 hex>` actor per process
(`mcp_server.py:69`).

**What that lets an `agent` token holder do.** Anyone who can read the MCP
server's environment, which DESIGN treats as reachable by a co-resident
agent, can send unlimited requests by varying `actor`, or `tool_name` where
the policy doesn't care. An honest MCP client that restarts its server on
errors also gets a fresh actor each time. Each request:

- costs a Warden call, which runs one at a time on a single worker, so a flood
  delays triage for every legitimate request (and costs API spend);
- adds a request row that is never pruned, plus a rate-table entry;
- joins the FIFO, so the human gets one alert per request (alert fatigue, the
  muted-device failure §9 warns about), and legitimate requests sit behind it
  for up to the 30 min expiry;
- competes with the wire drain and the watchdog for the event loop (see L-4).

It cannot approve anything. Every request still needs a press or the policy
envelope, and a token holder already reaches `POST /request_approval`.
Availability, alert fatigue and T4 are what break.

**Options.**

1. Key per `tool_name` only. Honest agents sharing a tool share 6/min, and a
   renamed tool still gets through.
2. Keep the per-actor row and add an overall ceiling plus a pending cap, both
   refused with `429` before triage.
3. Key per token. There is one `agent` token, so this is the same as an
   overall ceiling.
4. Leave it.

**Recommendation: option 2, with 30/min overall and 20 pending.** DESIGN R6
already alerts at a queue depth of 5, and one human with one device cannot
decide anything like 30 a minute. Also drop "dedup" from T4 unless you want
to specify it.

**Implemented here.** Nothing; these are new contract values.

````diff
--- a/docs/spec/03-broker-api.md
+++ b/docs/spec/03-broker-api.md
@@ -1,4 +1,9 @@
-# Broker API — FROZEN CONTRACT v1.1
+# Broker API — FROZEN CONTRACT v1.2
+
+> **v1.2 (YYYY-MM-DD), held limits L-3.** The inbound limit was keyed on
+> `actor`, a string the caller supplies, so any `agent` token holder could
+> pass it by varying that string. Added a ceiling and a cap no caller-chosen
+> value can split.
 
 > **v1.1 (2026-08-23), plan review I3.** Added the `ui_ro` scope. The terminal
 > reader would otherwise have held a token that can rewrite the policy table.
@@ -153,6 +158,8 @@
 | Relay dwell window | `policies.dwell_s`, default 60 s | the actuation window; there is no completion signal from the actor |
 | Arming dead time | 2 s, plus `btns == 0` observed | stops a press binding to a request the human never read |
 | Inbound request rate | 6/min per `tool_name` per actor | an agent retry loop must not be able to flood the queue |
+| Inbound ceiling | 30/min across every actor and tool, then `429` | `actor` is caller-supplied, so the row above alone bounds nothing a token holder cannot rename |
+| Pending cap | 20 requests awaiting a verdict, then `429` | bounds the queue, Warden calls and memory; refused before triage |
 | Ack timeout, device | 100 ms | see [`01-serial-protocol.md`](01-serial-protocol.md) |
 | Link loss | 3000 ms without a tick | safe state, all pending → `link_lost` |
 
--- a/docs/DESIGN.md
+++ b/docs/DESIGN.md
@@ -124,7 +124,7 @@
 | **T1** | Agent genuinely misjudges: it believes a destructive action is correct | Human sees the action and its blast radius and can deny | Z2 intact. The rendering the human reads comes *from* Z2 — see N-T2 and the truncation note below |
 | **T2** | Prompt injection from Z5 drives the agent to attempt an unauthorised action | Injected text can make the agent *ask*; it cannot make a human *press* | Always, for escalated requests. **Not** for auto-approved ones — see N-T7 |
 | **T3** | Approval **input** spoofed or auto-clicked by code in the agent's environment | The buttons are on separate hardware with no software path. The verdict `decided_by=human` is settable only by the Supervisor after the Rule 4 interlock passes, and is unreachable over HTTP (D11) | Z2 intact |
-| **T4** | Runaway retry loop hammering the same action | Broker-side rate limit and dedup on `/request_approval` (not the serial rate limits, which throttle device frames); `NEVER` button blocks the class persistently | Always |
+| **T4** | Runaway retry loop hammering the same action | Broker-side rate limit, global ceiling and pending cap on `/request_approval` (not the serial rate limits, which throttle device frames); `NEVER` button blocks the class persistently | Always |
 | **T5** | Agent argues the Warden into granting broader authority | Deterministic policy resolves after the Warden and may only narrow (D6) | Always — this is the one guarantee that survives a fully compromised Z3 |
 | **T6** | Decision record edited by application code, an ORM bug, or a non-superuser | Hash chain plus DB-level UPDATE/DELETE rejection | **Not** against a Z2 superuser, who can drop the trigger and recompute the chain. See D9 |
 | **T7** | USB cable pulled while a request is pending | Bus-powered device loses power, relay coil de-energises, contact opens with no code running | Always, for cable pull specifically |
@@ -666,7 +666,7 @@
 | NF11 | Relay lease renewal / expiry | `relay_renew` every 3 s, expire at 10 s, **fixed not tunable** | D8; bounds F2. Three missed renewals before expiry |
 | NF13 | Relay dwell window | `policies.dwell_s`, default 60 s | D8b. The actuation window; there is no completion signal from the actor |
 | NF14 | MCP caller release | at verdict, not at dwell end | An agent must not wait 60 s for a lamp |
-| NF12 | Inbound request rate limit | 6/min per `tool_name` per actor, then reject | T4; the serial rate limits do not bound this |
+| NF12 | Inbound request rate limit | 6/min per `tool_name` per actor; 30/min overall; 20 pending; then reject | T4; the serial rate limits do not bound this, and `actor` is caller-supplied |
 
 ---
 
````

---

## L-4. Late dead-link detection versus a stuck drain

**What the spec says now.** `docs/spec/02-supervisor.md:151`, Rule 5: "No
`tick` event for 3000 ms" enters the safe state. Rule 5 lists its triggers;
a stalled host is not one of them.

**What the code does.** Since `3cf70d2` (F-1), the watchdog counts ticks that
have *arrived* at the transport (`Supervisor.check_watchdog` and
`_note_arrived_ticks`, `supervisor.py:317-364`; `SerialTransport.poll_ticks`,
`transport.py:184-192`). It no longer counts ticks the wire drain has handled
(`serve_link`, `supervisor.py:307-315`).

**The trade-off.**

- Counting *handled* ticks: anything that delays the drain, such as a request
  flood (L-3), releases the armed request as `link_lost` while the device is
  fine. This is F-1, and an agent token holder could trigger it on purpose.
- Counting *arrived* ticks, as today: if the drain wedges while the host loop
  keeps reading the port, the link looks healthy indefinitely. No press,
  approve or deny, is handled, the armed request waits out its 30 min expiry
  and is recorded `expired`, and `/health` says `up`. Separately, the
  watchdog itself runs only when the host loop gets a turn, so a starved loop
  detects a genuinely dead device later than 3 s.

**Realistic risk.** Low for safety, moderate for availability. A wedged drain
cannot close the relay: closing needs a handled press. A press handled late
is refused by condition 5's host-time proof. Relay cycles are timed by the
host loop and end on dwell, and the device lease (10 s) and passive power
loss cover the rest. The costs are a human's DENY going unhonoured (the
caller stays blocked and cannot act anyway), a misleading `expired` verdict,
and no signal to the operator.

**Options.**

1. Keep the current behaviour and document it as a failure mode (F15).
2. Add a drain-progress trigger: ticks still arriving for N seconds while none
   is handled leads to the safe state. This needs a Rule 5 edit, and until
   L-3's ceiling exists a flood could trigger it on purpose, which brings
   F-1 back.
3. Expose drain lag in `/health`. spec/03 fixes `/health` to
   `{"ok", "link", "pending"}`.

**Recommendation: option 1 now, and option 2 with N = 15 s once L-3 is in.**
The ceiling removes the flood that forces this choice. After that, a drain
that hasn't moved for five times the silence bound is a fault, not load.

**Implemented here.** Nothing. Option 2 needs Rule 5 text, and it lives in
the `supervisor.py` watchdog next to the ping logic another agent is changing.

DESIGN §8, now:

````diff
--- a/docs/DESIGN.md
+++ b/docs/DESIGN.md
@@ -590,6 +590,7 @@
 | F11 | Clock skew, device vs host | — | `t` fields misaligned | Host timestamps authoritatively; device `t` is diagnostic | None |
 | F12 | Dashboard or a local process attempts to resolve a request | No such route exists | 404. Nothing to reject because nothing accepts | D11 — the endpoint was removed, not hardened | None while Z2 is intact; void under N-T2 |
 | F13 | Host stops renewing mid-dwell (GC pause, load) | `lease_expired` | Contact opens early. Verdict stays `approved`; the actuation window was cut short | Renew at 3 s against a 10 s lease — three missed renewals before expiry | Actor is not told the window closed early. D10 gives it no channel |
+| F15 | Wire drain wedged while the port is still read | Not detected: the watchdog counts ticks that have *arrived* (F-1 fix), so the link looks up | Presses, approve and deny alike, are not handled; the armed request waits for expiry; `/health` says `up` | Relay cycles are host-timed and end on dwell; a press handled late is refused by condition 5's 30 s proof; expiry bounds the wait | Availability, and the verdict reads `expired` instead of a fault. Counting *handled* ticks instead would let a request flood release requests as `link_lost` (F-1) |
 | F14 | `lease_expired` arrives with no armed request | Event handler | Audited, contact confirmed open, nothing else touched | Rule 4c scoping | None — the earlier bug where a stray event could deny a queued request is closed |
 
 F10 and F2 deserve emphasis. F10 because a welded relay defeats G4 invisibly. F2
````

spec/02 Rule 5, only after L-3 is accepted:

````diff
--- a/docs/spec/02-supervisor.md
+++ b/docs/spec/02-supervisor.md
@@ -153,6 +153,10 @@
 - Three consecutive unparseable lines
 - An ack timeout on a `relay` command
 - Unhandled exception anywhere in the broker process
+- Ticks have kept arriving for **15 000 ms** while none was handled (the wire
+  drain is wedged). Deliberately five times the silence bound, and only
+  sound once the `spec/03` inbound ceiling bounds how long a request flood
+  can hold the drain
 
 **Safe state** is: relay open, LED red, flag up, lease renewal stopped, and all
 pending requests resolved with **`verdict="link_lost"`** — a first-class verdict
````

---

## Found along the way

- **NEVER on a tool name with glob characters did not block that tool**
  (`x[y]` blocked `xy`). Fixed under E-3 with `literal_pattern`. The first
  fix kept any name that matched itself, so NEVER on a tool named `*` stored a
  row that blocked every tool, durably. Every `*`, `?` and `[` is now escaped.
- **The live broker loaded `policies` in no fixed order**
  (`scripts/run_broker.py:127`), so first-match precedence could change from
  one restart to the next. Blocks no longer depend on it. The rest waits for
  E-3 option 1.
- **Dashboard edits are not stored** and disappear on restart. That includes
  a dashboard block, which makes it a fail-open. Deferred to E-2 so that no
  widening edit becomes durable before it is audited.
- **`PolicyUpdate.min_dial` and `dwell_s` were unbounded integers** against
  `smallint` columns. That was not harmless while edits stayed in memory: a
  NEVER pressed on an edited row carried the value into the write-through,
  Postgres refused it, and after a restart the tool was back on its stored
  row, `auto_approve` included. Now refused with `422` (E-2, L-2).
- **A request queued before a NEVER still armed** after the dead time, and an
  APPROVE press on it approved the refused tool. A NEVER now refuses every
  queued request the block covers, as `denied` by `policy` with
  `policy_override` (`escalate` to `block`) audited first, and the queue is
  checked again before each arm. A request still in triage was already
  re-resolved against the current table. An edit to `block` is seen only at
  that check before the next arm: an earlier version refused queued requests
  inside the `PUT` handler, and spec/03 lets no HTTP surface resolve a
  request. The caller is still released, once the armed request resolves
  (`tests/test_broker.py::test_a_queued_request_blocked_by_a_policy_edit_never_arms_and_is_released`).
- **One NEVER the store could never take stopped every later NEVER from
  being stored**: the retry loop returned at its first refusal. Each block is
  now tried on its own, and `tool_name` is bounded so a NEVER row always fits
  the primary key (L-1, L-2).
- **The NEVER write could freeze the event loop** on a row lock held
  elsewhere, inside the press and before the disarm. It now runs with
  `lock_timeout` and `statement_timeout` and is retried (L-2).
- **`scripts/seed_demo.py` printed "no auto_approve rows; relay_gated is
  escalate"** whatever the table held, although seeding now only inserts
  missing rows. It now reads the table back and prints its `auto_approve`
  rows and each `relay_gated` row with its action.
- **Re-running `scripts/seed_demo.py` reverted a stored NEVER** by merging its
  rows over the table. It now inserts only missing rows (L-2).
- **A NEVER press whose `resolved` row failed to record stayed marked
  NEVER**, so the next plain DENY on that request blocked the tool. Each
  audited press now replaces the last one's mark.
- **Open: an edit to `block` does not withdraw the armed request** for that
  tool; the human can still approve it at the device. This is also true on
  `main`. Withdrawing it needs a disarm path and a verdict for the withdrawn
  request that no contract defines yet.
- **Open, once `PUT` edits are stored: a later `PUT` on a pattern must cancel
  that pattern's pending NEVER retry.** Today `PUT` edits live in memory only,
  so a retry that stores `block` after a later edit to the same pattern only
  narrows what a restart loads. With stored edits it would overwrite the newer
  edit in the table (E-2).
- **Open: opening a database connection has no timeout.** `lock_timeout` and
  `statement_timeout` bound the NEVER write once connected. A Postgres that
  accepts the TCP connection and then stalls (a paused container, for
  example) can still hold the event loop while a new pooled connection is
  opened. Bounding it needs a connect or socket timeout on the writer's
  engine (`models.engine()` passes none), or the write moved off the loop.
- **`tests/test_watch.py::test_live_run_keeps_long_tool_args_and_literal_markup`
  failed about 12% of runs.** It counted every `W` in the rendered output, and
  the random short code's alphabet contains `W` (1 - (31/32)^4 ≈ 12%). Fixed by
  discounting the short code's `W`s. Verified by forcing a `W` short code: the
  test fails before the fix and passes after.
