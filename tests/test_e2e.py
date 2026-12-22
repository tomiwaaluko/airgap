"""End-to-end chain: MCP client through broker to a scripted MockTransport."""

from __future__ import annotations

import asyncio
import json
import os
import secrets
from collections.abc import Awaitable, Callable, Iterator, Sequence
from dataclasses import dataclass
from typing import Any

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import select, text
from sqlalchemy.exc import StatementError
from test_broker import (
    AGENT_BODY,
    NEVER_CASES,
    OVERSIZED,
    POISONED_BODIES,
    TOO_DEEP_TOOL_ARGS,
    UI_ORIGIN,
    Harness,
    InlineExecutor,
    _auth,
    _client,
    _human_approve,
    _human_deny,
    _largest_record_round_trip,
    _nested_tool_args,
    _never_then_probe,
    _oversized_refused_alone,
    _post_approval,
    _post_raw,
    _post_settled,
    _record_bytes,
    _record_of,
    _rule,
    _startup,
    _wait_armed,
    _warden,
)
from test_mcp_server import TOOL_ARGS, _mcp_against_http, _text
from test_seed_demo import ROOT, _seed_test_url
from test_supervisor import Clock
from test_warden import (
    UNRECORDABLE,
    RecordingSession,
    ScriptedClient,
    _proposal_json,
    _request,
    _text_message,
    _tool_use,
)
from test_watch import COLLIDING_ARGS, _watcher

import airgap.audit as audit
from airgap.broker import MAX_RECORD_BYTES, MAX_TOOL_ARGS_DEPTH, create_app
from airgap.models import AuditLog, Request, WardenAssessment, session_factory
from airgap.models import engine as application_engine
from airgap.policy import PolicyRule
from airgap.protocol import Ack, BootEvent, ButtonEvent, TickEvent
from airgap.supervisor import Supervisor
from airgap.transport import MockTransport
from airgap.vocab import AuditEvent, DecidedBy, PolicyAction, Verdict
from airgap.warden import Warden

GENESIS_HASH = "0" * 64
MISMATCHED_REQ = "deadbeef"
LEASE_S = 10.0
RENEW_S = 3.0
DWELL_S = 60.0
SPEC_CONSENT_APPROVE: tuple[str, ...] = (
    AuditEvent.REQUEST_CREATED,
    AuditEvent.WARDEN_VERDICT,
    AuditEvent.ARMED,
    AuditEvent.BUTTON,
    AuditEvent.RESOLVED,
)
SPEC_GATED_APPROVE: tuple[str, ...] = (
    *SPEC_CONSENT_APPROVE,
    AuditEvent.RELAY_CLOSED,
    AuditEvent.RELAY_OPENED,
)
DEFAULT_AUDIT_PREFIX: tuple[str, ...] = (
    AuditEvent.REQUEST_CREATED,
    AuditEvent.WARDEN_VERDICT,
)
T1_ARGS = {
    "tool_name": "db.drop_table",
    "tool_args": COLLIDING_ARGS,
    "justification": "drop production lookalike",
}


