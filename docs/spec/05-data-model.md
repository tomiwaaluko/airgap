# Data Model — FROZEN CONTRACT v1.1

> **v1.1 (2026-12-22), held questions E-2, E-3 and L-2.** E-2: `DESIGN.md`
> N-T8 and R7, and AIR-13, require policy edits to be audited, and this table
> had no event to record one. Added `policy_changed`. E-3: said nothing about
> which row governs when several patterns match one tool, so an earlier
> broader row could shadow a NEVER block, and the answer depended on the
> order Postgres returned rows in. L-2: `DESIGN.md` §12 Q1 decided that NEVER
> persists; this table did not say how.

Postgres. SQLAlchemy 2.x declarative models in `src/airgap/models.py`, Alembic
migrations in `migrations/`. SQLite is acceptable for local tests only; nothing
may depend on SQLite-specific behaviour.

## `requests`

The record of something an agent wanted to do.

| Column | Type | Notes |
|---|---|---|
| `id` | `char(8)` PK | lowercase hex, matches `arm.req` on the wire |
| `created_at` | `timestamptz` | server default `now()` |
| `resolved_at` | `timestamptz` NULL | |
| `actor` | `text` | agent identity string, e.g. `claude-code/session-4f2a` |
| `tool_name` | `text` | the tool the actor wanted to call |
| `tool_args` | `jsonb` | verbatim arguments |
| `justification` | `text` | the actor's stated reason |
| `risk_class` | `text` | `low` / `medium` / `high` / `blocked` |
| `verdict` | `text` NULL | `approved` / `denied` / `expired` / `link_lost`. These are peers: a timeout is `expired`, a dropped link is `link_lost`, neither is `denied` with a reason string |
| `decided_by` | `text` NULL | `human` / `policy` / `warden_auto` / `system`. **`human` is written only by the Supervisor after the Rule 4 interlock** (`spec/02` 4a); the HTTP layer rejects it |
| `reason` | `text` NULL | human-readable |
| `dial_at_decision` | `smallint` NULL | autonomy level when decided |
| `latency_ms` | `integer` NULL | created_at → resolved_at |

Index on `(created_at desc)` and on `(tool_name, verdict)`.

## `warden_assessments`

One per request that reached the Warden. Kept separate so the LLM's reasoning is
auditable independently of the outcome.

| Column | Type | Notes |
|---|---|---|
| `id` | `bigserial` PK | |
| `request_id` | `char(8)` FK → `requests.id` | |
| `model` | `text` | exact model id used |
| `risk_class` | `text` | what the Warden proposed |
| `reversible` | `boolean` | |
| `blast_radius` | `text` | free text, e.g. `412 rows` |
| `injection_suspected` | `boolean` | |
| `reasoning` | `text` | the Warden's own words |
| `tool_calls` | `jsonb` | what it looked up before deciding |
| `latency_ms` | `integer` | |
| `created_at` | `timestamptz` | |

## `audit_log`

Append-only, hash-chained. **Nothing may UPDATE or DELETE this table.** Enforced
with a Postgres rule/trigger in the migration, not just by convention.

| Column | Type | Notes |
|---|---|---|
| `seq` | `bigserial` PK | |
| `at` | `timestamptz` | |
| `event` | `text` | `request_created`, `warden_verdict`, `policy_override`, `policy_changed`, `armed`, `button`, `relay_closed`, `relay_opened`, `lease_expired`, `resolved`, `safe_state`. A successful relay-gated approve emits exactly: `request_created`, `warden_verdict`, `armed`, `button`, `resolved`, `relay_closed`, `relay_opened`. A consent-channel approve omits the last two |
| `request_id` | `char(8)` NULL | |
| `payload` | `jsonb` | |
| `prev_hash` | `char(64)` | sha256 of the previous row's `row_hash`; genesis is 64 zeros |
| `row_hash` | `char(64)` | `sha256(prev_hash ‖ seq ‖ at_iso ‖ event ‖ request_id ‖ canonical_json(payload))` |

`policy_changed` records a write to `policies`, never a verdict. It is
written **before** the edit takes effect and before the row is stored
(invariant 5); an edit whose audit row cannot be written is refused and
changes nothing. Payload: `{"source": "ui" | "never", "updated_by":
text, "tool_pattern": text, "before": row | null, "after": row}`, where a
row is `{action, min_dial, relay_gated, dwell_s}`. `request_id` is the
pressed request for `source=never` and null for `source=ui`. It is not
`policy_override`, which records the resolver narrowing the Warden for
one request.

