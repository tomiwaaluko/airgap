"""Blocking broker: park callers until an in-process verdict exists."""

from __future__ import annotations

import asyncio
import functools
import json
import logging
import math
import secrets
import time
from collections import defaultdict, deque
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Mapping,
    MutableMapping,
    Sequence,
)
from concurrent.futures import Executor, ThreadPoolExecutor
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field, replace
from typing import Any, Self

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, field_validator, model_validator

from airgap.policy import PolicyRule, literal_pattern, resolve, strictest_rule
from airgap.protocol import (
    ArmCommand,
    BootEvent,
    ButtonEvent,
    DisarmCommand,
    Event,
    FlagCommand,
    IdAllocator,
    LcdCommand,
    LeaseExpiredEvent,
    LedCommand,
    RelayCommand,
    TickEvent,
    ToneCommand,
)
from airgap.supervisor import Supervisor, SupervisorRejection
from airgap.vocab import (
    AuditEvent,
    DecidedBy,
    LedState,
    PolicyAction,
    TonePattern,
    Verdict,
)
from airgap.warden import (
    DecisionHistoryEntry,
    TriageRequest,
    TriageResult,
    Warden,
    recordable_text,
)

BIND_HOST = "127.0.0.1"
DEFAULT_EXPIRY_S = 30 * 60
RATE_LIMIT = 6
RATE_WINDOW_S = 60.0
INBOUND_CEILING = 30
PENDING_CAP = 20
ARM_DEAD_TIME_S = 2.0
LCD_WINDOW_S = 1.0
SHORT_CODE_LEN = 4
MAX_TOOL_ARGS_DEPTH = 32
MAX_RECORD_BYTES = 64 * 1024
MAX_BODY_BYTES = 4 * MAX_RECORD_BYTES
MAX_TOOL_PATTERN_BYTES = 1024
SMALLINT_MIN = -32_768
SMALLINT_MAX = 32_767
POLICY_WRITE_RETRY_S = 5.0
_SHORT_CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
_CSRF_COOKIE = "airgap_csrf"
_CSRF_HEADER = "x-csrf-token"
_AGENT_ONLY = frozenset({("POST", "/request_approval")})
_UI_READS = frozenset(
    {
        ("GET", "/pending"),
        ("GET", "/audit"),
        ("GET", "/policies"),
    }
)
_UI_WRITES = frozenset({("PUT", "/policies/{pattern}")})
_ACTION_ON_LCD_RISK = frozenset({"low", "medium"})

_log = logging.getLogger(__name__)

type _Message = MutableMapping[str, Any]
type _Scope = MutableMapping[str, Any]
type _Receive = Callable[[], Awaitable[_Message]]
type _Send = Callable[[_Message], Awaitable[None]]
type _ASGIApp = Callable[[_Scope, _Receive, _Send], Awaitable[None]]


@dataclass
class StoredRequest:
    """In-memory request row; production may persist the same fields."""

    id: str
    actor: str
    tool_name: str
    tool_args: dict[str, object]
    justification: str
    risk_class: str
    relay_gated: bool
    dwell_s: int
    created_at: float
    verdict: str | None = None
    decided_by: str | None = None
    reason: str | None = None
    short_code: str | None = None
    latency_ms: int | None = None
    reasoning: str = ""
    event: asyncio.Event = field(default_factory=asyncio.Event)


@dataclass
class RequestStore:
    """Seedable request collection so startup recovery is testable without Postgres."""

    _rows: dict[str, StoredRequest] = field(default_factory=dict)

    def put(self, row: StoredRequest) -> None:
        self._rows[row.id] = row

    def get(self, request_id: str) -> StoredRequest | None:
        return self._rows.get(request_id)

    def pending(self) -> list[StoredRequest]:
        return [row for row in self._rows.values() if row.verdict is None]

    def pending_count(self) -> int:
        return len(self.pending())

    def resolved(self) -> list[StoredRequest]:
        return [row for row in self._rows.values() if row.verdict is not None]


@dataclass
class _PolicyRow:
    tool_pattern: str
    min_dial: int
    action: PolicyAction
    relay_gated: bool
    dwell_s: int = 60
    updated_by: str = ""


def _check_text(value: str) -> str:
    """Postgres text and jsonb refuse NUL, and no C0 control belongs on the LCD."""
    if any(ord(char) < 0x20 for char in value):
        raise ValueError("control characters are not allowed")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise ValueError("text must be valid Unicode") from None
    return value


def _check_json(value: object) -> None:
    """Bound nesting explicitly, with a walk that cannot itself recurse.

    Every later reader of tool_args recurses, and each breaks at a different
    depth: pydantic-core serialising GET /pending and GET /audit (its guard
    trips at 99 nested containers on Windows CPython, counted from the
    response root), the audit canonicaliser (two Python frames per level),
    the terminal reader's indented dump. Accepted here, a request too deep
    for any of them faulted the broker later, and Rule 5 sent the armed
    request home as link_lost. Waiting for this walk's own RecursionError
    caught only the deepest inputs, so the bound sits far below every reader
    instead. The top-level object is depth 1; lists count like objects.
    """
    stack: list[tuple[object, int]] = [(value, 1)]
    while stack:
        item, depth = stack.pop()
        if isinstance(item, str):
            _check_text(item)
        elif isinstance(item, float) and not math.isfinite(item):
            raise ValueError("numbers must be finite")
        elif isinstance(item, (dict, list)):
            if depth > MAX_TOOL_ARGS_DEPTH:
                raise ValueError("tool_args is nested too deeply")
            if isinstance(item, list):
                stack.extend((child, depth + 1) for child in item)
                continue
            for key, child in item.items():
                if not isinstance(key, str):
                    raise ValueError("object keys must be strings")
                _check_text(key)
                stack.append((child, depth + 1))
        elif item is not None and not isinstance(item, (bool, int, float)):
            raise ValueError("only JSON values are allowed")