@pytest.fixture(scope="module")
def audit_database() -> Iterator[None]:
    """The chain is verified by production code, so it needs real PostgreSQL."""
    url = _seed_test_url()
    if url is None:
        pytest.fail(
            "test_e2e verifies the production audit chain: set "
            "AIRGAP_TEST_DATABASE_URL (or a non-demo DATABASE_URL) to a "
            "disposable postgresql+pg8000:// database; the DEMO.md DSN is refused"
        )
    previous = os.environ.get("DATABASE_URL")
    os.environ["DATABASE_URL"] = url
    application_engine.cache_clear()
    config = Config(str(ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(ROOT / "migrations"))
    config.set_main_option("sqlalchemy.url", url)
    command.upgrade(config, "head")
    try:
        yield
    finally:
        application_engine().dispose()
        application_engine.cache_clear()
        if previous is None:
            os.environ.pop("DATABASE_URL", None)
        else:
            os.environ["DATABASE_URL"] = previous


@pytest.fixture(autouse=True)
def empty_audit_log(audit_database: None) -> None:
    with application_engine().begin() as connection:
        connection.execute(text("TRUNCATE TABLE audit_log RESTART IDENTITY"))


def _run(coro: Awaitable[None]) -> None:
    asyncio.run(coro)


def _frames(transport: MockTransport) -> list[dict[str, object]]:
    return [json.loads(frame.decode("ascii")) for frame in transport.writes]


def _cmds(frames: list[dict[str, object]]) -> list[str]:
    return [str(frame["cmd"]) for frame in frames]


def _relay_closes(frames: list[dict[str, object]]) -> list[dict[str, object]]:
    return [
        frame
        for frame in frames
        if frame.get("cmd") == "relay" and frame.get("closed") is True
    ]


class LeaseDevice:
    """Test-only model of the spec/04 relay lease: software evidence, not hardware.

    MockTransport only changes contact state when the host writes a relay
    command. Firmware also opens the contact by itself when the 10 s lease
    lapses, which is the only thing that saves a closed contact after a broker
    kill, so the e2e harness has to model that or it cannot observe T8 at all.
    """

    def __init__(
        self, transport: MockTransport, clock: Clock, order: list[str]
    ) -> None:
        self.transport = transport
        self.clock = clock
        self.contact_closed = False
        self.lease_deadline: float | None = None
        self.lease_opened_at: list[float] = []
        self._order = order
        self._write = transport.write
        transport.write = self._device_write  # type: ignore[method-assign]

    def lease_ms(self) -> int:
        if not self.contact_closed or self.lease_deadline is None:
            return 0
        return max(0, int((self.lease_deadline - self.clock.t) * 1000))

    def poll(self) -> None:
        """One firmware loop pass: expiry drives the pin LOW and emits together."""
        if (
            self.contact_closed
            and self.lease_deadline is not None
            and self.clock.t >= self.lease_deadline
        ):
            self.contact_closed = False
            self.lease_deadline = None
            self.lease_opened_at.append(self.clock.t)
            self._order.append("device:lease_open")
            line = {"ev": "lease_expired", "t": int(self.clock.t * 1000)}
            self.transport._queued_lines.append(
                (json.dumps(line) + "\n").encode("ascii")
            )

    def emitted_lease_expired(self) -> int:
        return sum(
            1
            for line in self.transport._queued_lines
            if json.loads(line.decode("ascii")).get("ev") == "lease_expired"
        )

    async def _device_write(self, frame: bytes) -> Ack:
        self.poll()
        payload = json.loads(frame.decode("ascii"))
        cmd = str(payload["cmd"])
        if cmd == "relay":
            self._order.append(f"write:relay:{str(payload['closed']).lower()}")
        else:
            self._order.append(f"write:{cmd}")
        ack: dict[str, object] = {"id": int(payload["id"]), "ok": True}
        if cmd == "relay_renew" and not self.contact_closed:
            ack = {"id": int(payload["id"]), "ok": False, "err": "not_closed"}
        self.transport._script.appendleft((json.dumps(ack) + "\n").encode("ascii"))
        result = await self._write(frame)
        if cmd == "relay" and payload["closed"] is True:
            self.contact_closed = True
            self.lease_deadline = self.clock.t + LEASE_S
        elif cmd == "relay":
            self.contact_closed = False
            self.lease_deadline = None
        elif cmd == "relay_renew" and self.contact_closed:
            self.lease_deadline = self.clock.t + LEASE_S
        return result


@dataclass
class E2EHarness(Harness):
    device: LeaseDevice
    on_audit: Callable[[str, str | None, object], None]
    policies: tuple[PolicyRule, ...]


def _create_app(
    *,
    transport: MockTransport,
    clock: Clock,
    on_audit: Callable[[str, str | None, object], None],
    action: str,
    risk_class: str,
    policies: tuple[PolicyRule, ...],
    expiry_s: float,
    dial: int,
    host_loop: bool,
    warden: Warden | None = None,
) -> tuple[Any, Supervisor]:
    supervisor = Supervisor(transport, clock=clock)
    app = create_app(
        supervisor=supervisor,
        warden=warden or _warden(action, risk_class=risk_class),
        on_audit=on_audit,
        clock=clock,
        policies=policies,
        dial=dial,
        origin_allowlist=(UI_ORIGIN,),
        expiry_s=expiry_s,
        csrf_secret="csrf-test-secret",
        host_loop=host_loop,
        triage_executor=InlineExecutor(),
    )
    return app, supervisor


def _e2e_harness(
    *,
    action: str = "escalate",
    risk_class: str = "medium",
    policies: tuple[PolicyRule, ...] = (),
    expiry_s: float = 30 * 60,
    dial: int = 0,
    host_loop: bool = False,
    warden: Warden | None = None,
) -> E2EHarness:
    clock = Clock()
    transport = MockTransport()
    order: list[str] = []
    audits: list[tuple[str, str | None, object]] = []
    device = LeaseDevice(transport, clock, order)

    def on_audit(event: str, request_id: str | None, payload: object) -> None:
        """Same adapter as scripts/run_broker.py: production append, committed."""
        name = str(event)
        audit.append(AuditEvent(name), request_id, payload)
        audits.append((name, request_id, payload))
        order.append(f"audit:{name}")

    app, supervisor = _create_app(
        transport=transport,
        clock=clock,
        on_audit=on_audit,
        action=action,
        risk_class=risk_class,
        policies=policies,
        expiry_s=expiry_s,
        dial=dial,
        host_loop=host_loop,
        warden=warden,
    )
    return E2EHarness(
        app=app,
        broker=app.state.broker,
        transport=transport,  # type: ignore[arg-type]
        clock=clock,
        supervisor=supervisor,
        store=app.state.broker.store,
        audits=audits,
        order=order,
        tokens=dict(app.state.tokens),
        csrf_secret=str(app.state.csrf_secret),
        device=device,
        on_audit=on_audit,
        policies=policies,
    )


def _restarted_broker(harness: E2EHarness) -> tuple[Any, Supervisor]:
    """A fresh broker process on the same device, clock, and audit database."""
    app, supervisor = _create_app(
        transport=harness.transport,  # type: ignore[arg-type]
        clock=harness.clock,
        on_audit=harness.on_audit,
        action="escalate",
        risk_class="medium",
        policies=harness.policies,
        expiry_s=30 * 60,
        dial=0,
        host_loop=False,
    )
    return app.state.broker, supervisor


def _assert_expected_events(
    names: list[str],
    expected: Sequence[str],
    *,
    exact: bool,
) -> None:
    if exact:
        assert names == list(expected)
        return
    cursor = iter(names)
    for want in expected:
        for got in cursor:
            if got == want:
                break
        else:
            raise AssertionError(f"audit sequence missing {want!r} in {names}")


def _require_precedes(order: list[str], audit_name: str, write_name: str) -> None:
    assert write_name in order
    assert audit_name in order, f"{audit_name} missing but {write_name} is present"
    assert order.index(audit_name) < order.index(write_name)


def _assert_log_before_act(order: list[str]) -> None:
    if "write:arm" in order:
        _require_precedes(order, "audit:armed", "write:arm")
    if "write:relay:true" in order:
        _require_precedes(order, "audit:resolved", "write:relay:true")
    if "audit:relay_opened" in order:
        later_disarm = next(
            (
                index
                for index, item in enumerate(order)
                if item == "write:disarm"
                and index > order.index("audit:relay_opened")
            ),
            None,
        )
        if later_disarm is not None:
            assert order.index("audit:relay_opened") < later_disarm
    _require_precedes(order, "audit:request_created", "audit:warden_verdict")


def _stored_audit_rows() -> list[AuditLog]:
    with session_factory()() as session:
        return list(session.scalars(select(AuditLog).order_by(AuditLog.seq)))


def _assert_audit(
    harness: Harness,
    *,
    expected: Sequence[str] = DEFAULT_AUDIT_PREFIX,
    exact: bool = False,
) -> None:
    """Production verify_chain over the rows production append committed."""
    assert harness.audits, "audit list is empty"
    rows = _stored_audit_rows()
    assert rows, "audit_log is empty"
    assert audit.verify_chain() == (True, None)
    assert [row.seq for row in rows] == list(range(1, len(rows) + 1))
    assert rows[0].prev_hash == GENESIS_HASH
    for previous, row in zip(rows, rows[1:], strict=False):
        assert row.prev_hash == previous.row_hash
    assert len({row.row_hash for row in rows}) == len(rows)
    live = [(event, request_id) for event, request_id, _ in harness.audits]
    assert [(row.event, row.request_id) for row in rows] == live
    live_names = [event for event, _ in live]
    _assert_expected_events(live_names, expected, exact=exact)
    _assert_log_before_act(harness.order)


def _lcd_text(frames: list[dict[str, object]]) -> str:
    return " ".join(
        f"{frame.get('l1', '')} {frame.get('l2', '')}"
        for frame in frames
        if frame.get("cmd") == "lcd"
    )


async def _advance(
    harness: E2EHarness,
    seconds: float,
    *,
    armed: bool = True,
) -> None:
    """Advance time, let the device loop run, then tick the device state in."""
    harness.clock.advance(seconds)
    harness.device.poll()
    await harness.broker.on_event(
        TickEvent(
            dial=5,
            relay=harness.device.contact_closed,
            armed=armed,
            lease_ms=harness.device.lease_ms(),
            btns=0,
            t=int(harness.clock.t * 1000),
        )
    )
    await harness.broker.pump()


def test_consent_channel_happy_path() -> None:
    """DROP TABLE is a veto, not a contact; the first scenario is the common case."""
    _run(_consent_channel_happy_path())


async def _consent_channel_happy_path() -> None:
    harness = _e2e_harness()
    assert type(harness.transport) is MockTransport
    async with _mcp_against_http(harness.app, agent_token=harness.agent) as client:
        await _startup(harness)
        before = len(harness.transport.writes)
        task = asyncio.create_task(client.call_tool("request_approval", TOOL_ARGS))
        armed = await _wait_armed(harness, client)
        assert not task.done()
        await _human_approve(harness, str(armed["request_id"]))
        result = await task
    text = _text(result)
    assert text.startswith("APPROVED: ")
    assert "DENIED:" not in text
    frames = _frames(harness.transport)[before:]
    cmds = _cmds(frames)
    assert "relay" not in cmds
    assert "relay_renew" not in cmds
    assert _relay_closes(_frames(harness.transport)) == []
    row = harness.store.get(str(armed["request_id"]))
    assert row is not None
    assert row.verdict == Verdict.APPROVED
    assert row.decided_by == DecidedBy.HUMAN
    _assert_audit(harness, expected=SPEC_CONSENT_APPROVE, exact=True)


def test_deny_path_never_closes_relay() -> None:
    _run(_deny_path_never_closes_relay())


async def _deny_path_never_closes_relay() -> None:
    harness = _e2e_harness()
    async with _mcp_against_http(harness.app, agent_token=harness.agent) as client:
        await _startup(harness)
        task = asyncio.create_task(client.call_tool("request_approval", TOOL_ARGS))
        armed = await _wait_armed(harness, client)
        await _human_deny(harness, str(armed["request_id"]))
        result = await task
    text = _text(result)
    assert text.startswith("DENIED: ")
    assert not text.startswith("APPROVED:")
    assert _relay_closes(_frames(harness.transport)) == []
    assert harness.device.contact_closed is False
    row = harness.store.get(str(armed["request_id"]))
    assert row is not None
    assert row.verdict == Verdict.DENIED
    assert row.decided_by == DecidedBy.HUMAN
    _assert_audit(harness, expected=SPEC_CONSENT_APPROVE, exact=True)


def test_policy_block_overrides_warden_auto_approve() -> None:
    _run(_policy_block_overrides_warden_auto_approve())


async def _policy_block_overrides_warden_auto_approve() -> None:
    harness = _e2e_harness(
        action="auto_approve",
        risk_class="low",
        policies=(_rule(PolicyAction.BLOCK),),
    )
    async with _mcp_against_http(harness.app, agent_token=harness.agent) as client:
        await _startup(harness)
        before = len(harness.transport.writes)
        result = await client.call_tool("request_approval", TOOL_ARGS)
    text = _text(result)
    assert text.startswith("DENIED: ")
    cmds = _cmds(_frames(harness.transport)[before:])
    assert "arm" not in cmds
    assert "relay" not in cmds
    override = [
        payload
        for event, _, payload in harness.audits
        if event == AuditEvent.POLICY_OVERRIDE and isinstance(payload, dict)
    ]
    assert override
    assert override[0]["from"] == PolicyAction.AUTO_APPROVE
    assert override[0]["to"] == PolicyAction.BLOCK
    rows = list(harness.store.resolved())
    assert rows[0].verdict == Verdict.DENIED
    assert rows[0].decided_by == DecidedBy.POLICY
    _assert_audit(harness)


def test_empty_policy_table_escalates_everything() -> None:
    _run(_empty_policy_table_escalates_everything())


async def _empty_policy_table_escalates_everything() -> None:
    harness = _e2e_harness(action="auto_approve", risk_class="low", policies=())
    async with _mcp_against_http(harness.app, agent_token=harness.agent) as client:
        await _startup(harness)
        task = asyncio.create_task(client.call_tool("request_approval", TOOL_ARGS))
        armed = await _wait_armed(harness, client)
        assert not task.done()
        warden = next(
            payload
            for event, _, payload in harness.audits
            if event == AuditEvent.WARDEN_VERDICT and isinstance(payload, dict)
        )
        assert warden["proposal"] == PolicyAction.AUTO_APPROVE
        assert warden["resolved"] == PolicyAction.ESCALATE
        await _human_approve(harness, str(armed["request_id"]))
        result = await task
    assert _text(result).startswith("APPROVED: ")
    row = harness.store.get(str(armed["request_id"]))
    assert row is not None
    assert row.decided_by == DecidedBy.HUMAN
    assert row.decided_by != DecidedBy.WARDEN_AUTO
    _assert_audit(harness)


def test_relay_gated_policy_auto_approve_escalates_without_press() -> None:
    _run(_relay_gated_policy_auto_approve_escalates_without_press())


async def _relay_gated_policy_auto_approve_escalates_without_press() -> None:
    harness = _e2e_harness(
        action="auto_approve",
        risk_class="low",
        policies=(_rule(PolicyAction.AUTO_APPROVE, relay_gated=True),),
    )
    async with _mcp_against_http(harness.app, agent_token=harness.agent) as client:
        await _startup(harness)
        task = asyncio.create_task(client.call_tool("request_approval", TOOL_ARGS))
        armed = await _wait_armed(harness, client)
        assert not task.done()
        assert _relay_closes(_frames(harness.transport)) == []
        assert harness.device.contact_closed is False
        await _human_deny(harness, str(armed["request_id"]))
        result = await task
    assert _text(result).startswith("DENIED: ")
    assert _relay_closes(_frames(harness.transport)) == []
    _assert_audit(harness)


def test_no_http_route_resolves_a_request() -> None:
    _run(_no_http_route_resolves_a_request())


async def _no_http_route_resolves_a_request() -> None:
    harness = _e2e_harness()
    mutating: set[tuple[str, str]] = set()
    for route in harness.app.routes:
        path = getattr(route, "path", None)
        methods = getattr(route, "methods", None)
        if not isinstance(path, str) or not methods:
            continue
        for method in methods:
            if method in {"POST", "PUT", "PATCH", "DELETE"}:
                mutating.add((method, path))
    assert mutating == {
        ("POST", "/request_approval"),
        ("PUT", "/policies/{pattern}"),
    }
    assert not any("decide" in path for _, path in mutating)
    assert not any("approve" in path.lower() for _, path in mutating)

    async with _client(harness) as http:
        await _startup(harness)
        task = asyncio.create_task(_post_approval(http, harness.agent))
        armed = await _wait_armed(harness, http)
        request_id = str(armed["request_id"])
        spoof = {
            "verdict": "approved",
            "decided_by": "human",
            "approved": True,
            "request_id": request_id,
        }
        for decided_by in ("human", "policy", "warden_auto", "system"):
            spoof["decided_by"] = decided_by
            for path in (
                "/decide",
                "/approve",
                f"/request_approval/{request_id}/decide",
                f"/requests/{request_id}/decide",
            ):
                response = await http.post(
                    path, json=spoof, headers=_auth(harness.agent)
                )
                assert response.status_code in {404, 405, 403, 401}
        assert not task.done()
        assert harness.store.pending_count() == 1
        pending = await http.get("/pending", headers=_auth(harness.ui_ro))
        assert pending.json()["armed"]["request_id"] == request_id
        assert pending.json()["queue"] == []
        assert (
            await http.get("/pending", headers=_auth(harness.agent))
        ).status_code == 403
        assert (await _post_approval(http, harness.ui)).status_code == 403
        assert (await _post_approval(http, harness.ui_ro)).status_code == 403
        assert harness.store.pending_count() == 1
        assert (
            await http.put(
                "/policies/db.drop_table",
                json={"action": "block", "min_dial": 10, "relay_gated": False},
                headers=_auth(harness.ui_ro, **{"X-CSRF-Token": harness.csrf_secret}),
            )
        ).status_code == 403
        await _human_deny(harness, request_id)
        response = await task
        body = response.json()
        assert body["verdict"] == Verdict.DENIED
        assert body["decided_by"] == DecidedBy.HUMAN
    _assert_audit(harness, expected=SPEC_CONSENT_APPROVE, exact=True)


def test_broker_killed_link_up_lease_expires() -> None:
    """T8: once the broker is gone, nothing on the host opens the contact."""
    _run(_broker_killed_link_up_lease_expires())


async def _broker_killed_link_up_lease_expires() -> None:
    harness = _e2e_harness(
        policies=(_rule(PolicyAction.ESCALATE, relay_gated=True),),
    )
    device = harness.device
    async with _mcp_against_http(harness.app, agent_token=harness.agent) as client:
        await _startup(harness)
        task = asyncio.create_task(client.call_tool("request_approval", TOOL_ARGS))
        armed = await _wait_armed(harness, client)
        request_id = str(armed["request_id"])
        await _human_approve(harness, request_id)
        result = await asyncio.wait_for(task, timeout=3)
        assert _text(result).startswith("APPROVED: ")
        assert device.contact_closed is True
        await _advance(harness, RENEW_S)
        assert _cmds(_frames(harness.transport)).count("relay_renew") == 1
        last_renew_at = harness.clock.t
        await _advance(harness, RENEW_S / 2)
        assert device.contact_closed is True

    killed_at = harness.clock.t
    writes_at_kill = len(harness.transport.writes)
    audits_at_kill = len(harness.audits)
    assert harness.transport.connected
    assert device.emitted_lease_expired() == 0
    opened_at: float | None = None
    while harness.clock.t < killed_at + LEASE_S + 1.0:
        harness.clock.advance(0.25)
        device.poll()
        if not device.contact_closed:
            opened_at = harness.clock.t
            break
    assert opened_at is not None, "contact stayed closed with the broker dead"
    assert killed_at < opened_at <= killed_at + LEASE_S
    assert opened_at == last_renew_at + LEASE_S
    assert device.lease_opened_at == [opened_at]
    assert len(harness.transport.writes) == writes_at_kill
    assert len(harness.audits) == audits_at_kill
    assert device.emitted_lease_expired() == 1
    assert harness.transport.connected

    restarted, supervisor = _restarted_broker(harness)
    await restarted.startup()
    await supervisor.serve_link(restarted.feed_line)
    assert device.emitted_lease_expired() == 0
    lease_rows = [
        (request, payload)
        for event, request, payload in harness.audits[audits_at_kill:]
        if event == AuditEvent.LEASE_EXPIRED
    ]
    assert len(lease_rows) == 1
    assert lease_rows[0][0] is None
    assert device.contact_closed is False
    assert device.lease_opened_at == [opened_at]
    assert restarted.store.pending_count() == 0
    row = harness.store.get(request_id)
    assert row is not None
    assert row.verdict == Verdict.APPROVED
    assert row.decided_by == DecidedBy.HUMAN
    _assert_audit(
        harness,
        expected=(
            *SPEC_CONSENT_APPROVE,
            AuditEvent.RELAY_CLOSED,
            AuditEvent.LEASE_EXPIRED,
        ),
        exact=True,
    )


def test_relay_gated_happy_path_cycle() -> None:
    _run(_relay_gated_happy_path_cycle())


async def _relay_gated_happy_path_cycle() -> None:
    harness = _e2e_harness(
        policies=(_rule(PolicyAction.ESCALATE, relay_gated=True),),
    )
    device = harness.device
    async with _mcp_against_http(harness.app, agent_token=harness.agent) as client:
        await _startup(harness)
        task = asyncio.create_task(client.call_tool("request_approval", TOOL_ARGS))
        armed = await _wait_armed(harness, client)
        await _human_approve(harness, str(armed["request_id"]))
        result = await asyncio.wait_for(task, timeout=3)
        released_at = harness.clock.t
        assert _text(result).startswith("APPROVED: ")
        assert device.contact_closed is True
        assert device.lease_deadline is not None
        closed_at = device.lease_deadline - LEASE_S
        assert released_at - closed_at < RENEW_S
        frames = _frames(harness.transport)
        assert len(_relay_closes(frames)) == 1
        close_index = frames.index(_relay_closes(frames)[0])
        assert "relay_renew" not in _cmds(frames)
        assert not any(
            frame.get("cmd") == "relay" and frame.get("closed") is False
            for frame in frames[close_index:]
        )
        renewed_at: list[float] = []
        while harness.clock.t + RENEW_S < closed_at + DWELL_S:
            before = _cmds(_frames(harness.transport)).count("relay_renew")
            await _advance(harness, RENEW_S)
            assert device.contact_closed is True
            if _cmds(_frames(harness.transport)).count("relay_renew") > before:
                renewed_at.append(harness.clock.t - closed_at)
        assert renewed_at == [RENEW_S * step for step in range(1, 20)]
        assert [offset for offset in renewed_at if offset > LEASE_S]
        assert max(renewed_at) < DWELL_S
        assert device.lease_opened_at == []
        await _advance(harness, closed_at + DWELL_S - harness.clock.t)
        assert device.contact_closed is False
        assert device.lease_opened_at == []
        assert device.emitted_lease_expired() == 0
    frames = _frames(harness.transport)
    opens = [
        index
        for index, frame in enumerate(frames)
        if frame.get("cmd") == "relay"
        and frame.get("closed") is False
        and index > close_index
    ]
    assert len(opens) == 1
    open_index = opens[0]
    renews = [
        index for index, frame in enumerate(frames) if frame["cmd"] == "relay_renew"
    ]
    assert len(renews) == len(renewed_at)
    assert all(close_index < index < open_index for index in renews)
    assert [
        index
        for index, frame in enumerate(frames)
        if frame["cmd"] == "disarm" and index > open_index
    ]
    order = harness.order
    close_pos = order.index("write:relay:true")
    open_pos = next(
        index
        for index, item in enumerate(order)
        if item == "write:relay:false" and index > close_pos
    )
    opened_pos = order.index("audit:relay_opened")
    disarm_pos = next(
        index
        for index, item in enumerate(order)
        if item == "write:disarm" and index > opened_pos
    )
    assert close_pos < open_pos < opened_pos < disarm_pos
    row = harness.store.get(str(armed["request_id"]))
    assert row is not None
    assert row.verdict == Verdict.APPROVED
    assert row.decided_by == DecidedBy.HUMAN
    _assert_audit(harness, expected=SPEC_GATED_APPROVE, exact=True)


def test_empty_policy_table_warden_block_still_blocks() -> None:
    _run(_empty_policy_table_warden_block_still_blocks())


async def _empty_policy_table_warden_block_still_blocks() -> None:
    harness = _e2e_harness(action="block", policies=())
    async with _mcp_against_http(harness.app, agent_token=harness.agent) as client:
        await _startup(harness)
        result = await client.call_tool("request_approval", TOOL_ARGS)
    assert _text(result).startswith("DENIED: ")
    warden = next(
        payload
        for event, _, payload in harness.audits
        if event == AuditEvent.WARDEN_VERDICT and isinstance(payload, dict)
    )
    assert warden["proposal"] == PolicyAction.BLOCK
    assert warden["resolved"] == PolicyAction.BLOCK
    rows = list(harness.store.resolved())
    assert rows[0].verdict == Verdict.DENIED
    assert rows[0].decided_by == DecidedBy.POLICY
    assert _relay_closes(_frames(harness.transport)) == []
    _assert_audit(harness)


def test_relay_gated_row_auto_approve_resolves_escalate() -> None:
    _run(_relay_gated_row_auto_approve_resolves_escalate())


async def _relay_gated_row_auto_approve_resolves_escalate() -> None:
    harness = _e2e_harness(
        action="auto_approve",
        policies=(_rule(PolicyAction.AUTO_APPROVE, relay_gated=True),),
    )
    async with _mcp_against_http(harness.app, agent_token=harness.agent) as client:
        await _startup(harness)
        task = asyncio.create_task(client.call_tool("request_approval", TOOL_ARGS))
        armed = await _wait_armed(harness, client)
        warden = next(
            payload
            for event, _, payload in harness.audits
            if event == AuditEvent.WARDEN_VERDICT and isinstance(payload, dict)
        )
        assert warden["proposal"] == PolicyAction.AUTO_APPROVE
        assert warden["resolved"] == PolicyAction.ESCALATE
        override = [
            payload
            for event, _, payload in harness.audits
            if event == AuditEvent.POLICY_OVERRIDE and isinstance(payload, dict)
        ]
        assert override
        assert override[0]["to"] == PolicyAction.ESCALATE
        await _human_deny(harness, str(armed["request_id"]))
        await task
    _assert_audit(harness)


def test_device_reset_mid_request_is_denied() -> None:
    _run(_device_reset_mid_request_is_denied())


async def _device_reset_mid_request_is_denied() -> None:
    harness = _e2e_harness()
    async with _mcp_against_http(harness.app, agent_token=harness.agent) as client:
        await _startup(harness)
        task = asyncio.create_task(client.call_tool("request_approval", TOOL_ARGS))
        armed = await _wait_armed(harness, client)
        await harness.broker.on_event(BootEvent(fw="1.0.0", t=999))
        await harness.broker.pump()
        result = await task
    text = _text(result)
    assert text.startswith("DENIED: ")
    assert "APPROVED" not in text
    row = harness.store.get(str(armed["request_id"]))
    assert row is not None
    assert row.verdict == Verdict.DENIED
    assert row.reason == "device_reset"
    assert row.decided_by == DecidedBy.SYSTEM
    assert row.verdict != Verdict.APPROVED
    assert _relay_closes(_frames(harness.transport)) == []
    _assert_audit(harness)


def test_link_loss_mid_request_is_link_lost() -> None:
    _run(_link_loss_mid_request_is_link_lost())


async def _link_loss_mid_request_is_link_lost() -> None:
    harness = _e2e_harness()
    async with _mcp_against_http(harness.app, agent_token=harness.agent) as client:
        await _startup(harness)
        task = asyncio.create_task(client.call_tool("request_approval", TOOL_ARGS))
        armed = await _wait_armed(harness, client)
        harness.clock.advance(3.001)
        await harness.broker.pump()
        result = await task
    text = _text(result)
    assert "link_lost" in text
    assert text.startswith("DENIED:")
    row = harness.store.get(str(armed["request_id"]))
    assert row is not None
    assert row.verdict == Verdict.LINK_LOST
    assert row.verdict != Verdict.DENIED
    assert row.decided_by == DecidedBy.SYSTEM
    assert harness.device.contact_closed is False
    assert _relay_closes(_frames(harness.transport)) == []
    _assert_audit(harness)
    stored = [(item.event, item.request_id) for item in _stored_audit_rows()]
    safe_at = stored.index((AuditEvent.SAFE_STATE, None))
    released_at = stored.index((AuditEvent.RESOLVED, row.id))
    assert safe_at < released_at


def test_high_risk_readability_t1() -> None:
    _run(_high_risk_readability_t1())


async def _high_risk_readability_t1() -> None:
    harness = _e2e_harness(action="escalate", risk_class="high")
    async with _mcp_against_http(harness.app, agent_token=harness.agent) as client:
        await _startup(harness)
        before = len(harness.transport.writes)
        task = asyncio.create_task(client.call_tool("request_approval", T1_ARGS))
        armed = await _wait_armed(harness, client)
        short_code = str(armed["short_code"])
        lcd = _lcd_text(_frames(harness.transport)[before:])
        assert short_code in lcd
        assert "SEE READER" in lcd
        for ident in ("users_production", "users_prod_bak"):
            assert ident not in lcd
            assert ident[:16] not in lcd
            assert ident[:8] not in lcd
        watcher, inner = _watcher(harness)
        try:
            snapshot = await watcher.tick()
            assert snapshot.short_code == short_code
            assert "users_production" in snapshot.tool_args_text
            assert "users_prod_bak" in snapshot.tool_args_text
            assert snapshot.tool_args == COLLIDING_ARGS
        finally:
            await inner.aclose()
        await _human_deny(harness, str(armed["request_id"]))
        await task
    _assert_audit(harness, expected=SPEC_CONSENT_APPROVE, exact=True)


def test_rearming_mints_fresh_short_code() -> None:
    _run(_rearming_mints_fresh_short_code())


async def _rearming_mints_fresh_short_code() -> None:
    harness = _e2e_harness(risk_class="high")
    async with _mcp_against_http(harness.app, agent_token=harness.agent) as client:
        await _startup(harness)
        task = asyncio.create_task(client.call_tool("request_approval", T1_ARGS))
        armed = await _wait_armed(harness, client)
        first = str(armed["short_code"])
        request_id = str(armed["request_id"])
        watcher, inner = _watcher(harness)
        try:
            stale = await watcher.tick()
            assert stale.short_code == first
            await harness.broker.drive_arm(request_id)
            live = await watcher.tick()
            second = str(live.short_code)
            assert first != second
            assert live.short_code != stale.short_code
            assert live.request_id == request_id
            async with _client(harness) as http:
                pending = await http.get(
                    "/pending", headers=_auth(harness.ui_ro)
                )
                assert pending.json()["armed"]["short_code"] == second
        finally:
            await inner.aclose()
        await _human_deny(harness, request_id)
        await task
    _assert_audit(harness)


def test_mismatched_req_button_does_not_close_relay() -> None:
    _run(_mismatched_req_button_does_not_close_relay())


async def _mismatched_req_button_does_not_close_relay() -> None:
    harness = _e2e_harness(
        policies=(_rule(PolicyAction.ESCALATE, relay_gated=True),),
    )
    async with _mcp_against_http(harness.app, agent_token=harness.agent) as client:
        await _startup(harness)
        task = asyncio.create_task(client.call_tool("request_approval", TOOL_ARGS))
        armed = await _wait_armed(harness, client)
        request_id = str(armed["request_id"])
        device_t = int(harness.clock.t * 1000) + 10_000
        await harness.broker.on_event(
            TickEvent(
                dial=5,
                relay=False,
                armed=True,
                lease_ms=0,
                btns=0,
                t=device_t,
            )
        )
        await harness.broker.on_event(
            ButtonEvent(which="approve", req=MISMATCHED_REQ, t=device_t + 50)
        )
        await asyncio.sleep(0)
        await harness.broker.pump()
        assert not task.done()
        assert _relay_closes(_frames(harness.transport)) == []
        assert harness.device.contact_closed is False
        row = harness.store.get(request_id)
        assert row is not None
        assert row.verdict is None
        await _human_deny(harness, request_id)
        result = await task
    assert _text(result).startswith("DENIED: ")
    _assert_audit(harness, expected=SPEC_CONSENT_APPROVE, exact=True)


def test_second_press_in_dead_time_binds_to_nothing() -> None:
    _run(_second_press_in_dead_time_binds_to_nothing())


async def _second_press_in_dead_time_binds_to_nothing() -> None:
    harness = _e2e_harness()
    second_args = {
        "tool_name": "db.truncate_table",
        "tool_args": {"table": "users_backup"},
        "justification": "second in line",
    }
    async with _mcp_against_http(harness.app, agent_token=harness.agent) as client:
        await _startup(harness)
        first_task = asyncio.create_task(
            client.call_tool("request_approval", TOOL_ARGS)
        )
        first = await _wait_armed(harness, client)
        second_task = asyncio.create_task(
            client.call_tool("request_approval", second_args)
        )
        await asyncio.sleep(0)
        await harness.broker.pump()
        assert harness.store.pending_count() == 2
        await _human_approve(harness, str(first["request_id"]))
        first_result = await first_task
        assert _text(first_result).startswith("APPROVED: ")
        assert not second_task.done()
        pending = [row for row in harness.store.pending()]
        assert len(pending) == 1
        second_id = pending[0].id
        device_t = int(harness.clock.t * 1000) + 50
        await harness.broker.on_event(
            ButtonEvent(which="approve", req=second_id, t=device_t)
        )
        await asyncio.sleep(0)
        await harness.broker.pump()
        assert not second_task.done()
        second_row = harness.store.get(second_id)
        assert second_row is not None
        assert second_row.verdict is None
        assert harness.broker.armed_id is None
        await _advance(harness, 2.0, armed=False)
        second_armed = await _wait_armed(harness, client)
        assert second_armed["request_id"] == second_id
        await _human_deny(harness, second_id)
        second_result = await second_task
    assert _text(second_result).startswith("DENIED: ")
    _assert_audit(harness)


def test_poisoned_requests_never_reach_the_production_audit_chain() -> None:
    """Every vector here once raised inside append() and took the broker down."""
    _run(_poisoned_requests_production_chain())


async def _poisoned_requests_production_chain() -> None:
    harness = _e2e_harness()
    async with _client(harness) as client:
        await _startup(harness)
        victim = asyncio.create_task(_post_approval(client, harness.agent))
        armed = await _wait_armed(harness, client)
        for name in (
            "tool_args_nan",
            "tool_args_nested_infinity",
            "nul_in_actor",
            "nul_in_nested_tool_args_value",
            "nul_in_tool_args_key",
            "tool_args_lone_surrogate",
            "actor_is_nan",
            "nul_at_deepest_legal_level",
        ):
            response = await _post_raw(client, POISONED_BODIES[name], harness.agent)
            assert response.status_code == 422, name
        assert harness.supervisor.healthy is True
        assert harness.store.pending_count() == 1
        await _human_deny(harness, str(armed["request_id"]))
        body = (await victim).json()
    assert body["verdict"] == Verdict.DENIED
    assert body["decided_by"] == DecidedBy.HUMAN
    _assert_audit(harness, expected=SPEC_CONSENT_APPROVE, exact=True)


@pytest.mark.parametrize("container", ["object", "array"])
@pytest.mark.parametrize("depth", TOO_DEEP_TOOL_ARGS)
def test_tool_args_too_deep_never_reaches_the_production_chain(
    depth: int, container: str
) -> None:
    """97 and 120 broke GET /pending and GET /audit; 480 and 700 broke append().

    Either way the catch-all entered the safe state and the armed request was
    released as link_lost.
    """
    _run(_too_deep_production_chain(depth, container))


async def _too_deep_production_chain(depth: int, container: str) -> None:
    harness = _e2e_harness()
    async with _client(harness) as client:
        await _startup(harness)
        victim = asyncio.create_task(_post_approval(client, harness.agent))
        victim_id = str((await _wait_armed(harness, client))["request_id"])

        hostile = await _post_settled(
            harness, client, _nested_tool_args(depth, container=container)
        )

        assert hostile.done(), "accepted and queued behind the armed request"
        assert hostile.result().status_code == 422
        for path in ("/pending", "/audit"):
            read = await client.get(path, headers=_auth(harness.ui_ro))
            assert read.status_code == 200, path
        assert harness.supervisor.healthy is True
        assert harness.broker.armed_id == victim_id
        assert not victim.done()
        await _human_approve(harness, victim_id)
        body = (await asyncio.wait_for(victim, timeout=5)).json()
    assert body["verdict"] == Verdict.APPROVED
    assert body["decided_by"] == DecidedBy.HUMAN
    assert AuditEvent.SAFE_STATE not in [row.event for row in _stored_audit_rows()]
    _assert_audit(harness, expected=SPEC_CONSENT_APPROVE, exact=True)


def test_deepest_legal_tool_args_round_trips_the_production_chain() -> None:
    """The bound leaves room: stored, read back, rendered, and human-approved."""
    _run(_deepest_legal_production_chain())


async def _deepest_legal_production_chain() -> None:
    deep = _nested_tool_args(MAX_TOOL_ARGS_DEPTH)
    harness = _e2e_harness()
    async with _client(harness) as client:
        await _startup(harness)
        victim = asyncio.create_task(_post_approval(client, harness.agent))
        victim_id = str((await _wait_armed(harness, client))["request_id"])

        request = await _post_settled(harness, client, deep)

        assert not request.done()
        for path in ("/pending", "/audit"):
            read = await client.get(path, headers=_auth(harness.ui_ro))
            assert read.status_code == 200, path
        await _human_deny(harness, victim_id)
        victim_body = (await asyncio.wait_for(victim, timeout=5)).json()
        assert victim_body["decided_by"] == DecidedBy.HUMAN
        await _advance(harness, 2.0, armed=False)
        armed = await _wait_armed(harness, client)
        watcher, inner = _watcher(harness)
        try:
            snapshot = await watcher.tick()
        finally:
            await inner.aclose()
        assert snapshot.tool_args == deep
        await _human_approve(harness, str(armed["request_id"]))
        body = (await asyncio.wait_for(request, timeout=5)).json()
    assert body["verdict"] == Verdict.APPROVED
    assert body["decided_by"] == DecidedBy.HUMAN
    [stored] = [
        row.payload
        for row in _stored_audit_rows()
        if row.event == AuditEvent.REQUEST_CREATED
        and row.request_id == body["request_id"]
    ]
    assert stored["tool_args"] == deep
    assert AuditEvent.SAFE_STATE not in [row.event for row in _stored_audit_rows()]
    _assert_audit(harness)


def test_escaped_warden_reasoning_is_written_through_the_production_chain() -> None:
    """The real jsonb cast and hash accept what the Warden escaped.

    pg8000 leaves its connection unusable after the client-side encode
    error a lone surrogate causes, so the pool is dropped before the run.
    """
    _run(_escaped_reasoning_production_chain())


async def _escaped_reasoning_production_chain() -> None:
    raw = "surrogate \ud800 nul \x00 kept: esc \x1b[2J bell \x07 lf \n tab \t \u00e9"
    escaped = (
        "surrogate \\ud800 nul \\x00 kept: esc \x1b[2J bell \x07 lf \n tab \t \u00e9"
    )
    for unrecordable in UNRECORDABLE.values():
        with pytest.raises((UnicodeEncodeError, StatementError)):
            audit.append(
                AuditEvent.WARDEN_VERDICT, None, {"reasoning": unrecordable[0]}
            )
    application_engine().dispose()
    assert _stored_audit_rows() == []

    warden = Warden(
        ScriptedClient(
            [
                _text_message(_proposal_json("escalate")),
                _text_message(_proposal_json("block", reasoning=raw)),
            ]
        ),
        RecordingSession(),
    )
    harness = _e2e_harness(warden=warden)
    async with _client(harness) as client:
        await _startup(harness)
        victim = asyncio.create_task(_post_approval(client, harness.agent))
        victim_id = str((await _wait_armed(harness, client))["request_id"])

        response = await _post_approval(
            client, harness.agent, {**AGENT_BODY, "tool_name": "db.wipe"}
        )

        assert response.status_code == 200
        body = response.json()
        assert body["verdict"] == Verdict.DENIED
        assert body["decided_by"] == DecidedBy.POLICY
        assert body["reason"] == escaped
        assert harness.supervisor.healthy is True
        assert harness.broker.armed_id == victim_id
        assert not victim.done()
        await _human_deny(harness, victim_id)
        assert (await victim).json()["decided_by"] == DecidedBy.HUMAN

    _assert_audit(harness)
    stored = {
        row.event: row.payload
        for row in _stored_audit_rows()
        if row.request_id == body["request_id"]
    }
    assert stored[AuditEvent.WARDEN_VERDICT]["reasoning"] == escaped
    assert stored[AuditEvent.RESOLVED]["reason"] == escaped


def test_escaped_warden_assessment_is_storable_in_postgres() -> None:
    """warden_assessments is text and jsonb too, and add() runs during triage."""
    raw = "bad \ud800 \x00 text"
    escaped = "bad \\ud800 \\x00 text"
    request_id = secrets.token_hex(4)
    client = ScriptedClient(
        [
            _tool_use(raw, {raw: [raw]}),
            _text_message(
                _proposal_json("escalate", blast_radius=raw, reasoning=raw),
                model=raw,
            ),
        ]
    )
    with session_factory()() as session:
        session.add(
            Request(
                id=request_id,
                actor="claude-code/session-4f2a",
                tool_name="db.drop_table",
                tool_args={},
                justification="cleanup stale rows",
                risk_class="medium",
            )
        )
        session.flush()
        result = Warden(client, session).triage(_request(request_id=request_id), dial=0)
        session.flush()
        stored = session.execute(
            select(
                WardenAssessment.model,
                WardenAssessment.blast_radius,
                WardenAssessment.reasoning,
                WardenAssessment.tool_calls,
            ).where(WardenAssessment.id == result.assessment.id)
        ).one()
        session.rollback()

    assert tuple(stored) == (
        escaped,
        escaped,
        escaped,
        [
            {
                "name": escaped,
                "input": {escaped: [escaped]},
                "output": {"error": "unknown tool", "name": escaped},
            }
        ],
    )


def _stored_events() -> list[str]:
    return [row.event for row in _stored_audit_rows()]


@pytest.mark.parametrize("case", sorted(NEVER_CASES))
def test_never_widens_no_tool_through_the_production_chain(case: str) -> None:
    """Production append(), a Warden that proposes auto_approve, min_dial 10.

    Before the fix the first three cases answered the next request
    approved/warden_auto with no human and, for lamp.on, no relay close.
    """
    never = NEVER_CASES[case]
    harness = _e2e_harness(action="auto_approve", policies=never.policies)
    _run(_never_then_probe(harness, never))
    assert harness.device.contact_closed is False
    assert not [
        payload
        for event, _, payload in harness.audits
        if event == AuditEvent.RESOLVED
        and isinstance(payload, dict)
        and payload.get("decided_by") == DecidedBy.WARDEN_AUTO
    ]
    assert AuditEvent.SAFE_STATE not in _stored_events()
    _assert_audit(harness)


@pytest.mark.parametrize("vector", sorted(OVERSIZED))
def test_oversized_request_never_reaches_the_production_chain(vector: str) -> None:
    """A 2**28-byte tool_args string used to pass I1 and reach append().

    PostgreSQL refused it (54000, jsonb string too long), the handler raised
    into the catch-all, Rule 5 wrote safe_state, and the armed request was
    released as link_lost/system.
    """
    status, detail, build = OVERSIZED[vector]
    harness = _e2e_harness()
    _run(_oversized_refused_alone(harness, build(), status=status, detail=detail))
    assert AuditEvent.SAFE_STATE not in _stored_events()
    _assert_audit(harness, expected=SPEC_CONSENT_APPROVE, exact=True)


def _long_printing_numbers() -> dict[str, object]:
    """Python writes each in 6 bytes; PostgreSQL's jsonb text prints 300 or more."""
    empty = _record_bytes({**AGENT_BODY, "tool_args": {"n": []}})
    count = (MAX_RECORD_BYTES - empty + 1) // 7
    record: dict[str, object] = {
        **AGENT_BODY,
        "tool_args": {"n": [1e308 if index % 2 else 5e-324 for index in range(count)]},
    }
    assert MAX_RECORD_BYTES - 7 < _record_bytes(record) <= MAX_RECORD_BYTES
    return record


LARGEST_RECORDS: dict[str, Callable[[], dict[str, object]]] = {
    "ascii_string": lambda: _record_of(MAX_RECORD_BYTES),
    "four_byte_string": lambda: _record_of(MAX_RECORD_BYTES, char="\U0001f600"),
    "numbers_postgres_prints_long": _long_printing_numbers,
}


@pytest.mark.parametrize("shape", sorted(LARGEST_RECORDS))
def test_largest_recordable_request_round_trips_the_production_chain(
    shape: str,
) -> None:
    """The bound leaves room: stored, read back, armed, and human-approved."""
    record = LARGEST_RECORDS[shape]()
    harness = _e2e_harness()
    body = asyncio.run(_largest_record_round_trip(harness, record))
    [stored] = [
        row.payload
        for row in _stored_audit_rows()
        if row.event == AuditEvent.REQUEST_CREATED
        and row.request_id == body["request_id"]
    ]
    restored = json.loads(json.dumps(stored["tool_args"]), parse_int=float)
    assert restored == record["tool_args"]
    with session_factory()() as session:
        stored_bytes = session.execute(
            text(
                "SELECT octet_length(CAST(payload AS text)) FROM audit_log "
                "WHERE event = 'request_created' AND request_id = :request_id"
            ),
            {"request_id": body["request_id"]},
        ).scalar_one()
    if shape == "numbers_postgres_prints_long":
        assert stored_bytes > 40 * MAX_RECORD_BYTES
    assert AuditEvent.SAFE_STATE not in _stored_events()
    _assert_audit(harness)


def test_oversized_mcp_call_is_denied_for_that_call_alone() -> None:
    _run(_oversized_mcp_call())


async def _oversized_mcp_call() -> None:
    harness = _e2e_harness()
    async with _client(harness) as client:
        await _startup(harness)
        victim = asyncio.create_task(_post_approval(client, harness.agent))
        victim_id = str((await _wait_armed(harness, client))["request_id"])
        async with _mcp_against_http(harness.app, agent_token=harness.agent) as mcp:
            result = await asyncio.wait_for(
                mcp.call_tool(
                    "request_approval",
                    {**TOOL_ARGS, "tool_args": {"blob": "a" * MAX_RECORD_BYTES}},
                ),
                timeout=5,
            )
        assert _text(result).startswith("DENIED: ")
        assert harness.supervisor.healthy is True
        assert harness.broker.armed_id == victim_id
        assert harness.store.pending_count() == 1
        await _human_approve(harness, victim_id)
        body = (await asyncio.wait_for(victim, timeout=5)).json()
    assert body["verdict"] == Verdict.APPROVED
    assert body["decided_by"] == DecidedBy.HUMAN
    assert AuditEvent.SAFE_STATE not in _stored_events()
    _assert_audit(harness, expected=SPEC_CONSENT_APPROVE, exact=True)