Canonical JSON is: sorted keys, no whitespace, UTF-8. The exact function lives in
`src/airgap/audit.py` and has its own test with a pinned known-good vector, so
that a future refactor cannot silently break the chain.

`verify_chain(from_seq=0) -> tuple[bool, int | None]` returns `(True, None)` or
`(False, first_bad_seq)`.

## `policies`

| Column | Type | Notes |
|---|---|---|
| `tool_pattern` | `text` PK | glob, e.g. `db.drop_*` |
| `min_dial` | `smallint` | escalate to human if dial ≥ this |
| `action` | `text` | `auto_approve` / `escalate` / `block` |
| `relay_gated` | `boolean` | default `false`. `true` means the action is enforcement-mode: the Supervisor runs a relay cycle, and the row can never resolve to `auto_approve` (see below) |
| `dwell_s` | `smallint` | default `60`. Actuation window while the contact is closed. Ignored when `relay_gated` is false |
| `updated_at` | `timestamptz` | |
| `updated_by` | `text` | |

**No matching row means the policy action defaults to `escalate`** -- and then
the resolution table below applies normally. Say it that way, not as "unmatched
means the verdict is escalate": v1.1 said the latter, which would have turned a
Warden `block` into an `escalate` on an unmatched tool, widening a deny and
breaking invariant 4 (review 02 finding I1). An empty `policies` table therefore
sends every *non-blocked* request to a human and still honours every Warden
block, which is the shipped default (`DESIGN.md` §12 Q2).

**A `relay_gated` row can never resolve to `auto_approve`.** The resolver forces
`auto_approve -> escalate` for these rows, as an explicit narrowing step. v1.1
tried to infer this from "the interlock has no auto-approve branch", which does
not follow: the missing branch stops the relay from closing, it does not change
the verdict, so an auto-approved lamp would have returned `APPROVED` while the
lamp stayed off (review 02 finding I3). The rule has to live in the resolver,
which is why `relay_gated` is a column and not a convention.

**Policy rows match `tool_name` only, never arguments.** A permissive row on a
broad tool such as `db.execute_sql` auto-approves every possible call to it. Broad
tools must not be given `auto_approve`; this is a convention in v1, not an
enforced constraint, and is tracked as `DESIGN.md` §12 R8.

**More than one row may match a tool, and every matching row narrows.** Any
matching `block` row blocks. Otherwise, if any matching row is `escalate`, is
`relay_gated`, or has a `min_dial` the dial has reached, the policy action is
`escalate`. Only when every matching row permits it is the policy action
`auto_approve`. The request is relay-gated if any matching row is, and its
dwell is the smallest `dwell_s` among those rows. The table has no order
column, and nothing may depend on the order rows are stored or returned in.

A NEVER press writes a `block` row whose `tool_pattern` matches the pressed
tool name and no other: each `*`, `?` and `[` in the name is written as a
one-character set (`x[y]` as `x[[]y]`, `db.drop_*` as `db.drop_[*]`), so a
tool whose name looks like a glob blocks only itself. A row already bearing
that escaped pattern is edited in place; a broader row that happens to match
the name, such as `db.drop_*`, is left as it is.

A NEVER press upserts its `block` row into this table with
`updated_by = 'system'`, so it survives a broker restart (`DESIGN.md` §12
Q1). On a row the table already holds it changes only `action`,
`updated_at` and `updated_by`, because the broker's copy of the other
columns may be stale. The block takes effect in the running broker first; a
failed write is logged and retried until it is stored. Nothing that seeds
this table rewrites a row it already holds.

Policy rows are evaluated **after** the Warden and can only narrow its proposal.
The resolution table:

| Warden says | Policy says | Result |
|---|---|---|
| auto_approve | auto_approve | auto_approve |
| auto_approve | escalate | escalate |
| auto_approve | block | block |
| escalate | auto_approve | **escalate** (never widened) |
| escalate | block | block |
| block | anything | block |

## Retention

Nothing is deleted. `requests` and `warden_assessments` may be archived to cold
storage after 180 days; `audit_log` never is, because deleting a row from a hash
chain invalidates every row after it.