def _canonical_bytes(value: object) -> int:
    """Size in the spec/05 canonical JSON the audit chain hashes and stores."""
    return len(
        json.dumps(
            value,
            allow_nan=False,
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8")
    )


class ApprovalIn(BaseModel):
    """Refuse at the boundary what the audit chain or the device refuses later.

    Refused here, the request never exists. Refused by the audit or the LCD, it
    was a broker fault, and Rule 5 sent every other caller home as link_lost.
    """

    actor: str
    tool_name: str
    tool_args: dict[str, object] = Field(default_factory=dict)
    justification: str

    @field_validator("actor", "tool_name", "justification")
    @classmethod
    def _plain_text(cls, value: str) -> str:
        return _check_text(value)

    @field_validator("tool_name")
    @classmethod
    def _blockable_name(cls, value: str) -> str:
        """A NEVER on this tool must be storable, or it is lost on restart.

        `policies.tool_pattern` is the primary key, and PostgreSQL refuses a
        btree entry over 2704 bytes. A few KB of incompressible `tool_name`
        made the NEVER row unstorable: the block held in memory only, and
        after a restart the tool was back on its stored row, auto_approve
        included. The bound counts the escaped pattern NEVER writes, in UTF-8,
        so it holds for every name, and sits far below the index limit.
        """
        if len(literal_pattern(value).encode("utf-8")) > MAX_TOOL_PATTERN_BYTES:
            raise ValueError("tool_name is too large to record as a policy pattern")
        return value

    @field_validator("tool_args")
    @classmethod
    def _json_values(cls, value: dict[str, object]) -> dict[str, object]:
        _check_json(value)
        json.dumps(value, allow_nan=False)
        return value

    @model_validator(mode="after")
    def _recordable_size(self) -> Self:
        """Bound the whole record, not one string, far below every reader.

        PostgreSQL jsonb refuses a string of 2**28 bytes or more. Accepted, one
        made append() raise into the catch-all, and Rule 5 released the armed
        request as link_lost. Counting the canonical bytes of every field also
        counts each key and array element, so neither a key count nor an array
        length takes the same path. jsonb prints numerics in full (1e308 as
        309 digits), so the stored text can be about fifty times this size;
        at this bound that is still a few megabytes.
        """
        record = {
            "actor": self.actor,
            "tool_name": self.tool_name,
            "tool_args": self.tool_args,
            "justification": self.justification,
        }
        if _canonical_bytes(record) > MAX_RECORD_BYTES:
            raise ValueError("request is too large to record")
        return self


class ApprovalOut(BaseModel):
    request_id: str
    approved: bool
    verdict: str
    decided_by: str
    reason: str
    latency_ms: int


class PolicyUpdate(BaseModel):
    """`min_dial` and `dwell_s` are smallint columns in spec/05.

    Unbounded, an edit the table cannot hold sat in the live table, and a
    NEVER pressed on that row could not be stored.
    """

    action: PolicyAction
    min_dial: int = Field(ge=SMALLINT_MIN, le=SMALLINT_MAX)
    relay_gated: bool = False
    dwell_s: int = Field(default=60, ge=SMALLINT_MIN, le=SMALLINT_MAX)


class Broker:
    """Holds MCP/HTTP callers on an Event until a non-HTTP path decides."""

    def __init__(
        self,
        supervisor: Supervisor,
        warden: Warden,
        *,
        on_audit: Callable[[str, str | None, object], None],
        clock: Callable[[], float],
        policies: Sequence[PolicyRule] = (),
        dial: int = 0,
        origin_allowlist: Sequence[str] = (),
        expiry_s: float = DEFAULT_EXPIRY_S,
        store: RequestStore | None = None,
        csrf_secret: str | None = None,
        tokens: Mapping[str, str] | None = None,
        triage_executor: Executor | None = None,
        on_policy_write: Callable[[PolicyRule, str], None] | None = None,
        on_policy_edit: Callable[[PolicyRule, str, Mapping[str, object]], None]
        | None = None,
    ) -> None:
        self.supervisor = supervisor
        self._warden = warden
        self._owns_triage_executor = triage_executor is None
        self._triage_executor = triage_executor or ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="airgap-warden"
        )
        self._on_audit = on_audit
        self._on_policy_write = on_policy_write
        self._on_policy_edit = on_policy_edit
        self._clock = clock
        self._dial = dial
        self._origin_allowlist = tuple(origin_allowlist)
        self._expiry_s = expiry_s
        self.store = store or RequestStore()
        self.csrf_secret = csrf_secret or secrets.token_urlsafe(32)
        self.tokens_by_scope = (
            dict(tokens) if tokens is not None else _generate_tokens()
        )
        self._token_scopes = {
            token: scope for scope, token in self.tokens_by_scope.items()
        }
        self._policies = [
            _PolicyRow(
                tool_pattern=rule.tool_pattern,
                min_dial=rule.min_dial,
                action=rule.action,
                relay_gated=rule.relay_gated,
                dwell_s=rule.dwell_s,
            )
            for rule in policies
        ]
        self._queue: deque[str] = deque()
        self._armed_id: str | None = None
        self._rates: dict[tuple[str, str], deque[float]] = defaultdict(deque)
        self._accepted: deque[float] = deque()
        self._ids = IdAllocator()
        self._lock = asyncio.Lock()
        self._arm_lock = asyncio.Lock()
        self._started = False
        self._hold_arm_until = 0.0
        self._never_requests: set[str] = set()
        self._unaudited_blocks: dict[str, str] = {}
        self._block_audit_retry_at = 0.0
        self._unwritten_blocks: dict[str, PolicyRule] = {}
        self._block_write_retry_at = 0.0
        self.audit_events: list[tuple[str, str | None, object]] = []
        self._install_supervisor_hooks()

    @property
    def armed_id(self) -> str | None:
        return self._armed_id

    def _install_supervisor_hooks(self) -> None:
        previous_resolve = self.supervisor._on_resolve
        previous_pending = self.supervisor._on_resolve_pending
        previous_audit = self.supervisor._on_audit

        def on_resolve(request_id: str, verdict: str, decided_by: str) -> None:
            self._apply_supervisor_resolve(request_id, verdict, decided_by)
            if previous_resolve is not None:
                previous_resolve(request_id, verdict, decided_by)

        def on_pending(request_id: str, verdict: str) -> None:
            self._apply_link_lost(request_id, verdict)
            if previous_pending is not None:
                previous_pending(request_id, verdict)

        def on_audit(event: str, request_id: str | None, payload: object) -> None:
            self._audit(event, request_id, payload)
            if previous_audit is not None:
                previous_audit(event, request_id, payload)

        self.supervisor._on_resolve = on_resolve
        self.supervisor._on_resolve_pending = on_pending
        self.supervisor._on_audit = on_audit

    def _audit(self, event: str, request_id: str | None, payload: object) -> None:
        """`GET /audit` lists only what the chain took.

        Listed before the store was written, an event the store refused, such
        as a policy edit refused for that reason, read as though it happened.
        """
        name = str(event)
        self._on_audit(name, request_id, payload)
        self.audit_events.append((name, request_id, payload))
        if (
            name == AuditEvent.BUTTON
            and request_id is not None
            and isinstance(payload, Mapping)
        ):
            self._note_press(request_id, payload.get("which"))

    def _note_press(self, request_id: str, which: object) -> None:
        """Only the press that resolves a request may make it NEVER.

        A NEVER press whose `resolved` row failed to record left the mark in
        place, and the next press on that request, a plain DENY, blocked the
        tool. Every audited press replaces the last one's mark.
        """
        if which == "never":
            self._never_requests.add(request_id)
        else:
            self._never_requests.discard(request_id)

    async def startup(self) -> None:
        """Disarm, open the relay, and refuse any inherited pending rows."""
        if self._started:
            return
        self._started = True
        try:
            await self.supervisor.send(DisarmCommand(id=self._ids.next()))
        except SupervisorRejection:
            pass
        await self.supervisor.send(RelayCommand(id=self._ids.next(), closed=False))
        for row in list(self.store.pending()):
            self._finalize(
                row,
                Verdict.LINK_LOST,
                DecidedBy.SYSTEM,
                "broker restart",
                audit=True,
            )

    async def pump(self) -> None:
        """Advance watchdog, expiry, FIFO arming and NEVER retries from the clock.

        A NEVER block still waiting for its audit row is retried before
        arming, so a block that lands refuses its queued requests before any
        of them could reach the device.
        """
        await self.supervisor.check_watchdog()
        await self._expire_due()
        if self._unaudited_blocks and self._clock() >= self._block_audit_retry_at:
            self._retry_block_audits()
        await self._try_arm_next()
        if self._unwritten_blocks and self._clock() >= self._block_write_retry_at:
            self._write_blocks(list(self._unwritten_blocks))

    async def on_event(self, ev: Event) -> None:
        if isinstance(ev, BootEvent):
            await self._on_boot()
            return
        if isinstance(ev, TickEvent):
            self._dial = ev.dial
        await self.supervisor.on_event(ev)

    async def feed_line(self, line: bytes) -> None:
        decoded = await self.supervisor.ingest_line(line)
        if isinstance(decoded, (BootEvent, ButtonEvent, LeaseExpiredEvent, TickEvent)):
            await self.on_event(decoded)

    def close(self) -> None:
        if self._owns_triage_executor:
            self._triage_executor.shutdown(wait=False, cancel_futures=True)

    async def fail_safe(self, reason: str) -> None:
        """Rule 5 backstop for an exception nothing else handled."""
        _log.exception("entering safe state: %s", reason)
        try:
            await self.supervisor.enter_safe_state(reason)
        except Exception:
            _log.exception("safe state entry raised during %s", reason)

    async def request_approval(self, body: ApprovalIn) -> ApprovalOut:
        """A row that raised mid-handler is refused, not left pending forever.

        The exception still propagates, so Rule 5 sees a genuine broker fault.

        `actor` is a field the caller writes, so the per-actor limit alone
        bounded nothing an `agent` token holder could not rename: each request
        cost a Warden call, a row, and a place in the human's queue (spec/03
        L-3). The pending cap and the overall ceiling are checked first, before
        triage and before any rate entry exists, and the ceiling counts only
        requests it let in, so a flood of refusals holds nothing shut.
        """
        async with self._lock:
            if self.store.pending_count() >= PENDING_CAP:
                raise HTTPException(status_code=429, detail="too many pending")
            self._prune_rate(self._accepted)
            if len(self._accepted) >= INBOUND_CEILING:
                raise HTTPException(status_code=429, detail="rate limited")
            if self._rate_limited(body.tool_name, body.actor):
                raise HTTPException(status_code=429, detail="rate limited")
            self._note_rate(body.tool_name, body.actor)
            self._accepted.append(self._clock())
            request_id = self._new_request_id()
            row = StoredRequest(
                id=request_id,
                actor=body.actor,
                tool_name=body.tool_name,
                tool_args=dict(body.tool_args),
                justification=body.justification,
                risk_class="medium",
                relay_gated=False,
                dwell_s=60,
                created_at=self._clock(),
            )
            self.store.put(row)
        try:
            return await self._decide(row)
        except Exception:
            with suppress(Exception):
                self._finalize(
                    row,
                    Verdict.LINK_LOST,
                    DecidedBy.SYSTEM,
                    "broker fault",
                    audit=True,
                )
            raise

    async def _decide(self, row: StoredRequest) -> ApprovalOut:
        """Re-resolve after triage, and check health before any approval.

        Triage runs off the loop, and the dial or the policy table can tighten
        while it does. Resolving the Warden's already-narrowed action again
        against the current dial and matching rows keeps the stricter of
        the two, because `resolve` can only narrow. In the safe state nothing can
        reach the device, so neither an auto-approve nor an escalation may
        proceed; both are refused as `link_lost`.

        The Warden's words are escaped again before they are audited, so the
        chain never depends on whoever built the triage result.

        A tool whose NEVER block still waits for its audit row is never
        auto-approved. `request_created` failing does not cover it: the store
        can recover between a failed retry and this request, or refuse only
        the block's row. Escalated, the request is queued and held off the
        device until the block lands and refuses it, or a stored edit to the
        pattern cancels the block and it goes to a human.
        """
        self._audit(
            AuditEvent.REQUEST_CREATED,
            row.id,
            {
                "actor": row.actor,
                "tool_name": row.tool_name,
                "tool_args": row.tool_args,
            },
        )
        triage = await self._run_triage(row)
        rule = self._current_rule(row.tool_name)
        resolved = resolve(triage.resolved, rule, self._dial)
        if resolved is PolicyAction.AUTO_APPROVE and self._awaits_block_audit(
            row.tool_name
        ):
            resolved = PolicyAction.ESCALATE
        reasoning = recordable_text(triage.assessment.reasoning)
        row.risk_class = recordable_text(triage.assessment.risk_class)
        row.reasoning = reasoning
        if rule is not None:
            row.relay_gated = rule.relay_gated
            row.dwell_s = rule.dwell_s
        self._audit(
            AuditEvent.WARDEN_VERDICT,
            row.id,
            {
                "proposal": triage.proposal.value,
                "resolved": resolved.value,
                "risk_class": row.risk_class,
                "reasoning": reasoning,
            },
        )
        if triage.proposal is not resolved:
            self._audit(
                AuditEvent.POLICY_OVERRIDE,
                row.id,
                {"from": triage.proposal.value, "to": resolved.value},
            )

        if resolved is PolicyAction.BLOCK:
            self._finalize(
                row,
                Verdict.DENIED,
                DecidedBy.POLICY,
                reasoning,
                audit=True,
            )
            return _approval_out(row)

        if not self.supervisor.healthy:
            self._finalize(
                row, Verdict.LINK_LOST, DecidedBy.SYSTEM, "link lost", audit=True
            )
            return _approval_out(row)

        if resolved is PolicyAction.AUTO_APPROVE:
            self._finalize(
                row,
                Verdict.APPROVED,
                DecidedBy.WARDEN_AUTO,
                reasoning,
                audit=True,
            )
            await self._show_auto_approved(row)
            return _approval_out(row)

        self.supervisor.track_pending(row.id)
        async with self._lock:
            self._queue.append(row.id)
        try:
            await self._try_arm_next()
        except Exception:
            await self.fail_safe("arming raised")
        await row.event.wait()
        return _approval_out(row)

    async def _show_auto_approved(self, row: StoredRequest) -> None:
        """LCD only, and only while no request waits on a human (I-9).

        Written over an armed request, the auto-approved tool's name replaced
        the short code or action the human was being asked about while the
        flag stayed up, so a press bound to one request while the LCD named
        another. Requests queued or still in triage count too: two such
        writes just before an arm spent spec/02 Rule 3's 2/s LCD budget and
        the arm's own LCD was dropped. Arming waits out one LCD window after
        each write for the same reason, held before awaiting the write so an
        incoming request cannot arm during the ack wait.

        A frame Rule 3 would queue is not sent at all, and neither is one in
        the safe state. Queued, it was written on some later send or tick,
        possibly once a request had armed: behind it the arm's own LCD could
        be the third in a second and be dropped, and a send that first wrote
        the queue could outlast the hold. Sent only when the Supervisor can
        write it at once, it reaches the port before anything else runs, so
        the hold times the write it covers.
        """
        if (
            not self.supervisor.can_write_now()
            or self._armed_id is not None
            or self.store.pending()
        ):
            return
        self._hold_arm_until = max(self._hold_arm_until, self._clock() + LCD_WINDOW_S)
        try:
            await self.supervisor.send(
                LcdCommand(
                    id=self._ids.next(),
                    l1=row.tool_name,
                    l2="",
                )
            )
        except TimeoutError, SupervisorRejection, OSError:
            _log.warning(
                "auto-approve LCD display skipped for %s",
                row.id,
                exc_info=True,
            )
            return
        self._hold_arm_until = max(self._hold_arm_until, self._clock() + LCD_WINDOW_S)

    async def _run_triage(self, row: StoredRequest) -> TriageResult:
        """Off the loop, so the watchdog and lease renewal keep running.

        The default executor has one worker: triage stays serial, as it was on
        the loop, so the Warden's shared DB session never sees two threads.
        Inputs are snapshotted here, on the loop, before the thread starts.
        """
        return await asyncio.get_running_loop().run_in_executor(
            self._triage_executor,
            functools.partial(
                self._warden.triage,
                TriageRequest(
                    request_id=row.id,
                    actor=row.actor,
                    tool_name=row.tool_name,
                    tool_args=row.tool_args,
                    justification=row.justification,
                ),
                dial=self._dial,
                policies=self._policy_rules(),
                history=self._history(),
            ),
        )

    async def drive_arm(self, request_id: str) -> None:
        """Mint a fresh short code and drive LCD/LED/flag/tone/arm for this id."""
        async with self._arm_lock:
            await self._drive_arm_locked(request_id)

    async def _drive_arm_locked(self, request_id: str) -> None:
        row = self.store.get(request_id)
        if (
            row is None
            or row.verdict is not None
            or self._awaits_block_audit(row.tool_name)
        ):
            return
        first = self._armed_id != request_id
        if first:
            self._gate_from_current_rows(row)
            self.supervisor.arm(
                request_id,
                relay_gated=row.relay_gated,
                dwell_s=row.dwell_s,
            )
            self._armed_id = request_id
            if request_id in self._queue:
                self._queue.remove(request_id)
        row.short_code = _mint_short_code(row)
        self._audit(AuditEvent.ARMED, row.id, {"short_code": row.short_code})
        await self._send_armed_actuators(row)
        await self.supervisor.send(ArmCommand(id=self._ids.next(), req=request_id))

    def _gate_from_current_rows(self, row: StoredRequest) -> None:
        """Read relay gating again as the request arms; only ever turn it on.

        Read once after triage, a stored edit that gated the tool while the
        request sat queued left it armed without the gate: the human's
        approve returned APPROVED with no relay cycle, the lamp dark (DESIGN
        D12). spec/05 makes a request relay-gated if any matching row is.
        Dropping a gate the request already carries would widen it, so an
        edit can only add one, and shorten its dwell.
        """
        rule = self._current_rule(row.tool_name)
        if rule is None or not rule.relay_gated:
            return
        if row.relay_gated:
            row.dwell_s = min(row.dwell_s, rule.dwell_s)
        else:
            row.dwell_s = rule.dwell_s
        row.relay_gated = True

    async def _try_arm_next(self) -> None:
        async with self._arm_lock:
            if self._armed_id is not None:
                return
            if self._clock() < self._hold_arm_until:
                return
            while True:
                self._resolve_blocked_queue()
                row = self._next_armable()
                if row is None:
                    return
                try:
                    await self._drive_arm_locked(row.id)
                except SupervisorRejection:
                    if self.supervisor.healthy:
                        return
                    self._finalize(
                        row,
                        Verdict.LINK_LOST,
                        DecidedBy.SYSTEM,
                        "link lost",
                        audit=True,
                    )
                    continue
                return

    def _next_armable(self) -> StoredRequest | None:
        """The first queued request no unaudited NEVER block holds back.

        Held at the head, one tool's requests would stall every tool queued
        behind them until the block landed, so they are passed over in place.
        """
        for request_id in list(self._queue):
            row = self.store.get(request_id)
            if row is None or row.verdict is not None:
                self._queue.remove(request_id)
                continue
            if not self._awaits_block_audit(row.tool_name):
                return row
        return None

    def _awaits_block_audit(self, tool_name: str) -> bool:
        """A NEVER row matches its tool name and no other, so this is exact."""
        return literal_pattern(tool_name) in self._unaudited_blocks

    async def _send_armed_actuators(self, row: StoredRequest) -> None:
        """Only known low or medium risk earns the action on the LCD.

        Anything else, including an unknown class from a broken Warden, gets
        the high-risk display, which never carries actor-written text.
        """
        if row.risk_class in _ACTION_ON_LCD_RISK:
            lcd = LcdCommand(
                id=self._ids.next(),
                l1=row.tool_name,
                l2=row.justification,
            )
            led = LedState.AMBER
            tone_n = 1
        else:
            lcd = LcdCommand(
                id=self._ids.next(),
                l1=row.short_code or "",
                l2="SEE READER",
            )
            led = LedState.RED
            tone_n = 3
        await self.supervisor.send(lcd)
        await self.supervisor.send(LedCommand(id=self._ids.next(), state=led))
        await self.supervisor.send(FlagCommand(id=self._ids.next(), up=True))
        await self.supervisor.send(
            ToneCommand(id=self._ids.next(), pattern=TonePattern.ALERT, n=tone_n)
        )

    async def _expire_due(self) -> None:
        now = self._clock()
        for row in list(self.store.pending()):
            if row.verdict is None and now - row.created_at >= self._expiry_s:
                await self._system_resolve(row, Verdict.EXPIRED, "request expired")

    async def _on_boot(self) -> None:
        if self._armed_id is None:
            return
        row = self.store.get(self._armed_id)
        if row is None or row.verdict is not None:
            return
        await self._system_resolve(row, Verdict.DENIED, "device_reset")

    async def _system_resolve(
        self, row: StoredRequest, verdict: Verdict, reason: str
    ) -> None:
        """Clear ARMED in the same step as the verdict, not after the disarm ack.

        Awaiting the device first left the Supervisor ARMED with a request that
        had already been answered, so a matching approve press in that window
        passed the interlock: a second, human verdict and a relay close.
        """
        armed = self._armed_id == row.id
        try:
            self._finalize(row, verdict, DecidedBy.SYSTEM, reason, audit=True)
        finally:
            if armed:
                self.supervisor.disarm()
                self._armed_id = None
                self._hold_arm_until = self._clock() + ARM_DEAD_TIME_S
        if armed:
            with suppress(SupervisorRejection):
                await self.supervisor.send(DisarmCommand(id=self._ids.next()))

    def _apply_supervisor_resolve(
        self, request_id: str, verdict: str, decided_by: str
    ) -> None:
        """NEVER blocks before the verdict is applied, and is stored after.

        Nothing awaits between the block and the release, so no request can
        see the tool unblocked. The store is the slowest step and may fail, so
        the human's verdict, and the refusal of every queued request the
        block now covers, never wait on it. Neither does the block's audit
        row: a block whose row fails stays pending and holds the tool's
        requests until `pump` writes it.
        """
        row = self.store.get(request_id)
        if row is None or row.verdict is not None:
            self._never_requests.discard(request_id)
            return
        never = (
            verdict == Verdict.DENIED
            and decided_by == DecidedBy.HUMAN
            and request_id in self._never_requests
        )
        blocked = self._block_tool(row) if never else None
        reason = "approved" if verdict == Verdict.APPROVED else str(verdict)
        self._finalize(row, verdict, decided_by, reason, audit=False)
        if blocked is not None:
            self._resolve_blocked_queue()
            self._persist_block(blocked)

    def _apply_link_lost(self, request_id: str, verdict: str) -> None:
        row = self.store.get(request_id)
        if row is None or row.verdict is not None:
            return
        self._finalize(
            row,
            verdict,
            DecidedBy.SYSTEM,
            "link lost",
            audit=True,
        )
        if self._armed_id == request_id:
            self._armed_id = None

    def _finalize(
        self,
        row: StoredRequest,
        verdict: str,
        decided_by: str,
        reason: str,
        *,
        audit: bool,
    ) -> None:
        """An unaudited approval never releases a caller (F8).

        An unaudited refusal still does, or its caller would block forever.
        """
        if row.verdict is not None:
            return
        if audit:
            try:
                self._audit(
                    AuditEvent.RESOLVED,
                    row.id,
                    {
                        "verdict": verdict,
                        "decided_by": decided_by,
                        "reason": reason,
                    },
                )
            except Exception:
                if verdict != Verdict.APPROVED:
                    self._release(row, verdict, decided_by, reason)
                raise
        self._release(row, verdict, decided_by, reason)

    def _release(
        self, row: StoredRequest, verdict: str, decided_by: str, reason: str
    ) -> None:
        now = self._clock()
        row.verdict = str(verdict)
        row.decided_by = str(decided_by)
        row.reason = reason
        row.latency_ms = max(0, int((now - row.created_at) * 1000))
        self._never_requests.discard(row.id)
        if self._armed_id == row.id:
            self._armed_id = None
        if row.id in self._queue:
            self._queue.remove(row.id)
        row.event.set()

    def _rate_limited(self, tool_name: str, actor: str) -> bool:
        times = self._rates[(tool_name, actor)]
        self._prune_rate(times)
        return len(times) >= RATE_LIMIT

    def _note_rate(self, tool_name: str, actor: str) -> None:
        self._rates[(tool_name, actor)].append(self._clock())

    def _prune_rate(self, times: deque[float]) -> None:
        now = self._clock()
        while times and now - times[0] >= RATE_WINDOW_S:
            times.popleft()

    def _new_request_id(self) -> str:
        for _ in range(32):
            candidate = secrets.token_hex(4)
            if self.store.get(candidate) is None:
                return candidate
        raise RuntimeError("unable to allocate request id")

    def _current_rule(self, tool_name: str) -> PolicyRule | None:
        """The same combination the Warden's snapshot resolved with."""
        return strictest_rule(tool_name, self._policy_rules())

    def _policy_payload(self, tool_name: str) -> dict[str, object] | None:
        matched = self._current_rule(tool_name)
        if matched is None:
            return None
        return {
            "tool_pattern": matched.tool_pattern,
            "min_dial": matched.min_dial,
            "action": matched.action.value,
            "relay_gated": matched.relay_gated,
            "dwell_s": matched.dwell_s,
        }

    def _policy_rules(self) -> list[PolicyRule]:
        return [_as_rule(row) for row in self._policies]

    def _history(self) -> list[DecisionHistoryEntry]:
        entries: list[DecisionHistoryEntry] = []
        for row in self.store.resolved():
            if row.verdict is None or row.decided_by is None:
                continue
            entries.append(
                DecisionHistoryEntry(
                    tool_name=row.tool_name,
                    verdict=row.verdict,
                    decided_by=row.decided_by,
                )
            )
        return entries

    def _policy_blocks(self, tool_name: str) -> bool:
        rule = self._current_rule(tool_name)
        return rule is not None and rule.action is PolicyAction.BLOCK

    def _resolve_blocked_queue(self) -> None:
        """Refuse every queued request whose tool a policy now blocks (T4).

        A request queued before NEVER, or before an edit to `block`, kept its
        place and armed after the dead time, so an APPROVE press on it
        approved the tool the human had refused. It runs inside a NEVER press,
        when `pump` lands a NEVER whose audit row failed, and before every
        arm, never in an HTTP handler: spec/03 lets no HTTP
        surface resolve a request, so an edit is only seen at the next arm. A
        refusal whose audit fails still releases its caller (F8) and is
        logged rather than raised, so it cannot abort the press or the arm.
        """
        for request_id in list(self._queue):
            row = self.store.get(request_id)
            if row is None or row.verdict is not None:
                continue
            if not self._policy_blocks(row.tool_name):
                continue
            try:
                self._audit(
                    AuditEvent.POLICY_OVERRIDE,
                    row.id,
                    {
                        "from": PolicyAction.ESCALATE.value,
                        "to": PolicyAction.BLOCK.value,
                    },
                )
                self._finalize(
                    row,
                    Verdict.DENIED,
                    DecidedBy.POLICY,
                    "blocked by policy",
                    audit=True,
                )
            except Exception:
                if row.verdict is None:
                    self._release(
                        row, Verdict.DENIED, DecidedBy.POLICY, "blocked by policy"
                    )
                _log.exception("refusal of blocked request %s not audited", row.id)

    def _block_tool(self, pressed: StoredRequest) -> PolicyRule | None:
        """Audit the block, then apply it in place; unaudited, it waits.

        spec/05 E-2: `policy_changed` is written before an edit takes effect,
        and an edit whose audit row cannot be written changes nothing. Logged
        and dropped, though, the block was simply gone: the tool's next
        requests resolved against the old table, and with a permissive row
        the Warden auto-approved the tool the human had just said NEVER to,
        against DESIGN T4. So the block stays pending, `pump` retries its row,
        and until the row lands no request for the tool is auto-approved or
        armed (`_awaits_block_audit`). The human's DENY stands either way.

        Deleting the exact row and appending the block let whatever broader row
        sat behind it win instead. Every matching row now narrows (E-3), so
        position no longer decides anything, and the row is still rewritten
        where it stands. `_persist_block` stores it once the verdict is
        applied, so a store that fails cannot delay it. DESIGN §12 Q1 makes
        NEVER persist (T4).
        """
        pattern = literal_pattern(pressed.tool_name)
        self._unaudited_blocks[pattern] = pressed.id
        return self._audit_block(pattern)

    def _audit_block(self, pattern: str) -> PolicyRule | None:
        """Write a pending block's row against the table as it is now.

        `before` is read at the write, not at the press, because the write is
        when the edit takes effect. An edit to the pattern in between cancels
        the block (`upsert_policy`), so only edits to other patterns can have
        run since, and they leave this row alone.
        """
        pressed_id = self._unaudited_blocks[pattern]
        current = next(
            (row for row in self._policies if row.tool_pattern == pattern), None
        )
        blocked = (
            replace(current, action=PolicyAction.BLOCK, updated_by="system")
            if current is not None
            else _PolicyRow(
                tool_pattern=pattern,
                min_dial=0,
                action=PolicyAction.BLOCK,
                relay_gated=False,
                updated_by="system",
            )
        )
        try:
            self._audit(
                AuditEvent.POLICY_CHANGED,
                pressed_id,
                _policy_change("never", "system", pattern, current, blocked),
            )
        except Exception:
            _log.exception(
                "NEVER block for %r not applied: its policy_changed row was not "
                "recorded; requests for the tool are held until it is, retrying "
                "every %.0f s",
                pattern,
                POLICY_WRITE_RETRY_S,
            )
            return None
        del self._unaudited_blocks[pattern]
        if current is None:
            self._policies.append(blocked)
        for index, row in enumerate(self._policies):
            if row.tool_pattern == pattern:
                self._policies[index] = replace(
                    row, action=PolicyAction.BLOCK, updated_by="system"
                )
        return _as_rule(blocked)

    def _retry_block_audits(self) -> None:
        """Land every NEVER block whose audit row failed, then act on it.

        Only once its row is written does a block apply, refuse the queued
        requests it covers, and go to the store: the order a press whose row
        was written at once takes. A restart loses a block still pending
        here; with no audit row it never became an edit.
        """
        failed = False
        for pattern in list(self._unaudited_blocks):
            blocked = self._audit_block(pattern)
            if blocked is None:
                failed = True
                continue
            self._resolve_blocked_queue()
            self._persist_block(blocked)
        if failed:
            self._block_audit_retry_at = self._clock() + POLICY_WRITE_RETRY_S
            _log.error(
                "%d NEVER block(s) not audited, so not applied, and lost on "
                "restart: %s",
                len(self._unaudited_blocks),
                ", ".join(repr(pattern) for pattern in self._unaudited_blocks),
            )

    def _persist_block(self, rule: PolicyRule) -> None:
        """Store only this press's block here; `pump` retries the others.

        The press waits on this write before its disarm is sent, so it must
        not also wait on every older block the store has refused.
        """
        if self._on_policy_write is None:
            return
        self._unwritten_blocks[rule.tool_pattern] = rule
        self._write_blocks([rule.tool_pattern])

    def _write_blocks(self, patterns: Sequence[str]) -> None:
        """Retry every NEVER the store has not yet taken, until it does.

        Logged once and dropped, a refused write left the block in memory
        only, and the next restart quietly revived the tool. Stopping at the
        first refusal let one block the store can never take keep every
        later one from being stored at all. The block already holds in the
        running broker, so a retry only has to make it survive. spec/03 fixes
        the `/health` body, so the log is where an unstored block shows.
        """
        write = self._on_policy_write
        if write is None:
            return
        failed = False
        for pattern in patterns:
            rule = self._unwritten_blocks.get(pattern)
            if rule is None:
                continue
            try:
                write(rule, "system")
            except Exception:
                failed = True
                _log.exception(
                    "NEVER block for %r is not stored: it holds in this broker "
                    "but a restart would lose it; retrying every %.0f s",
                    pattern,
                    POLICY_WRITE_RETRY_S,
                )
                continue
            del self._unwritten_blocks[pattern]
        if failed:
            self._block_write_retry_at = self._clock() + POLICY_WRITE_RETRY_S
            _log.error(
                "%d NEVER block(s) not stored and lost on restart: %s",
                len(self._unwritten_blocks),
                ", ".join(repr(pattern) for pattern in self._unwritten_blocks),
            )

    def pending_payload(self) -> dict[str, object]:
        armed_row = self.store.get(self._armed_id) if self._armed_id else None
        if armed_row is not None and armed_row.verdict is not None:
            armed_row = None
        queue_rows = [
            row
            for request_id in self._queue
            if (row := self.store.get(request_id)) is not None and row.verdict is None
        ]
        now = self._clock()
        return {
            "link": self.link_status(),
            "armed": (
                _pending_item(
                    armed_row,
                    dial=self._dial,
                    now=now,
                    policy=self._policy_payload(armed_row.tool_name),
                )
                if armed_row is not None
                else None
            ),
            "queue": [
                _pending_item(
                    row,
                    short_code=None,
                    dial=self._dial,
                    now=now,
                    policy=self._policy_payload(row.tool_name),
                )
                for row in queue_rows
            ],
        }

    def policies_payload(self) -> dict[str, object]:
        return {
            "policies": [
                {
                    "tool_pattern": row.tool_pattern,
                    "min_dial": row.min_dial,
                    "action": row.action.value,
                    "relay_gated": row.relay_gated,
                    "dwell_s": row.dwell_s,
                    "updated_by": row.updated_by,
                }
                for row in self._policies
            ]
        }

    def upsert_policy(
        self, pattern: str, update: PolicyUpdate, *, updated_by: str
    ) -> None:
        """Audit and store, then apply (spec/03 E-2); unrecorded, it is a 503.

        Unaudited, a widening edit left no trace (DESIGN N-T8); unstored, a
        dashboard block was gone after a restart, a quiet fail-open. With a
        store, `on_policy_edit` takes the `policy_changed` row with the edit
        and writes both in one transaction, row first: written apart, a
        refused store left the chain recording an edit that never happened.
        Without one, the row goes through `on_audit` alone. `GET /audit`
        lists the row only once it is written. Nothing here awaits, so no
        request resolves against a half-made edit.

        An applied edit cancels a NEVER block for the same pattern still
        waiting to be audited or stored, which would otherwise overwrite the
        newer edit later. The row is edited where it stands.
        """
        current = next(
            (row for row in self._policies if row.tool_pattern == pattern), None
        )
        replacement = _PolicyRow(
            tool_pattern=pattern,
            min_dial=update.min_dial,
            action=update.action,
            relay_gated=update.relay_gated,
            dwell_s=update.dwell_s,
            updated_by=updated_by,
        )
        change = _policy_change("ui", updated_by, pattern, current, replacement)
        try:
            if self._on_policy_edit is None:
                self._audit(AuditEvent.POLICY_CHANGED, None, change)
            else:
                self._on_policy_edit(_as_rule(replacement), updated_by, change)
        except Exception:
            _log.exception("policy edit for %r refused: not recorded", pattern)
            raise HTTPException(
                status_code=503, detail="policy edit not recorded"
            ) from None
        if self._on_policy_edit is not None:
            self.audit_events.append((str(AuditEvent.POLICY_CHANGED), None, change))
            self._unwritten_blocks.pop(pattern, None)
        self._unaudited_blocks.pop(pattern, None)
        for index, row in enumerate(self._policies):
            if row.tool_pattern == pattern:
                self._policies[index] = replacement
                return
        self._policies.append(replacement)

    def audit_payload(self) -> dict[str, object]:
        return {
            "events": [
                {
                    "event": event,
                    "request_id": request_id,
                    "payload": payload,
                }
                for event, request_id, payload in self.audit_events
            ]
        }

    def health_payload(self) -> dict[str, object]:
        return {
            "ok": True,
            "link": self.link_status(),
            "pending": self.store.pending_count(),
        }

    def link_status(self) -> str:
        return "up" if self.supervisor.healthy else "down"

    def authenticate(self, request: Request) -> str:
        header = request.headers.get("authorization", "")
        if not header.lower().startswith("bearer "):
            raise HTTPException(status_code=401, detail="missing token")
        token = header.split(" ", 1)[1].strip()
        scope = self._token_scopes.get(token)
        if scope is None:
            raise HTTPException(status_code=401, detail="unknown token")
        return scope

    def authorize(self, request: Request, scope: str, method: str, path: str) -> None:
        allowed = _allowed_routes(scope)
        if (method, path) not in allowed:
            raise HTTPException(status_code=403, detail="scope denied")
        origin = request.headers.get("origin")
        if scope in {"agent", "ui_ro"} and origin is not None:
            raise HTTPException(status_code=403, detail="origin not allowed")
        if (
            scope == "ui"
            and origin is not None
            and origin not in self._origin_allowlist
        ):
            raise HTTPException(status_code=403, detail="origin not allowed")

    def require_csrf(self, request: Request) -> None:
        header = request.headers.get(_CSRF_HEADER)
        cookie = request.cookies.get(_CSRF_COOKIE)
        if header is None:
            raise HTTPException(status_code=403, detail="csrf required")
        if secrets.compare_digest(header, self.csrf_secret):
            return
        if cookie is not None and secrets.compare_digest(header, cookie):
            return
        raise HTTPException(status_code=403, detail="csrf required")


def _as_rule(row: _PolicyRow) -> PolicyRule:
    return PolicyRule(
        tool_pattern=row.tool_pattern,
        min_dial=row.min_dial,
        action=row.action,
        relay_gated=row.relay_gated,
        dwell_s=row.dwell_s,
    )


def _policy_change(
    source: str,
    updated_by: str,
    tool_pattern: str,
    before: _PolicyRow | None,
    after: _PolicyRow,
) -> dict[str, object]:
    """spec/05 E-2: the `policy_changed` payload."""
    return {
        "source": source,
        "updated_by": updated_by,
        "tool_pattern": tool_pattern,
        "before": None if before is None else _policy_row(before),
        "after": _policy_row(after),
    }


def _policy_row(row: _PolicyRow) -> dict[str, object]:
    return {
        "action": PolicyAction(row.action).value,
        "min_dial": row.min_dial,
        "relay_gated": row.relay_gated,
        "dwell_s": row.dwell_s,
    }


def _storable_pattern(pattern: str) -> str:
    """The path pattern is the `policies` primary key, bounded like NEVER's (L-1).

    Unbounded, or carrying a character Postgres text refuses, an edit could
    be audited and then never stored. The bound is the one `ApprovalIn` puts
    on the pattern a NEVER row stores, in UTF-8.
    """
    _check_text(pattern)
    if len(pattern.encode("utf-8")) > MAX_TOOL_PATTERN_BYTES:
        raise ValueError("tool_pattern is too large to record")
    return pattern


def _allowed_routes(scope: str) -> set[tuple[str, str]]:
    if scope == "agent":
        return set(_AGENT_ONLY)
    if scope == "ui":
        return set(_UI_READS | _UI_WRITES)
    if scope == "ui_ro":
        return set(_UI_READS)
    return set()


def _generate_tokens() -> dict[str, str]:
    return {
        "agent": secrets.token_urlsafe(32),
        "ui": secrets.token_urlsafe(32),
        "ui_ro": secrets.token_urlsafe(32),
    }


def _mint_short_code(row: StoredRequest) -> str:
    forbidden = [row.id, *(str(value) for value in row.tool_args.values())]
    for _ in range(64):
        code = "".join(
            secrets.choice(_SHORT_CODE_ALPHABET) for _ in range(SHORT_CODE_LEN)
        )
        lowered = code.lower()
        if any(item.lower().startswith(lowered) for item in forbidden if item):
            continue
        if lowered in row.id:
            continue
        return code
    return "".join(secrets.choice(_SHORT_CODE_ALPHABET) for _ in range(SHORT_CODE_LEN))


def _pending_item(
    row: StoredRequest,
    *,
    short_code: str | None | object = ...,
    dial: int = 0,
    now: float | None = None,
    policy: dict[str, object] | None = None,
) -> dict[str, object]:
    code: str | None
    if short_code is ...:
        code = row.short_code
    else:
        code = short_code if isinstance(short_code, str) else None
    stamp = row.created_at if now is None else now
    return {
        "request_id": row.id,
        "actor": row.actor,
        "tool_name": row.tool_name,
        "tool_args": row.tool_args,
        "justification": row.justification,
        "risk_class": row.risk_class,
        "short_code": code,
        "relay_gated": row.relay_gated,
        "reasoning": row.reasoning,
        "dial": dial,
        "elapsed_s": int(max(0.0, stamp - row.created_at)),
        "policy": policy,
    }


def _approval_out(row: StoredRequest) -> ApprovalOut:
    verdict = row.verdict or Verdict.DENIED
    return ApprovalOut(
        request_id=row.id,
        approved=verdict == Verdict.APPROVED,
        verdict=verdict,
        decided_by=row.decided_by or DecidedBy.SYSTEM,
        reason=row.reason or "",
        latency_ms=row.latency_ms or 0,
    )


def _plain(text: str) -> str:
    return text.encode("ascii", "backslashreplace").decode("ascii")


async def _invalid_request(request: Request, exc: Exception) -> JSONResponse:
    """FastAPI's default 422 echoes the input, and a NaN input made it raise.

    That raise reached the catch-all and entered the safe state, before any
    token was checked. Say where and why the body is wrong, never what it held.
    """
    del request
    errors = exc.errors() if isinstance(exc, RequestValidationError) else []
    detail = [
        {
            "loc": [_plain(str(part)) for part in error.get("loc", ())],
            "msg": _plain(str(error.get("msg", ""))),
        }
        for error in errors
    ]
    return JSONResponse({"detail": detail}, status_code=422)


class _BodyLimit:
    """Refuse an oversized body before anything parses it.

    ApprovalIn's record bound runs only once the whole body is parsed and
    validated; this caps what gets that far. A body refused here never
    reaches a handler, so it can neither fault into the catch-all nor touch
    the store, the audit chain, or the device. A declared Content-Length over
    the bound is refused unread; any other body is counted as it arrives.
    """

    def __init__(self, app: _ASGIApp) -> None:
        self._app = app

    async def __call__(self, scope: _Scope, receive: _Receive, send: _Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return
        if _declares_too_much(scope):
            await _body_too_large(scope, receive, send)
            return
        chunks: list[bytes] = []
        size = 0
        more = True
        while more:
            message = await receive()
            if message["type"] != "http.request":
                return
            chunk = bytes(message.get("body", b""))
            size += len(chunk)
            if size > MAX_BODY_BYTES:
                await _body_too_large(scope, receive, send)
                return
            chunks.append(chunk)
            more = bool(message.get("more_body", False))
        replayed = False

        async def replay() -> _Message:
            nonlocal replayed
            if replayed:
                return await receive()
            replayed = True
            return {"type": "http.request", "body": b"".join(chunks)}

        await self._app(scope, replay, send)


def _declares_too_much(scope: _Scope) -> bool:
    for name, value in scope.get("headers", ()):
        if name == b"content-length" and value.isdigit():
            return len(value) > 12 or int(value) > MAX_BODY_BYTES
    return False


async def _body_too_large(scope: _Scope, receive: _Receive, send: _Send) -> None:
    response = JSONResponse({"detail": "request body too large"}, status_code=413)
    await response(scope, receive, send)


def _route_path(request: Request) -> str:
    route = request.scope.get("route")
    path = getattr(route, "path", None)
    if isinstance(path, str):
        return path
    return request.url.path


_HOST_PUMP_PERIOD_S = 0.05


def _host_pump_delay_s(clock: Callable[[], float]) -> float:
    """Frozen test clocks must not introduce a wall-clock sleep into pytest."""
    if clock is time.monotonic:
        return _HOST_PUMP_PERIOD_S
    return 0.0


class SerialLinkEnded(ConnectionError):
    """The device line stream finished: Rule 5's unexpected EOF."""


async def _run_host_loop(broker: Broker) -> None:
    """uvicorn never calls pump; this task is the production watchdog and wire drain.

    Any exception, or the wire drain ending, is a Rule 5 trigger. Letting it
    escape would kill the watchdog silently and leave callers blocked.
    """
    serve = asyncio.create_task(broker.supervisor.serve_link(broker.feed_line))
    try:
        while True:
            await broker.pump()
            if serve.done():
                serve.result()
                raise SerialLinkEnded("device line stream ended")
            delay = _host_pump_delay_s(broker._clock)
            await asyncio.sleep(delay)
    except Exception:
        await broker.fail_safe("host loop failed")
    finally:
        if not serve.done():
            serve.cancel()
            with suppress(asyncio.CancelledError):
                await serve


@asynccontextmanager
async def _lifespan(app: FastAPI) -> AsyncIterator[None]:
    broker: Broker = app.state.broker
    task: asyncio.Task[None] | None = None
    if app.state.host_loop:
        await broker.startup()
        task = asyncio.create_task(_run_host_loop(broker), name="airgap-host-loop")
    try:
        yield
    finally:
        if task is not None:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
        broker.close()


def create_app(
    *,
    supervisor: Supervisor,
    warden: Warden,
    on_audit: Callable[[str, str | None, object], None],
    clock: Callable[[], float],
    policies: Sequence[PolicyRule] = (),
    dial: int = 0,
    origin_allowlist: Sequence[str] = (),
    expiry_s: float = DEFAULT_EXPIRY_S,
    store: RequestStore | None = None,
    csrf_secret: str | None = None,
    tokens: Mapping[str, str] | None = None,
    host_loop: bool = False,
    triage_executor: Executor | None = None,
    on_policy_write: Callable[[PolicyRule, str], None] | None = None,
    on_policy_edit: Callable[[PolicyRule, str, Mapping[str, object]], None]
    | None = None,
) -> FastAPI:
    """Build a FastAPI app with injected doubles; tokens are minted if omitted."""

    broker = Broker(
        supervisor,
        warden,
        on_audit=on_audit,
        clock=clock,
        policies=policies,
        dial=dial,
        origin_allowlist=origin_allowlist,
        expiry_s=expiry_s,
        store=store,
        csrf_secret=csrf_secret,
        tokens=tokens,
        triage_executor=triage_executor,
        on_policy_write=on_policy_write,
        on_policy_edit=on_policy_edit,
    )

    app = FastAPI(
        title="Airgap Broker",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=_lifespan,
    )

    async def _unhandled(request: Request, exc: Exception) -> JSONResponse:
        del request, exc
        await broker.fail_safe("unhandled exception in a request handler")
        return JSONResponse({"detail": "internal error"}, status_code=500)

    app.add_exception_handler(RequestValidationError, _invalid_request)
    app.add_exception_handler(Exception, _unhandled)
    app.add_middleware(_BodyLimit)
    app.state.broker = broker
    app.state.host_loop = host_loop
    app.state.tokens = dict(broker.tokens_by_scope)
    app.state.csrf_secret = broker.csrf_secret
    app.state.bind_host = BIND_HOST

    def _require(request: Request, *scopes: str) -> str:
        scope = broker.authenticate(request)
        if scope not in scopes:
            raise HTTPException(status_code=403, detail="scope denied")
        broker.authorize(request, scope, request.method, _route_path(request))
        return scope

    @app.post("/request_approval")
    async def request_approval(request: Request, body: ApprovalIn) -> ApprovalOut:
        content_type = request.headers.get("content-type", "")
        if "application/json" not in content_type.lower():
            raise HTTPException(status_code=415, detail="json required")
        _require(request, "agent")
        return await broker.request_approval(body)

    @app.get("/pending")
    async def pending(request: Request, response: Response) -> dict[str, object]:
        scope = _require(request, "ui", "ui_ro")
        if scope == "ui":
            response.set_cookie(
                _CSRF_COOKIE,
                broker.csrf_secret,
                httponly=False,
                samesite="strict",
            )
        return broker.pending_payload()

    @app.get("/audit")
    async def audit(request: Request) -> dict[str, object]:
        _require(request, "ui", "ui_ro")
        return broker.audit_payload()

    @app.get("/policies")
    async def policies_get(request: Request) -> dict[str, object]:
        _require(request, "ui", "ui_ro")
        return broker.policies_payload()

    @app.put("/policies/{pattern}")
    async def policies_put(
        pattern: str, request: Request, body: PolicyUpdate
    ) -> dict[str, object]:
        scope = _require(request, "ui")
        broker.require_csrf(request)
        try:
            _storable_pattern(pattern)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None
        broker.upsert_policy(pattern, body, updated_by=scope)
        return broker.policies_payload()

    @app.get("/health")
    async def health() -> dict[str, object]:
        return broker.health_payload()

    return app


def run(app: FastAPI, *, port: int = 8741) -> None:
    """Bind loopback only; never 0.0.0.0. Enables startup + the device loop."""
    import uvicorn

    app.state.host_loop = True
    uvicorn.run(app, host=BIND_HOST, port=port)
