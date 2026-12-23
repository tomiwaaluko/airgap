"""Broker blocking approval: in-process verdicts, no HTTP resolver."""

from __future__ import annotations

import asyncio
import itertools
import json
import threading
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from concurrent.futures import Executor, Future
from dataclasses import dataclass
from typing import Any, cast

import pytest
from httpx import ASGITransport, AsyncClient
from hypothesis import assume, given, settings
from hypothesis import strategies as st
from test_seed_demo import run_broker, seed_demo
from test_supervisor import (
    AutoAckTransport,
    Clock,
    StallingTransport,
    WirePort,
    tick_line,
    wired,
)
from test_warden import (
    UNRECORDABLE,
    RecordingSession,
    ScriptedClient,
    StubMessage,
    _proposal_json,
    _text_message,
)

from airgap.broker import (
    BIND_HOST,
    INBOUND_CEILING,
    LCD_WINDOW_S,
    MAX_BODY_BYTES,
    MAX_RECORD_BYTES,
    MAX_TOOL_ARGS_DEPTH,
    MAX_TOOL_PATTERN_BYTES,
    POLICY_WRITE_RETRY_S,
    ApprovalIn,
    PolicyUpdate,
    RequestStore,
    StoredRequest,
    create_app,
)
from airgap.policy import (
    PolicyRule,
    literal_pattern,
    resolve,
    strictest_rule,
)
from airgap.protocol import Ack, BootEvent, ButtonEvent, PingCommand, TickEvent
from airgap.supervisor import Supervisor
from airgap.transport import AckTimeout
from airgap.vocab import AuditEvent, DecidedBy, PolicyAction, Verdict
from airgap.warden import Warden

AGENT_BODY: dict[str, object] = {
    "actor": "claude-code/session-4f2a",
    "tool_name": "db.drop_table",
    "tool_args": {"table": "users_backup"},
    "justification": "cleaning up staging",
}
UI_ORIGIN = "http://127.0.0.1:5173"
HIGH_ARG = "users_production_backup"


@dataclass
class Harness:
    app: Any
    broker: Any
    transport: AutoAckTransport
    clock: Clock
    supervisor: Supervisor
    store: RequestStore
    audits: list[tuple[str, str | None, object]]
    order: list[str]
    tokens: dict[str, str]
    csrf_secret: str

    @property
    def agent(self) -> str:
        return self.tokens["agent"]

    @property
    def ui(self) -> str:
        return self.tokens["ui"]

    @property
    def ui_ro(self) -> str:
        return self.tokens["ui_ro"]


def _frames(transport: AutoAckTransport) -> list[dict[str, object]]:
    return [json.loads(frame.decode("ascii")) for frame in transport.writes]


def _cmds(frames: Sequence[Mapping[str, object]]) -> list[str]:
    return [str(frame["cmd"]) for frame in frames]


class InlineExecutor(Executor):
    """Run triage on the loop thread so queue-order assertions stay deterministic.

    Production triage runs on a worker thread; the tests that prove the event
    loop stays live during triage build their broker without this executor.
    """

    def submit(
        self, fn: Callable[..., Any], /, *args: Any, **kwargs: Any
    ) -> Future[Any]:
        future: Future[Any] = Future()
        try:
            future.set_result(fn(*args, **kwargs))
        except BaseException as exc:
            future.set_exception(exc)
        return future


class RepeatClient:
    """Return the same proposal on every Messages API call."""

    def __init__(self, message: StubMessage) -> None:
        self._message = message
        self.messages = self

    def create(self, **kwargs: Any) -> StubMessage:
        del kwargs
        return self._message


def _warden(action: str, *, risk_class: str = "medium") -> Warden:
    return Warden(
        RepeatClient(_text_message(_proposal_json(action, risk_class=risk_class))),
        RecordingSession(),
    )


def _rule(
    action: PolicyAction,
    *,
    pattern: str = "*",
    relay_gated: bool = False,
    min_dial: int = 10,
) -> PolicyRule:
    return PolicyRule(
        tool_pattern=pattern,
        min_dial=min_dial,
        action=action,
        relay_gated=relay_gated,
    )


def _harness(
    *,
    action: str = "escalate",
    risk_class: str = "medium",
    policies: Sequence[PolicyRule] = (),
    store: RequestStore | None = None,
    expiry_s: float = 30 * 60,
    dial: int = 0,
    host_loop: bool = False,
    warden: Warden | None = None,
    inline_triage: bool = True,
    transport: AutoAckTransport | None = None,
    on_audit_hook: Callable[[str], None] | None = None,
    strict_audit: bool = False,
    on_policy_write: Callable[[PolicyRule, str], None] | None = None,
    on_policy_edit: Callable[[PolicyRule, str, Mapping[str, object]], None]
    | None = None,
) -> Harness:
    clock = Clock()
    transport = transport or AutoAckTransport()
    order: list[str] = []
    audits: list[tuple[str, str | None, object]] = []
    original_write = transport.write

    async def tracked_write(frame: bytes) -> Any:
        payload = json.loads(frame.decode("ascii"))
        order.append(f"write:{payload['cmd']}")
        return await original_write(frame)

    transport.write = tracked_write  # type: ignore[method-assign]

    def on_audit(event: str, request_id: str | None, payload: object) -> None:
        name = str(event)
        if on_audit_hook is not None:
            on_audit_hook(name)
        if strict_audit:
            _jsonb_audit(payload)
        audits.append((name, request_id, payload))
        order.append(f"audit:{name}")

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
        store=store,
        csrf_secret="csrf-test-secret",
        host_loop=host_loop,
        triage_executor=InlineExecutor() if inline_triage else None,
        on_policy_write=on_policy_write,
        on_policy_edit=on_policy_edit,
    )
    return Harness(
        app=app,
        broker=app.state.broker,
        transport=transport,
        clock=clock,
        supervisor=supervisor,
        store=app.state.broker.store,
        audits=audits,
        order=order,
        tokens=dict(app.state.tokens),
        csrf_secret=str(app.state.csrf_secret),
    )


def _jsonb_audit(payload: object) -> None:
    """Refuse what audit.append and its jsonb cast refuse, without Postgres."""
    encoded = json.dumps(
        payload,
        allow_nan=False,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    )
    if "\\u0000" in encoded:
        raise ValueError("unsupported Unicode escape sequence")
    encoded.encode("utf-8")


def _client(harness: Harness) -> AsyncClient:
    return AsyncClient(
        transport=ASGITransport(app=harness.app),
        base_url="http://127.0.0.1",
    )


def _auth(token: str, **headers: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}", **headers}


def _tick(*, t: int, btns: int = 0, armed: bool = False) -> TickEvent:
    return TickEvent(
        dial=5,
        relay=False,
        armed=armed,
        lease_ms=0,
        btns=btns,
        t=t,
    )


async def _wait_for(predicate: Callable[[], bool], *, steps: int = 200) -> None:
    for _ in range(steps):
        if predicate():
            return
        await asyncio.sleep(0)
    raise AssertionError("condition was not met")


async def _startup(harness: Harness) -> None:
    await harness.broker.startup()
    await harness.broker.on_event(_tick(t=100, btns=0))
    await harness.broker.pump()


async def _post_approval(
    client: AsyncClient,
    token: str,
    body: Mapping[str, object] | None = None,
    extra_headers: Mapping[str, str] | None = None,
) -> Any:
    headers = _auth(token)
    if extra_headers:
        headers.update(extra_headers)
    return await client.post(
        "/request_approval", json=dict(body or AGENT_BODY), headers=headers
    )


async def _wait_armed(harness: Harness, client: AsyncClient) -> dict[str, object]:
    del client
    await _wait_for(lambda: harness.broker.armed_id is not None)
    await _wait_for(
        lambda: any(
            frame.get("cmd") == "arm" and frame.get("req") == harness.broker.armed_id
            for frame in _frames(harness.transport)
        )
    )
    payload = harness.broker.pending_payload()
    armed = payload["armed"]
    assert armed is not None
    return cast(dict[str, object], armed)


async def _human_approve(harness: Harness, request_id: str) -> None:
    device_t = int(harness.clock.t * 1000) + 10_000
    await harness.broker.on_event(_tick(t=device_t, btns=0, armed=True))
    await harness.broker.on_event(
        ButtonEvent(which="approve", req=request_id, t=device_t + 50)
    )
    await asyncio.sleep(0)
    await harness.broker.pump()


async def _human_deny(
    harness: Harness, request_id: str, *, which: str = "deny"
) -> None:
    device_t = int(harness.clock.t * 1000) + 10_000
    await harness.broker.on_event(_tick(t=device_t, btns=0, armed=True))
    await harness.broker.on_event(
        ButtonEvent(which=cast(Any, which), req=request_id, t=device_t + 50)
    )
    await asyncio.sleep(0)
    await harness.broker.pump()


def _run(coro: Awaitable[None]) -> None:
    asyncio.run(coro)


def test_blocks_until_resolved_then_returns_verdict() -> None:
    _run(_blocks_until_resolved())


async def _blocks_until_resolved() -> None:
    harness = _harness()
    async with _client(harness) as client:
        await _startup(harness)
        task = asyncio.create_task(_post_approval(client, harness.agent))
        armed = await _wait_armed(harness, client)
        assert not task.done()
        await _human_approve(harness, str(armed["request_id"]))
        response = await task
        assert response.status_code == 200
        body = response.json()
        assert body["verdict"] == Verdict.APPROVED
        assert body["decided_by"] == DecidedBy.HUMAN
        assert body["approved"] is True
        assert body["request_id"] == armed["request_id"]


def test_route_table_has_no_resolver_for_any_decided_by() -> None:
    _run(_route_table_has_no_resolver())


async def _route_table_has_no_resolver() -> None:
    harness = _harness()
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

    async with _client(harness) as client:
        await _startup(harness)
        task = asyncio.create_task(_post_approval(client, harness.agent))
        armed = await _wait_armed(harness, client)
        request_id = str(armed["request_id"])
        spoof = {
            "verdict": "approved",
            "decided_by": "human",
            "approved": True,
            "request_id": request_id,
        }
        for method, path in sorted(mutating):
            concrete = path.replace("{pattern}", "db.drop_table")
            headers = _auth(harness.ui, **{"X-CSRF-Token": harness.csrf_secret})
            if method == "POST" and path == "/request_approval":
                headers = _auth(harness.agent)
            await client.request(method, concrete, json=spoof, headers=headers)
        assert not task.done()
        pending = await client.get("/pending", headers=_auth(harness.ui_ro))
        assert pending.json()["armed"]["request_id"] == request_id
        await _human_deny(harness, request_id)
        response = await task
        assert response.json()["verdict"] == Verdict.DENIED
        assert response.json()["decided_by"] == DecidedBy.HUMAN


def test_token_scopes_isolated_in_all_six_directions() -> None:
    _run(_token_scopes_isolated())


async def _token_scopes_isolated() -> None:
    harness = _harness()
    async with _client(harness) as client:
        await _startup(harness)
        assert (
            await client.get("/pending", headers=_auth(harness.agent))
        ).status_code == 403
        assert (
            await client.put(
                "/policies/db.drop_table",
                json={"action": "block", "min_dial": 10, "relay_gated": False},
                headers=_auth(harness.agent, **{"X-CSRF-Token": harness.csrf_secret}),
            )
        ).status_code == 403
        assert (await _post_approval(client, harness.ui)).status_code == 403
        assert (await _post_approval(client, harness.ui_ro)).status_code == 403
        assert (
            await client.put(
                "/policies/db.drop_table",
                json={"action": "block", "min_dial": 10, "relay_gated": False},
                headers=_auth(harness.ui_ro, **{"X-CSRF-Token": harness.csrf_secret}),
            )
        ).status_code == 403
        pending = await client.get("/pending", headers=_auth(harness.ui))
        assert pending.status_code == 200
        policies = await client.get("/policies", headers=_auth(harness.ui_ro))
        assert policies.status_code == 200


def test_ui_ro_put_policies_is_403() -> None:
    _run(_ui_ro_put_is_403())


async def _ui_ro_put_is_403() -> None:
    harness = _harness()
    async with _client(harness) as client:
        await _startup(harness)
        response = await client.put(
            "/policies/db.drop_table",
            json={"action": "escalate", "min_dial": 10, "relay_gated": False},
            headers=_auth(harness.ui_ro, **{"X-CSRF-Token": harness.csrf_secret}),
        )
        assert response.status_code == 403


def test_origin_keys_on_token_scope_not_route() -> None:
    _run(_origin_keys_on_scope())


async def _origin_keys_on_scope() -> None:
    harness = _harness()
    async with _client(harness) as client:
        await _startup(harness)
        agent = await _post_approval(
            client,
            harness.agent,
            extra_headers={"Origin": UI_ORIGIN},
        )
        assert agent.status_code in {400, 403}
        ui_ro = await client.get(
            "/pending",
            headers=_auth(harness.ui_ro, Origin=UI_ORIGIN),
        )
        assert ui_ro.status_code in {400, 403}
        ui_ok = await client.get(
            "/pending",
            headers=_auth(harness.ui, Origin=UI_ORIGIN),
        )
        assert ui_ok.status_code == 200
        ui_bad = await client.get(
            "/pending",
            headers=_auth(harness.ui, Origin="http://evil.example"),
        )
        assert ui_bad.status_code in {400, 403}


def test_high_risk_lcd_shows_short_code_not_argument_prefix() -> None:
    _run(_high_risk_lcd())


async def _high_risk_lcd() -> None:
    harness = _harness(action="escalate", risk_class="high")
    body = {
        **AGENT_BODY,
        "tool_args": {"table": HIGH_ARG},
        "justification": "drop production lookalike",
    }
    async with _client(harness) as client:
        await _startup(harness)
        writes_before = len(harness.transport.writes)
        task = asyncio.create_task(_post_approval(client, harness.agent, body))
        armed = await _wait_armed(harness, client)
        short_code = str(armed["short_code"])
        assert short_code
        assert short_code.lower() not in str(armed["request_id"])
        lcd_text = " ".join(
            f"{frame.get('l1', '')} {frame.get('l2', '')}"
            for frame in _frames(harness.transport)[writes_before:]
            if frame.get("cmd") == "lcd"
        )
        assert short_code in lcd_text
        assert "SEE READER" in lcd_text
        assert HIGH_ARG not in lcd_text
        assert HIGH_ARG[:16] not in lcd_text
        assert HIGH_ARG[:8] not in lcd_text
        await _human_deny(harness, str(armed["request_id"]))
        await task


def test_rearm_mints_a_different_short_code() -> None:
    _run(_rearm_mints_different_code())


async def _rearm_mints_different_code() -> None:
    harness = _harness(risk_class="high")
    async with _client(harness) as client:
        await _startup(harness)
        task = asyncio.create_task(_post_approval(client, harness.agent))
        armed = await _wait_armed(harness, client)
        first = str(armed["short_code"])
        request_id = str(armed["request_id"])
        await harness.broker.drive_arm(request_id)
        again = await client.get("/pending", headers=_auth(harness.ui_ro))
        second = str(again.json()["armed"]["short_code"])
        assert first != second
        await _human_deny(harness, request_id)
        await task


def test_audit_armed_before_arm_frame_and_resolved_before_release() -> None:
    _run(_audit_ordering())


async def _audit_ordering() -> None:
    harness = _harness()
    async with _client(harness) as client:
        await _startup(harness)
        task = asyncio.create_task(_post_approval(client, harness.agent))
        armed = await _wait_armed(harness, client)
        assert harness.order.index("audit:armed") < harness.order.index("write:arm")
        await _human_approve(harness, str(armed["request_id"]))
        response = await task
        assert response.status_code == 200
        assert harness.order.index("audit:resolved") < len(harness.order)
        created = [event for event, _, _ in harness.audits]
        assert created[0] == AuditEvent.REQUEST_CREATED
        assert AuditEvent.WARDEN_VERDICT in created
        assert created.index(AuditEvent.REQUEST_CREATED) < created.index(
            AuditEvent.WARDEN_VERDICT
        )


def test_second_request_stays_blocked_until_first_resolves_and_dead_time() -> None:
    _run(_fifo_and_dead_time())


async def _fifo_and_dead_time() -> None:
    harness = _harness()
    second_body = {
        **AGENT_BODY,
        "tool_name": "db.truncate_table",
        "justification": "second in line",
    }
    async with _client(harness) as client:
        await _startup(harness)
        first_task = asyncio.create_task(
            harness.broker.request_approval(ApprovalIn.model_validate(AGENT_BODY))
        )
        first = await asyncio.wait_for(_wait_armed(harness, client), timeout=3)
        second_task = asyncio.create_task(
            harness.broker.request_approval(ApprovalIn.model_validate(second_body))
        )
        await asyncio.wait_for(
            _wait_for(lambda: harness.store.pending_count() == 2), timeout=3
        )
        payload = harness.broker.pending_payload()
        assert payload["armed"] is not None
        assert payload["armed"]["request_id"] == first["request_id"]
        assert len(payload["queue"]) == 1
        assert payload["queue"][0]["short_code"] is None
        assert not first_task.done()
        assert not second_task.done()
        await _human_approve(harness, str(first["request_id"]))
        first_out = await asyncio.wait_for(first_task, timeout=3)
        assert first_out.verdict == Verdict.APPROVED
        assert not second_task.done()
        assert harness.broker.pending_payload()["armed"] is None
        await asyncio.wait_for(harness.broker.pump(), timeout=3)
        assert harness.broker.pending_payload()["armed"] is None
        harness.clock.advance(2.0)
        await asyncio.wait_for(
            harness.broker.on_event(_tick(t=3000, btns=0)), timeout=3
        )
        await asyncio.wait_for(harness.broker.pump(), timeout=3)
        second = await asyncio.wait_for(_wait_armed(harness, client), timeout=3)
        assert second["request_id"] != first["request_id"]
        await _human_approve(harness, str(second["request_id"]))
        second_out = await asyncio.wait_for(second_task, timeout=3)
        assert second_out.verdict == Verdict.APPROVED


def test_expiry_resolves_expired_not_denied() -> None:
    _run(_expiry_not_denied())


async def _expiry_not_denied() -> None:
    harness = _harness(expiry_s=30 * 60)
    async with _client(harness) as client:
        await _startup(harness)
        task = asyncio.create_task(_post_approval(client, harness.agent))
        await _wait_armed(harness, client)
        harness.clock.advance(30 * 60)
        await harness.broker.on_event(
            _tick(t=int(harness.clock.t * 1000), btns=0, armed=True)
        )
        await harness.broker.pump()
        response = await task
        body = response.json()
        assert body["verdict"] == Verdict.EXPIRED
        assert body["decided_by"] == DecidedBy.SYSTEM
        assert body["verdict"] != Verdict.DENIED
        assert not any(
            frame.get("cmd") == "relay" and frame.get("closed") is True
            for frame in _frames(harness.transport)
        )


def test_tick_starvation_resolves_link_lost_not_denied() -> None:
    _run(_tick_starvation_link_lost())


async def _tick_starvation_link_lost() -> None:
    harness = _harness()
    async with _client(harness) as client:
        await _startup(harness)
        task = asyncio.create_task(_post_approval(client, harness.agent))
        await _wait_armed(harness, client)
        harness.clock.advance(3.001)
        await harness.broker.pump()
        response = await task
        body = response.json()
        assert body["verdict"] == Verdict.LINK_LOST
        assert body["decided_by"] == DecidedBy.SYSTEM
        assert body["verdict"] != Verdict.DENIED


def _button_line(which: str, req: str, *, t: int) -> bytes:
    frame = {"ev": "btn", "which": which, "req": req, "t": t}
    return json.dumps(frame, separators=(",", ":")).encode("ascii") + b"\n"


def _flood_body(second: int, n: int) -> dict[str, object]:
    return {
        "actor": f"flood-{second}-{n}",
        "tool_name": f"flood.t{n}",
        "tool_args": {"v": list(range(64))},
        "justification": "flood",
    }


def _arm_written(port: WirePort) -> bool:
    return any(b'"cmd":"arm"' in frame for frame in port.written)


def test_ticks_waiting_behind_a_request_flood_keep_the_armed_request() -> None:
    _run(_flood_behind_waiting_ticks())


async def _flood_behind_waiting_ticks() -> None:
    """F-1: a flood that keeps the drain from reading is not a lost link.

    The drain never runs while the flood does, so every tick the device sends
    stays unread on the port, the way the event loop held them under load.
    Each pump is the host loop's watchdog getting a turn between handlers.
    Afterwards the drain catches up in wire order and the human decides.
    Once spec/03's inbound ceiling is reached the rest of the flood is
    refused with 429 instead of denied by policy; every request is still
    handled on the loop while the ticks wait.
    """
    port = WirePort()
    transport = wired(port)
    harness = _harness(
        transport=transport,
        policies=(_rule(PolicyAction.BLOCK, pattern="flood.*", min_dial=0),),
    )
    async with _client(harness) as client:
        await _startup(harness)
        victim = asyncio.create_task(_post_approval(client, harness.agent))
        await _wait_for(lambda: _arm_written(port))
        victim_id = harness.broker.armed_id
        assert victim_id is not None
        outcomes: list[object] = []
        for second in range(1, 11):
            port.send(tick_line(100 + second * 1000, armed=True))
            responses = await asyncio.gather(
                *(
                    _post_approval(client, harness.agent, _flood_body(second, n))
                    for n in range(8)
                )
            )
            outcomes.extend(
                response.status_code
                if response.status_code == 429
                else (response.json()["verdict"], response.json()["decided_by"])
                for response in responses
            )
            harness.clock.advance(1.0)
            await harness.broker.pump()
        denied = (Verdict.DENIED, DecidedBy.POLICY)
        assert outcomes == [denied] * (INBOUND_CEILING - 1) + [429] * (
            80 - (INBOUND_CEILING - 1)
        )

        assert harness.supervisor.healthy is True
        assert harness.broker.armed_id == victim_id
        assert not victim.done()
        assert AuditEvent.SAFE_STATE not in [event for event, _, _ in harness.audits]

        lines = transport.read_lines()
        for _ in range(10):
            await harness.broker.feed_line(await anext(lines))
        port.send(_button_line("approve", victim_id, t=10_150))
        await harness.broker.feed_line(await anext(lines))
        body = (await victim).json()

    assert body["verdict"] == Verdict.APPROVED
    assert body["decided_by"] == DecidedBy.HUMAN


def test_silence_after_ticks_stop_arriving_still_releases_link_lost() -> None:
    _run(_silence_after_waiting_ticks())


async def _silence_after_waiting_ticks() -> None:
    """Recognising waiting ticks must not hide a device that stopped sending."""
    port = WirePort()
    harness = _harness(transport=wired(port))
    async with _client(harness) as client:
        await _startup(harness)
        victim = asyncio.create_task(_post_approval(client, harness.agent))
        await _wait_for(lambda: _arm_written(port))
        victim_id = harness.broker.armed_id
        for second in range(1, 4):
            port.send(tick_line(100 + second * 1000, armed=True))
            harness.clock.advance(1.0)
            await harness.broker.pump()
        harness.clock.advance(2.999)
        await harness.broker.pump()
        assert harness.supervisor.healthy is True
        assert not victim.done()

        harness.clock.advance(0.002)
        await harness.broker.pump()
        body = (await victim).json()

    assert body["verdict"] == Verdict.LINK_LOST
    assert body["decided_by"] == DecidedBy.SYSTEM
    safe = [
        payload
        for event, _, payload in harness.audits
        if event == AuditEvent.SAFE_STATE
    ]
    assert safe == [{"reason": "tick_starvation", "armed": victim_id}]
    assert harness.order.index(f"audit:{AuditEvent.SAFE_STATE}") < (
        harness.order.index(f"audit:{AuditEvent.RESOLVED}")
    )


def _wire_closes(port: WirePort) -> list[dict[str, object]]:
    frames = [json.loads(frame.decode("ascii")) for frame in port.written]
    return [
        frame
        for frame in frames
        if frame.get("cmd") == "relay" and frame.get("closed") is True
    ]


def _resolved_for(harness: Harness, request_id: str) -> list[object]:
    return [
        payload
        for event, rid, payload in harness.audits
        if event == AuditEvent.RESOLVED and rid == request_id
    ]


def test_a_press_handled_31_s_late_behind_unread_ticks_approves_nothing() -> None:
    _run(_stale_press_behind_unread_ticks())


async def _stale_press_behind_unread_ticks() -> None:
    """R-1: with F-1 closed, a lagging drain no longer ends in link_lost.

    The armed request stays healthy while the press waits 31 s unread, so the
    press itself must be refused as stale when the drain reaches it ahead of
    the ticks that arrived after it. A fresh press still decides.
    """
    port = WirePort()
    transport = wired(port)
    harness = _harness(
        transport=transport,
        policies=(_rule(PolicyAction.ESCALATE, relay_gated=True),),
    )
    async with _client(harness) as client:
        await _startup(harness)
        victim = asyncio.create_task(_post_approval(client, harness.agent))
        await _wait_for(lambda: _arm_written(port))
        victim_id = harness.broker.armed_id
        assert victim_id is not None
        lines = transport.read_lines()
        port.send(tick_line(1_100, armed=True))
        port.send(_button_line("approve", victim_id, t=1_150))
        for second in range(1, 33):
            if second > 1:
                port.send(tick_line(100 + second * 1000, armed=True))
            harness.clock.advance(1.0)
            await harness.broker.pump()
        assert harness.supervisor.healthy is True
        assert harness.broker.armed_id == victim_id

        await harness.broker.feed_line(await anext(lines))
        await harness.broker.feed_line(await anext(lines))
        await asyncio.sleep(0)

        assert not victim.done()
        assert _wire_closes(port) == []
        assert _resolved_for(harness, victim_id) == []
        assert harness.broker.armed_id == victim_id

        for _ in range(31):
            await harness.broker.feed_line(await anext(lines))
        port.send(_button_line("approve", victim_id, t=32_150))
        await harness.broker.feed_line(await anext(lines))
        body = (await victim).json()

    assert body["verdict"] == Verdict.APPROVED
    assert body["decided_by"] == DecidedBy.HUMAN
    assert len(_wire_closes(port)) == 1


def test_a_press_that_waited_out_an_audit_stall_approves_nothing() -> None:
    _run(_press_through_audit_stall())


async def _press_through_audit_stall() -> None:
    """R-1: one audit append held the loop for 34 s while the human pressed.

    The device went on ticking into the port. When the loop resumed, the drain
    reached the press before any watchdog turn could see what came after it.
    A fresh press still decides once the loop has seen the device tick again;
    until then nothing it has seen since the stall can show a press is young.
    """
    port = WirePort()
    transport = wired(port)
    during_stall: list[Callable[[], None]] = []

    def hold_the_loop(event: str) -> None:
        if event == AuditEvent.REQUEST_CREATED and during_stall:
            during_stall.pop()()

    harness = _harness(
        transport=transport,
        policies=(
            _rule(PolicyAction.BLOCK, pattern="flood.*", min_dial=0),
            _rule(PolicyAction.ESCALATE, relay_gated=True),
        ),
        on_audit_hook=hold_the_loop,
    )
    async with _client(harness) as client:
        await _startup(harness)
        victim = asyncio.create_task(_post_approval(client, harness.agent))
        await _wait_for(lambda: _arm_written(port))
        victim_id = harness.broker.armed_id
        assert victim_id is not None
        lines = transport.read_lines()
        for second in range(1, 3):
            port.send(tick_line(100 + second * 1000, armed=True))
            harness.clock.advance(1.0)
            await harness.broker.pump()
            await harness.broker.feed_line(await anext(lines))

        def device_while_the_loop_is_held() -> None:
            port.send(_button_line("approve", victim_id, t=2_150))
            for second in range(3, 37):
                harness.clock.advance(1.0)
                port.send(tick_line(100 + second * 1000, armed=True))

        during_stall.append(device_while_the_loop_is_held)
        flood = await _post_approval(client, harness.agent, _flood_body(1, 0))
        assert flood.json()["verdict"] == Verdict.DENIED

        await harness.broker.feed_line(await anext(lines))
        await asyncio.sleep(0)

        assert not victim.done()
        assert _wire_closes(port) == []
        assert _resolved_for(harness, victim_id) == []

        for _ in range(34):
            await harness.broker.feed_line(await anext(lines))
        await harness.broker.pump()
        assert harness.supervisor.healthy is True
        harness.clock.advance(1.0)
        port.send(tick_line(37_100, armed=True))
        await harness.broker.pump()
        await harness.broker.feed_line(await anext(lines))
        port.send(_button_line("approve", victim_id, t=37_150))
        await harness.broker.feed_line(await anext(lines))
        body = (await victim).json()

    assert body["verdict"] == Verdict.APPROVED
    assert body["decided_by"] == DecidedBy.HUMAN
    assert len(_wire_closes(port)) == 1


_BOOT_LINE = b'{"ev":"boot","fw":"1.0.0","t":12}\n'


async def _armed_on_the_wire(
    harness: Harness, port: WirePort, client: AsyncClient
) -> tuple[asyncio.Task[Any], str]:
    await _startup(harness)
    victim = asyncio.create_task(_post_approval(client, harness.agent))
    await _wait_for(lambda: _arm_written(port))
    victim_id = harness.broker.armed_id
    assert victim_id is not None
    return victim, victim_id


async def _press_through_a_62_s_stall(
    harness: Harness, port: WirePort, victim_id: str, lines: AsyncIterator[bytes]
) -> int:
    """Five ticks the host loop handles, then a stall from 31 s before a press.

    The device goes on ticking into the port until the press. Returns the
    press's device time; the stall's last 31 s are the caller's to script.
    """
    device_t = 100
    for _ in range(5):
        device_t += 1000
        port.send(tick_line(device_t, armed=True))
        harness.clock.advance(1.0)
        await harness.broker.pump()
        await harness.broker.feed_line(await anext(lines))
    for _ in range(31):
        device_t += 1000
        harness.clock.advance(1.0)
        port.send(tick_line(device_t, armed=True))
    port.send(_button_line("approve", victim_id, t=device_t + 50))
    return device_t + 50


@pytest.mark.parametrize("relay_gated", [True, False])
def test_a_stale_press_whose_later_ticks_are_from_a_restart_never_approves(
    relay_gated: bool,
) -> None:
    _run(_stale_press_then_restart(relay_gated))


async def _stale_press_then_restart(relay_gated: bool) -> None:
    """The device restarted 1 s after the press, inside a 62 s loop stall.

    The drain reaches the press before the boot line, so device_reset cannot
    answer it first. The press must be refused on its own; the boot line
    then denies the request.
    """
    port = WirePort()
    transport = wired(port)
    harness = _harness(
        transport=transport,
        policies=(_rule(PolicyAction.ESCALATE, relay_gated=relay_gated),),
    )
    async with _client(harness) as client:
        victim, victim_id = await _armed_on_the_wire(harness, port, client)
        lines = transport.read_lines()
        press_t = await _press_through_a_62_s_stall(harness, port, victim_id, lines)
        harness.clock.advance(1.0)
        port.send(tick_line(press_t + 950, armed=True))
        port.send(_BOOT_LINE)
        for second in range(1, 31):
            harness.clock.advance(1.0)
            port.send(tick_line(12 + second * 1000))

        for _ in range(32):
            await harness.broker.feed_line(await anext(lines))
        await asyncio.sleep(0)

        assert not victim.done()
        assert _wire_closes(port) == []
        assert _resolved_for(harness, victim_id) == []

        for _ in range(2):
            await harness.broker.feed_line(await anext(lines))
        body = (await victim).json()

    assert body["verdict"] == Verdict.DENIED
    assert body["decided_by"] == DecidedBy.SYSTEM
    assert body["reason"] == "device_reset"
    assert _wire_closes(port) == []


@pytest.mark.parametrize("relay_gated", [True, False])
def test_a_stale_press_from_a_device_silent_after_it_releases_link_lost(
    relay_gated: bool,
) -> None:
    _run(_stale_press_then_silence(relay_gated))


async def _stale_press_then_silence(relay_gated: bool) -> None:
    """The device stopped ticking at the press, inside a 62 s loop stall.

    No tick behind the press can date it, and the newest tick before it was
    first seen when the loop resumed. The press is refused, and the silence
    still ends in link_lost.
    """
    port = WirePort()
    transport = wired(port)
    harness = _harness(
        transport=transport,
        policies=(_rule(PolicyAction.ESCALATE, relay_gated=relay_gated),),
    )
    async with _client(harness) as client:
        victim, victim_id = await _armed_on_the_wire(harness, port, client)
        lines = transport.read_lines()
        await _press_through_a_62_s_stall(harness, port, victim_id, lines)
        harness.clock.advance(31.0)

        for _ in range(32):
            await harness.broker.feed_line(await anext(lines))
        await asyncio.sleep(0)

        assert not victim.done()
        assert _wire_closes(port) == []
        assert _resolved_for(harness, victim_id) == []

        harness.clock.advance(3.001)
        await harness.broker.pump()
        body = (await victim).json()

    assert body["verdict"] == Verdict.LINK_LOST
    assert body["decided_by"] == DecidedBy.SYSTEM
    assert _wire_closes(port) == []


@pytest.mark.parametrize("since_press_s", [40, 65, 70])
def test_a_press_behind_a_lagging_drain_never_approves_once_sightings_are_evicted(
    since_press_s: int,
) -> None:
    _run(_lagging_drain_then_restart(since_press_s))


async def _lagging_drain_then_restart(since_press_s: int) -> None:
    """The watchdog ran every second while the drain stayed behind the press.

    The device restarted 2 s after the press and ticked on its new clock
    until the press's own boot was gone from the kept sightings. The press
    is refused when the drain reaches it, and the boot line then denies.
    """
    port = WirePort()
    transport = wired(port)
    harness = _harness(
        transport=transport,
        policies=(_rule(PolicyAction.ESCALATE, relay_gated=True),),
    )
    async with _client(harness) as client:
        victim, victim_id = await _armed_on_the_wire(harness, port, client)
        lines = transport.read_lines()
        device_t = 1_000_100
        for second in range(4):
            if second == 2:
                port.send(_button_line("approve", victim_id, t=device_t + 50))
            device_t += 1000
            port.send(tick_line(device_t, armed=True))
            harness.clock.advance(1.0)
            await harness.broker.pump()
        port.send(_BOOT_LINE)
        for second in range(1, since_press_s - 1):
            port.send(tick_line(12 + second * 1000))
            harness.clock.advance(1.0)
            await harness.broker.pump()
        assert harness.supervisor.healthy is True
        assert not victim.done()

        for _ in range(3):
            await harness.broker.feed_line(await anext(lines))
        await asyncio.sleep(0)

        assert not victim.done()
        assert _wire_closes(port) == []
        assert _resolved_for(harness, victim_id) == []

        for _ in range(3):
            await harness.broker.feed_line(await anext(lines))
        body = (await victim).json()

    assert body["verdict"] == Verdict.DENIED
    assert body["decided_by"] == DecidedBy.SYSTEM
    assert body["reason"] == "device_reset"
    assert _wire_closes(port) == []


def test_startup_marks_pending_link_lost() -> None:
    _run(_startup_recovery())


def test_host_loop_lifespan_runs_startup_without_manual_call() -> None:
    _run(_host_loop_lifespan_startup())


async def _host_loop_lifespan_startup() -> None:
    store = RequestStore()
    seeded = StoredRequest(
        id="abcd1234",
        actor="claude-code/session-4f2a",
        tool_name="db.drop_table",
        tool_args={"table": "users_backup"},
        justification="left over",
        risk_class="high",
        relay_gated=False,
        dwell_s=60,
        created_at=0.0,
    )
    store.put(seeded)
    harness = _harness(store=store, host_loop=True)
    assert harness.app.state.host_loop is True
    async with harness.app.router.lifespan_context(harness.app):
        row = store.get("abcd1234")
        assert row is not None
        assert row.verdict == Verdict.LINK_LOST
        assert row.decided_by == DecidedBy.SYSTEM


async def _startup_recovery() -> None:
    store = RequestStore()
    seeded = StoredRequest(
        id="abcd1234",
        actor="claude-code/session-4f2a",
        tool_name="db.drop_table",
        tool_args={"table": "users_backup"},
        justification="left over",
        risk_class="high",
        relay_gated=False,
        dwell_s=60,
        created_at=0.0,
    )
    store.put(seeded)
    harness = _harness(store=store)
    async with _client(harness) as client:
        await _startup(harness)
        row = store.get("abcd1234")
        assert row is not None
        assert row.verdict == Verdict.LINK_LOST
        assert row.decided_by == DecidedBy.SYSTEM
        health = await client.get("/health")
        assert health.status_code == 200
        assert health.json()["pending"] == 0


def test_rate_limit_rejects_seventh_and_does_not_grow_queue() -> None:
    _run(_rate_limit())


async def _rate_limit() -> None:
    harness = _harness()
    async with _client(harness) as client:
        await _startup(harness)
        tasks = [
            asyncio.create_task(
                harness.broker.request_approval(ApprovalIn.model_validate(AGENT_BODY))
            )
            for _ in range(6)
        ]
        await _wait_for(lambda: harness.store.pending_count() == 6)
        seventh = await _post_approval(client, harness.agent)
        assert seventh.status_code == 429
        assert harness.store.pending_count() == 6
        payload = harness.broker.pending_payload()
        depth = (1 if payload["armed"] else 0) + len(payload["queue"])
        assert depth == 6
        armed_id = str(payload["armed"]["request_id"])
        await _human_deny(harness, armed_id)
        await tasks[0]
        for task in tasks[1:]:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass


def test_auto_approve_sends_no_led_flag_tone_relay_or_arm() -> None:
    _run(_auto_approve_silent())


async def _auto_approve_silent() -> None:
    harness = _harness(
        action="auto_approve",
        risk_class="low",
        policies=(_rule(PolicyAction.AUTO_APPROVE),),
    )
    async with _client(harness) as client:
        await _startup(harness)
        before = len(harness.transport.writes)
        response = await _post_approval(client, harness.agent)
        assert response.status_code == 200
        body = response.json()
        assert body["verdict"] == Verdict.APPROVED
        assert body["decided_by"] == DecidedBy.WARDEN_AUTO
        cmds = _cmds(_frames(harness.transport)[before:])
        assert "led" not in cmds
        assert "flag" not in cmds
        assert "tone" not in cmds
        assert "arm" not in cmds
        assert "relay" not in cmds
        assert "lcd" in cmds


AUTO_BODY: dict[str, object] = {
    **AGENT_BODY,
    "tool_name": "file.read",
    "tool_args": {"path": "README.md"},
    "justification": "SAFE: list tables",
}


def _mixed_harness() -> Harness:
    """db.drop_* reaches a human with the high-risk display; file.read auto-approves."""
    return _harness(
        action="auto_approve",
        risk_class="high",
        policies=(
            _rule(PolicyAction.ESCALATE, pattern="db.drop_*", min_dial=0),
            _rule(PolicyAction.AUTO_APPROVE, pattern="file.read"),
        ),
    )


def _last_lcd(harness: Harness) -> dict[str, object]:
    return _lcd_frames(harness, 0)[-1]


def _assert_armed_display(harness: Harness, armed: Mapping[str, object]) -> None:
    last = _last_lcd(harness)
    assert (last["l1"], last["l2"]) == (armed["short_code"], "SEE READER")


async def _auto_approve(harness: Harness, client: AsyncClient) -> None:
    response = await _post_approval(client, harness.agent, AUTO_BODY)
    body = response.json()
    assert (body["verdict"], body["decided_by"]) == (
        Verdict.APPROVED,
        DecidedBy.WARDEN_AUTO,
    )


def test_auto_approve_never_repaints_the_lcd_of_an_armed_request() -> None:
    _run(_auto_approve_over_armed())


async def _auto_approve_over_armed() -> None:
    """I-9: the flag is up for one request, so the LCD may not name another."""
    harness = _mixed_harness()
    async with _client(harness) as client:
        await _startup(harness)
        task = asyncio.create_task(_post_approval(client, harness.agent))
        armed = await _wait_armed(harness, client)
        _assert_armed_display(harness, armed)
        before = len(harness.transport.writes)

        await _auto_approve(harness, client)

        assert _lcd_frames(harness, before) == []
        _assert_armed_display(harness, armed)
        assert harness.broker.armed_id == armed["request_id"]
        await _human_deny(harness, str(armed["request_id"]))
        await task


def test_auto_approve_never_repaints_the_lcd_while_a_request_is_queued() -> None:
    _run(_auto_approve_over_queued())


async def _auto_approve_over_queued() -> None:
    """In the dead time nothing is armed, but the next arm is already waiting."""
    harness = _mixed_harness()
    async with _client(harness) as client:
        await _startup(harness)
        first_task = asyncio.create_task(_post_approval(client, harness.agent))
        first = await _wait_armed(harness, client)
        second_body = {**AGENT_BODY, "tool_name": "db.drop_users"}
        second_task = asyncio.create_task(
            _post_approval(client, harness.agent, second_body)
        )
        await _wait_for(lambda: harness.store.pending_count() == 2)
        await _human_deny(harness, str(first["request_id"]))
        await first_task
        assert harness.broker.armed_id is None
        before = len(harness.transport.writes)

        await _auto_approve(harness, client)

        assert _lcd_frames(harness, before) == []
        await _release_buttons(harness)
        second = await _wait_armed(harness, client)
        assert second["tool_name"] == "db.drop_users"
        _assert_armed_display(harness, second)
        await _human_deny(harness, str(second["request_id"]))
        await second_task


def test_auto_approve_lcd_writes_cannot_crowd_out_the_next_arm_display() -> None:
    _run(_auto_approve_crowding())


async def _auto_approve_crowding() -> None:
    """Rule 3 drops a third LCD within a second, and the arm's LCD came third.

    Two auto-approvals just before an escalation left the device showing the
    second auto-approved tool name with the flag up for a different request.
    """
    harness = _mixed_harness()
    async with _client(harness) as client:
        await _startup(harness)
        before = len(harness.transport.writes)
        await _auto_approve(harness, client)
        await _auto_approve(harness, client)
        assert [frame["l1"] for frame in _lcd_frames(harness, before)] == [
            "file.read",
            "file.read",
        ]

        task = asyncio.create_task(_post_approval(client, harness.agent))
        await _wait_for(lambda: harness.store.pending_count() == 1)
        await harness.broker.pump()
        assert harness.broker.armed_id is None
        assert "arm" not in _cmds(_frames(harness.transport)[before:])

        harness.clock.advance(1.0)
        await harness.broker.on_event(_tick(t=1_200, btns=0))
        await harness.broker.pump()
        armed = await _wait_armed(harness, client)
        _assert_armed_display(harness, armed)
        await _human_deny(harness, str(armed["request_id"]))
        await task


class _HoldingTransport(AutoAckTransport):
    """Pauses the matching command's ack until `release` is set."""

    def __init__(self, hold_cmd: str, *, active: bool = True) -> None:
        super().__init__()
        self._hold_cmd = hold_cmd
        self.active = active
        self.entered = asyncio.Event()
        self.release = asyncio.Event()

    async def write(self, frame: bytes) -> Ack:
        payload = json.loads(frame.decode("ascii"))
        if (
            self.active
            and payload.get("cmd") == self._hold_cmd
            and not self.release.is_set()
        ):
            self.entered.set()
            await self.release.wait()
        return await super().write(frame)


def test_auto_approve_lcd_in_flight_still_holds_arming_for_one_window() -> None:
    _run(_auto_approve_lcd_in_flight_holds_arming())


async def _auto_approve_lcd_in_flight_holds_arming() -> None:
    transport = _HoldingTransport("lcd")
    harness = _harness(
        action="auto_approve",
        risk_class="high",
        policies=(
            _rule(PolicyAction.ESCALATE, pattern="db.drop_*", min_dial=0),
            _rule(PolicyAction.AUTO_APPROVE, pattern="file.read"),
        ),
        transport=transport,
    )
    async with _client(harness) as client:
        await _startup(harness)
        auto_task = asyncio.create_task(
            _post_approval(client, harness.agent, AUTO_BODY)
        )
        await transport.entered.wait()

        esc_task = asyncio.create_task(_post_approval(client, harness.agent))
        await _wait_for(lambda: harness.store.pending_count() == 1)
        await harness.broker.pump()
        assert harness.broker.armed_id is None
        assert "arm" not in _cmds(_frames(harness.transport))

        transport.release.set()
        auto_response = await asyncio.wait_for(auto_task, timeout=5)
        assert (
            auto_response.json()["verdict"],
            auto_response.json()["decided_by"],
        ) == (Verdict.APPROVED, DecidedBy.WARDEN_AUTO)

        await harness.broker.pump()
        assert harness.broker.armed_id is None
        assert "arm" not in _cmds(_frames(harness.transport))

        harness.clock.advance(LCD_WINDOW_S)
        await harness.broker.on_event(_tick(t=1_200, btns=0))
        await harness.broker.pump()
        armed = await _wait_armed(harness, client)
        _assert_armed_display(harness, armed)
        await _human_deny(harness, str(armed["request_id"]))
        await esc_task


def test_auto_approve_lcd_ack_timeout_does_not_fail_approved_request_or_link() -> None:
    _run(_auto_approve_lcd_ack_timeout())


async def _auto_approve_lcd_ack_timeout() -> None:
    harness = _harness(
        action="auto_approve",
        risk_class="low",
        policies=(_rule(PolicyAction.AUTO_APPROVE, pattern="file.read"),),
        transport=AckFailTransport("lcd"),
    )
    async with _client(harness) as client:
        await _startup(harness)
        response = await _post_approval(client, harness.agent, AUTO_BODY)
    assert response.status_code == 200
    body = response.json()
    assert (body["verdict"], body["decided_by"]) == (
        Verdict.APPROVED,
        DecidedBy.WARDEN_AUTO,
    )
    assert harness.supervisor.healthy is True
    assert _safe_state_payloads(harness) == []


async def _saturate_global_rate(harness: Harness, *, first_id: int) -> None:
    """Spend Rule 3's 10/s global budget so the next display frame queues."""
    harness.clock.advance(1.0)
    await harness.broker.on_event(_tick(t=int(harness.clock.t * 1000) + 100))
    for offset in range(10):
        await harness.supervisor.send(PingCommand(id=first_id + offset))


def test_auto_approve_lcd_over_the_global_rate_is_skipped_not_written_later() -> None:
    _run(_auto_approve_lcd_over_global_rate())


async def _auto_approve_lcd_over_global_rate() -> None:
    """I-9: Rule 3 writes a queued frame on a later send or tick, after an arm.

    The hold can only time from the send, so an auto-approve LCD that was
    queued instead of written could land once a request was armed. It must
    never be written at all.
    """
    harness = _mixed_harness()
    async with _client(harness) as client:
        await _startup(harness)
        await _saturate_global_rate(harness, first_id=1001)
        before = len(harness.transport.writes)

        await _auto_approve(harness, client)

        harness.clock.advance(1.0)
        await harness.broker.on_event(_tick(t=3_100))
        await harness.broker.pump()
        assert _lcd_frames(harness, before) == []


def test_auto_approve_lcds_drained_late_cannot_crowd_out_the_arm_display() -> None:
    _run(_auto_approve_lcds_drained_late())


async def _auto_approve_lcds_drained_late() -> None:
    """Two queued LCDs written by a tick just before the arm spent Rule 3's 2/s.

    The hold had run from their sends, a second before, so the arm's own LCD
    came third within a second and was dropped, and the device showed an
    auto-approved tool name under the flag raised for another request.
    """
    harness = _mixed_harness()
    async with _client(harness) as client:
        await _startup(harness)
        await _saturate_global_rate(harness, first_id=1001)
        harness.clock.advance(0.1)
        await _auto_approve(harness, client)
        await _auto_approve(harness, client)

        harness.clock.advance(0.9)
        await harness.broker.on_event(_tick(t=2_100))
        harness.clock.advance(0.2)
        task = asyncio.create_task(_post_approval(client, harness.agent))
        await _wait_for(lambda: harness.store.pending_count() == 1)
        await harness.broker.pump()

        harness.clock.advance(LCD_WINDOW_S)
        await harness.broker.on_event(_tick(t=3_300))
        await harness.broker.pump()
        armed = await _wait_armed(harness, client)
        _assert_armed_display(harness, armed)
        await _human_deny(harness, str(armed["request_id"]))
        await task


def test_auto_approve_lcd_cannot_land_after_an_arm_made_during_its_send() -> None:
    _run(_auto_approve_lcd_send_outlives_hold())


async def _auto_approve_lcd_send_outlives_hold() -> None:
    """A send first writes what Rule 3 queued, and each of those awaits an ack.

    The auto-approve LCD waited behind them past its one-second hold, a
    request armed meanwhile, and then the LCD was written over its display.
    """
    transport = _HoldingTransport("ping", active=False)
    harness = _harness(
        action="auto_approve",
        risk_class="high",
        policies=(
            _rule(PolicyAction.ESCALATE, pattern="db.drop_*", min_dial=0),
            _rule(PolicyAction.AUTO_APPROVE, pattern="file.read"),
        ),
        transport=transport,
    )
    async with _client(harness) as client:
        await _startup(harness)
        await _saturate_global_rate(harness, first_id=1001)
        await harness.supervisor.send(PingCommand(id=1011))
        harness.clock.advance(1.0)
        transport.active = True
        auto_task = asyncio.create_task(
            _post_approval(client, harness.agent, AUTO_BODY)
        )
        await _wait_for(lambda: transport.entered.is_set() or auto_task.done())

        harness.clock.advance(LCD_WINDOW_S + 0.1)
        esc_task = asyncio.create_task(_post_approval(client, harness.agent))
        await _wait_for(lambda: harness.broker.armed_id is not None)
        transport.release.set()
        auto_body = (await asyncio.wait_for(auto_task, timeout=5)).json()
        assert (auto_body["verdict"], auto_body["decided_by"]) == (
            Verdict.APPROVED,
            DecidedBy.WARDEN_AUTO,
        )
        armed = await _wait_armed(harness, client)
        _assert_armed_display(harness, armed)
        await _human_deny(harness, str(armed["request_id"]))
        await esc_task


def test_policy_block_denies_without_arming() -> None:
    _run(_policy_block())


async def _policy_block() -> None:
    harness = _harness(
        action="escalate",
        policies=(_rule(PolicyAction.BLOCK),),
    )
    async with _client(harness) as client:
        await _startup(harness)
        before = len(harness.transport.writes)
        response = await _post_approval(client, harness.agent)
        assert response.status_code == 200
        body = response.json()
        assert body["verdict"] == Verdict.DENIED
        assert body["decided_by"] == DecidedBy.POLICY
        cmds = _cmds(_frames(harness.transport)[before:])
        assert "arm" not in cmds


def test_relay_gated_approve_releases_the_caller_before_the_close_frame() -> None:
    _run(_release_before_close())


async def _release_before_close() -> None:
    """E-1: Rule 4a, Rule 4b and DESIGN 7.1b order the cycle resolve, release, close.

    Before spec/02 v1.2, Rule 4b's table listed the close first. The code
    follows 4a, so the audit row and the caller's release both precede the
    one gated frame.
    """
    harness = _harness(policies=(_rule(PolicyAction.ESCALATE, relay_gated=True),))
    seen_at_close: list[tuple[str | None, bool]] = []
    holder: list[str] = []
    inner = harness.transport.write

    async def probe(frame: bytes) -> Any:
        payload = json.loads(frame.decode("ascii"))
        if payload.get("cmd") == "relay" and payload.get("closed") is True:
            row = harness.store.get(holder[0])
            assert row is not None
            seen_at_close.append((row.verdict, row.event.is_set()))
            harness.order.append("close")
        return await inner(frame)

    harness.transport.write = probe  # type: ignore[method-assign]
    async with _client(harness) as client:
        await _startup(harness)
        task = asyncio.create_task(_post_approval(client, harness.agent))
        armed = await _wait_armed(harness, client)
        holder.append(str(armed["request_id"]))
        await _human_approve(harness, holder[0])
        body = (await asyncio.wait_for(task, timeout=5)).json()

    assert (body["verdict"], body["decided_by"]) == (Verdict.APPROVED, DecidedBy.HUMAN)
    assert seen_at_close == [(Verdict.APPROVED, True)]
    resolved_at = harness.order.index(f"audit:{AuditEvent.RESOLVED}")
    close_at = harness.order.index("close")
    assert (
        resolved_at < close_at < harness.order.index(f"audit:{AuditEvent.RELAY_CLOSED}")
    )


def test_deny_button_unblocks_denied_human_without_relay_close() -> None:
    _run(_deny_button())


async def _deny_button() -> None:
    harness = _harness()
    async with _client(harness) as client:
        await _startup(harness)
        task = asyncio.create_task(_post_approval(client, harness.agent))
        armed = await _wait_armed(harness, client)
        await _human_deny(harness, str(armed["request_id"]))
        response = await task
        body = response.json()
        assert body["verdict"] == Verdict.DENIED
        assert body["decided_by"] == DecidedBy.HUMAN
        assert not any(
            frame.get("cmd") == "relay" and frame.get("closed") is True
            for frame in _frames(harness.transport)
        )
        button_at = next(
            i
            for i, (event, _, payload) in enumerate(harness.audits)
            if event == AuditEvent.BUTTON and payload == {"which": "deny"}
        )
        resolved_at = next(
            i
            for i, (event, _, payload) in enumerate(harness.audits)
            if event == AuditEvent.RESOLVED
            and isinstance(payload, dict)
            and payload.get("verdict") == Verdict.DENIED
            and payload.get("decided_by") == DecidedBy.HUMAN
        )
        assert button_at < resolved_at


def test_bind_host_is_loopback_only() -> None:
    assert BIND_HOST == "127.0.0.1"


def test_ui_put_policies_without_csrf_fails() -> None:
    _run(_csrf_required())


async def _csrf_required() -> None:
    harness = _harness()
    async with _client(harness) as client:
        await _startup(harness)
        denied = await client.put(
            "/policies/db.drop_table",
            json={"action": "block", "min_dial": 10, "relay_gated": False},
            headers=_auth(harness.ui, Origin=UI_ORIGIN),
        )
        assert denied.status_code == 403
        allowed = await client.put(
            "/policies/db.drop_table",
            json={
                "action": "block",
                "min_dial": 10,
                "relay_gated": False,
                "dwell_s": 60,
            },
            headers=_auth(
                harness.ui,
                Origin=UI_ORIGIN,
                **{"X-CSRF-Token": harness.csrf_secret},
            ),
        )
        assert allowed.status_code == 200
        rows = allowed.json()["policies"]
        saved = next(row for row in rows if row["tool_pattern"] == "db.drop_table")
        assert saved["updated_by"] == "ui"
        assert saved["action"] == "block"


def test_ui_put_policies_persists_updated_by_on_get() -> None:
    _run(_updated_by_roundtrip())


async def _updated_by_roundtrip() -> None:
    harness = _harness()
    async with _client(harness) as client:
        await _startup(harness)
        put = await client.put(
            "/policies/db.drop_*",
            json={
                "action": "escalate",
                "min_dial": 4,
                "relay_gated": False,
                "dwell_s": 30,
            },
            headers=_auth(
                harness.ui,
                Origin=UI_ORIGIN,
                **{"X-CSRF-Token": harness.csrf_secret},
            ),
        )
        assert put.status_code == 200
        listed = await client.get("/policies", headers=_auth(harness.ui))
        assert listed.status_code == 200
        saved = next(
            row
            for row in listed.json()["policies"]
            if row["tool_pattern"] == "db.drop_*"
        )
        assert saved["updated_by"] == "ui"
        assert saved["min_dial"] == 4
        assert saved["dwell_s"] == 30


async def _put_policy(
    client: AsyncClient,
    harness: Harness,
    pattern: str,
    body: Mapping[str, object],
) -> Any:
    return await client.put(
        f"/policies/{pattern}",
        json=dict(body),
        headers=_auth(
            harness.ui,
            Origin=UI_ORIGIN,
            **{"X-CSRF-Token": harness.csrf_secret},
        ),
    )


@pytest.mark.parametrize(
    "fields",
    [
        {"min_dial": 32_768},
        {"min_dial": -32_769},
        {"dwell_s": 32_768},
        {"dwell_s": -32_769},
    ],
)
def test_put_policies_refuses_values_a_smallint_column_cannot_hold(
    fields: dict[str, int],
) -> None:
    _run(_put_refuses_out_of_smallint(fields))


async def _put_refuses_out_of_smallint(fields: dict[str, int]) -> None:
    """spec/05 stores `min_dial` and `dwell_s` as smallint.

    Accepted, an out-of-range edit sat in the live table, and a NEVER pressed
    on that row carried it into the write-through, which Postgres refused:
    after a restart the tool was back on its old auto_approve row.
    """
    harness = _harness(
        policies=(_rule(PolicyAction.AUTO_APPROVE, pattern="db.drop_table"),)
    )
    before = harness.broker.policies_payload()
    async with _client(harness) as client:
        await _startup(harness)
        response = await _put_policy(
            client,
            harness,
            "db.drop_table",
            {"action": "auto_approve", "min_dial": 10, "relay_gated": False, **fields},
        )
    assert response.status_code == 422
    assert harness.broker.policies_payload() == before
    assert harness.supervisor.healthy is True


def test_put_policies_accepts_the_smallint_bounds() -> None:
    _run(_put_accepts_smallint_bounds())


async def _put_accepts_smallint_bounds() -> None:
    harness = _harness()
    async with _client(harness) as client:
        await _startup(harness)
        for low, high in ((-32_768, 32_767), (32_767, -32_768)):
            response = await _put_policy(
                client,
                harness,
                "db.drop_table",
                {
                    "action": "escalate",
                    "min_dial": low,
                    "relay_gated": True,
                    "dwell_s": high,
                },
            )
            assert response.status_code == 200
            saved = response.json()["policies"][0]
            assert (saved["min_dial"], saved["dwell_s"]) == (low, high)


def test_boot_mid_request_is_denied_device_reset() -> None:
    _run(_boot_device_reset())


async def _boot_device_reset() -> None:
    harness = _harness()
    async with _client(harness) as client:
        await _startup(harness)
        task = asyncio.create_task(_post_approval(client, harness.agent))
        armed = await _wait_armed(harness, client)
        request_id = str(armed["request_id"])
        await harness.broker.on_event(BootEvent(fw="1.0.0", t=999))
        await harness.broker.pump()
        response = await task
        body = response.json()
        assert body["verdict"] == Verdict.DENIED
        assert body["reason"] == "device_reset"
        assert body["decided_by"] == DecidedBy.SYSTEM
        pending = await client.get("/pending", headers=_auth(harness.ui_ro))
        armed_after = pending.json()["armed"]
        if armed_after is not None:
            assert armed_after["request_id"] != request_id


def test_missing_or_unknown_token_is_401() -> None:
    _run(_auth_401())


async def _auth_401() -> None:
    harness = _harness()
    async with _client(harness) as client:
        await _startup(harness)
        missing = await client.post("/request_approval", json=AGENT_BODY)
        assert missing.status_code == 401
        unknown = await client.post(
            "/request_approval",
            json=AGENT_BODY,
            headers=_auth("nope"),
        )
        assert unknown.status_code == 401
        health = await client.get("/health")
        assert health.status_code == 200
        assert health.json()["ok"] is True
        assert health.json()["link"] in {"up", "down"}


def _safe_state_payloads(harness: Harness) -> list[object]:
    return [
        payload
        for event, _, payload in harness.audits
        if event == AuditEvent.SAFE_STATE
    ]


def _lcd_frames(harness: Harness, since: int) -> list[dict[str, object]]:
    return [
        frame
        for frame in _frames(harness.transport)[since:]
        if frame.get("cmd") == "lcd"
    ]


class LinkTransport(AutoAckTransport):
    """A wire drain that blocks until told to fail or to end (EOF)."""

    def __init__(self) -> None:
        super().__init__()
        self.error: BaseException | None = None
        self.ended: asyncio.Event | None = None

    def end(self, error: BaseException | None = None) -> None:
        self.error = error
        assert self.ended is not None
        self.ended.set()

    async def read_lines(self) -> AsyncIterator[bytes]:
        self.ended = asyncio.Event()
        await self.ended.wait()
        if self.error is not None:
            raise self.error
        return
        yield b""


class AckFailTransport(AutoAckTransport):
    """Times out one non-relay command, as a garbled ack line would."""

    def __init__(self, fail_cmd: str) -> None:
        super().__init__()
        self.fail_cmd = fail_cmd

    async def write(self, frame: bytes) -> Ack:
        payload = json.loads(frame.decode("ascii"))
        if payload.get("cmd") == self.fail_cmd:
            self.writes.append(frame)
            raise AckTimeout(f"command {payload['id']} was not acknowledged")
        return await super().write(frame)


def _safe_actuators_after(harness: Harness, since: int) -> bool:
    frames = _frames(harness.transport)[since:]
    return (
        any(f.get("cmd") == "relay" and f.get("closed") is False for f in frames)
        and any(f.get("cmd") == "led" and f.get("state") == "red" for f in frames)
        and any(f.get("cmd") == "flag" and f.get("up") is True for f in frames)
    )


def test_host_loop_serial_error_enters_safe_state_and_releases_link_lost() -> None:
    _run(_host_loop_link_failure(OSError("serial port vanished")))


def test_host_loop_serial_eof_enters_safe_state_and_releases_link_lost() -> None:
    _run(_host_loop_link_failure(None))


async def _host_loop_link_failure(error: BaseException | None) -> None:
    transport = LinkTransport()
    harness = _harness(transport=transport, host_loop=True)
    async with harness.app.router.lifespan_context(harness.app):
        task = asyncio.create_task(
            harness.broker.request_approval(ApprovalIn.model_validate(AGENT_BODY))
        )
        await _wait_for(lambda: harness.broker.armed_id is not None)
        await _wait_for(lambda: transport.ended is not None)
        before = len(transport.writes)
        transport.end(error)
        await _wait_for(task.done)
        out = task.result()
        assert out.verdict == Verdict.LINK_LOST
        assert out.decided_by == DecidedBy.SYSTEM
        assert harness.supervisor.healthy is False
        assert _safe_state_payloads(harness)
        assert _safe_actuators_after(harness, before)


def test_ack_timeout_while_arming_releases_link_lost_instead_of_raising() -> None:
    _run(_ack_timeout_while_arming())


async def _ack_timeout_while_arming() -> None:
    harness = _harness(transport=AckFailTransport("lcd"))
    await _startup(harness)
    out = await harness.broker.request_approval(ApprovalIn.model_validate(AGENT_BODY))
    assert out.verdict == Verdict.LINK_LOST
    assert out.decided_by == DecidedBy.SYSTEM
    assert harness.supervisor.healthy is False
    assert _safe_state_payloads(harness)


def test_unhandled_request_handler_exception_enters_safe_state() -> None:
    _run(_unhandled_handler_exception())


async def _unhandled_handler_exception() -> None:
    failing = {"request_created": False}

    def hook(name: str) -> None:
        if failing["request_created"] and name == AuditEvent.REQUEST_CREATED:
            raise RuntimeError("audit store unavailable")

    harness = _harness(on_audit_hook=hook)
    async with _client(harness) as client:
        await _startup(harness)
        first = asyncio.create_task(_post_approval(client, harness.agent))
        await _wait_armed(harness, client)
        failing["request_created"] = True
        try:
            await _post_approval(client, harness.agent)
        except RuntimeError:
            pass
        await _wait_for(first.done)
        body = first.result().json()
        assert body["verdict"] == Verdict.LINK_LOST
        assert body["decided_by"] == DecidedBy.SYSTEM
        assert harness.supervisor.healthy is False


class ThreadProbeClient:
    """Records the triage thread and can hold triage open on a threading.Event."""

    def __init__(self, message: StubMessage, release: threading.Event | None) -> None:
        self.messages = self
        self._message = message
        self.release = release
        self.entered = threading.Event()
        self.threads: list[int] = []
        self.released_in_time: list[bool] = []

    def create(self, **kwargs: Any) -> StubMessage:
        del kwargs
        self.threads.append(threading.get_ident())
        self.entered.set()
        if self.release is not None:
            self.released_in_time.append(self.release.wait(timeout=5))
        return self._message


def test_triage_runs_off_the_event_loop_thread() -> None:
    _run(_triage_off_loop_thread())


async def _triage_off_loop_thread() -> None:
    client = ThreadProbeClient(_text_message(_proposal_json("escalate")), None)
    harness = _harness(
        warden=Warden(client, RecordingSession()),
        inline_triage=False,
        policies=(_rule(PolicyAction.BLOCK),),
    )
    await _startup(harness)
    out = await asyncio.wait_for(
        harness.broker.request_approval(ApprovalIn.model_validate(AGENT_BODY)),
        timeout=5,
    )
    assert out.verdict == Verdict.DENIED
    assert out.decided_by == DecidedBy.POLICY
    assert client.threads and client.threads[0] != threading.get_ident()


def test_event_loop_keeps_pumping_while_triage_is_blocked() -> None:
    """A slow Warden must not starve the watchdog and lease renewal on the loop."""
    _run(_loop_live_during_triage())


async def _loop_live_during_triage() -> None:
    release = threading.Event()
    client = ThreadProbeClient(_text_message(_proposal_json("escalate")), release)
    harness = _harness(
        warden=Warden(client, RecordingSession()),
        inline_triage=False,
        policies=(_rule(PolicyAction.BLOCK),),
    )
    await _startup(harness)
    task = asyncio.create_task(
        harness.broker.request_approval(ApprovalIn.model_validate(AGENT_BODY))
    )
    assert await asyncio.to_thread(client.entered.wait, 5)
    await harness.broker.on_event(_tick(t=500))
    await harness.broker.pump()
    release.set()
    out = await asyncio.wait_for(task, timeout=5)
    assert client.released_in_time == [True]
    assert out.verdict == Verdict.DENIED


_TICK_LINE = (
    b'{"ev":"tick","dial":5,"relay":false,"armed":false,"lease_ms":0,"btns":0,"t":%d}\n'
)


def test_valid_lines_between_garbage_reset_the_unparseable_count() -> None:
    _run(_unparseable_count_resets())


async def _unparseable_count_resets() -> None:
    harness = _harness()
    await _startup(harness)
    for index in range(3):
        await harness.broker.feed_line(b"not-json\n")
        await harness.broker.feed_line(_TICK_LINE % (200 + index))
    assert harness.supervisor.healthy is True
    for _ in range(3):
        await harness.broker.feed_line(b"\xff\n")
    assert harness.supervisor.healthy is False


def test_request_after_safe_state_is_link_lost_without_an_armed_audit() -> None:
    _run(_request_after_safe_state())


async def _request_after_safe_state() -> None:
    harness = _harness()
    await _startup(harness)
    harness.clock.advance(3.001)
    await harness.broker.pump()
    assert harness.supervisor.healthy is False
    writes = len(harness.transport.writes)
    task = asyncio.create_task(
        harness.broker.request_approval(ApprovalIn.model_validate(AGENT_BODY))
    )
    await _wait_for(task.done)
    out = task.result()
    assert out.verdict == Verdict.LINK_LOST
    assert out.decided_by == DecidedBy.SYSTEM
    assert not [
        event
        for event, request_id, _ in harness.audits
        if event == AuditEvent.ARMED and request_id == out.request_id
    ]
    assert "arm" not in _cmds(_frames(harness.transport)[writes:])
    assert harness.broker.armed_id is None


def test_policy_dwell_s_is_used_not_forced_to_sixty() -> None:
    _run(_policy_dwell_used())


async def _policy_dwell_used() -> None:
    rule = PolicyRule(
        tool_pattern="*",
        min_dial=10,
        action=PolicyAction.ESCALATE,
        relay_gated=True,
        dwell_s=6,
    )
    harness = _harness(policies=(rule,))
    assert harness.broker.policies_payload()["policies"][0]["dwell_s"] == 6
    await _startup(harness)
    task = asyncio.create_task(
        harness.broker.request_approval(ApprovalIn.model_validate(AGENT_BODY))
    )
    armed = await _wait_armed(harness, cast(AsyncClient, None))
    await _human_approve(harness, str(armed["request_id"]))
    assert (await task).verdict == Verdict.APPROVED
    frames = _frames(harness.transport)
    close_at = max(
        i
        for i, f in enumerate(frames)
        if f.get("cmd") == "relay" and f.get("closed") is True
    )
    for _ in range(2):
        harness.clock.advance(3.0)
        await harness.broker.on_event(
            _tick(t=int(harness.clock.t * 1000) + 10_000, armed=True)
        )
    after = _frames(harness.transport)[close_at:]
    assert any(f.get("cmd") == "relay" and f.get("closed") is False for f in after)


class RaisingClient:
    def __init__(self) -> None:
        self.messages = self

    def create(self, **kwargs: Any) -> StubMessage:
        del kwargs
        raise RuntimeError("anthropic unreachable")


def _assert_high_risk_display(harness: Harness, since: int) -> None:
    armed = harness.broker.pending_payload()["armed"]
    assert armed is not None
    lcds = _lcd_frames(harness, since)
    assert lcds == [
        {
            "id": lcds[0]["id"],
            "cmd": "lcd",
            "l1": armed["short_code"],
            "l2": "SEE READER",
        }
    ]
    text = json.dumps(lcds)
    assert str(AGENT_BODY["tool_name"]) not in text
    assert str(AGENT_BODY["justification"]) not in text
    assert any(
        f.get("cmd") == "led" and f.get("state") == "red"
        for f in _frames(harness.transport)[since:]
    )


def test_unknown_or_unusable_risk_class_gets_the_high_risk_lcd() -> None:
    for risk_class in ("catastrophic", "", "blocked"):
        _run(_risk_display(_harness(risk_class=risk_class)))


def test_warden_unavailable_gets_the_high_risk_lcd() -> None:
    _run(_risk_display(_harness(warden=Warden(RaisingClient(), RecordingSession()))))


async def _risk_display(harness: Harness) -> None:
    await _startup(harness)
    since = len(harness.transport.writes)
    task = asyncio.create_task(
        harness.broker.request_approval(ApprovalIn.model_validate(AGENT_BODY))
    )
    await _wait_armed(harness, cast(AsyncClient, None))
    _assert_high_risk_display(harness, since)
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass


def test_saving_an_existing_policy_keeps_its_match_position() -> None:
    _run(_upsert_in_place())


async def _upsert_in_place() -> None:
    harness = _harness(
        policies=(
            _rule(PolicyAction.ESCALATE, pattern="db.*"),
            _rule(PolicyAction.BLOCK, pattern="db.drop_*"),
        )
    )
    async with _client(harness) as client:
        await _startup(harness)
        response = await client.put(
            "/policies/db.*",
            json={"action": "escalate", "min_dial": 10, "relay_gated": False},
            headers=_auth(
                harness.ui,
                Origin=UI_ORIGIN,
                **{"X-CSRF-Token": harness.csrf_secret},
            ),
        )
        assert response.status_code == 200
        patterns = [row["tool_pattern"] for row in response.json()["policies"]]
        assert patterns == ["db.*", "db.drop_*"]


def test_link_lost_still_releases_and_actuates_when_the_audit_store_fails() -> None:
    _run(_release_despite_audit_failure())


async def _release_despite_audit_failure() -> None:
    failing = {"on": False}

    def hook(name: str) -> None:
        del name
        if failing["on"]:
            raise RuntimeError("audit store unavailable")

    harness = _harness(on_audit_hook=hook)
    await _startup(harness)
    task = asyncio.create_task(
        harness.broker.request_approval(ApprovalIn.model_validate(AGENT_BODY))
    )
    await _wait_armed(harness, cast(AsyncClient, None))
    before = len(harness.transport.writes)
    failing["on"] = True
    harness.clock.advance(3.001)
    await harness.broker.pump()
    await _wait_for(task.done)
    assert task.result().verdict == Verdict.LINK_LOST
    assert harness.supervisor.healthy is False
    assert _safe_actuators_after(harness, before)


def _body(**fields: object) -> bytes:
    return json.dumps({**AGENT_BODY, **fields}).encode("ascii")


def _nested_tool_args(
    depth: int, *, container: str = "object", leaf: object = "users_backup"
) -> dict[str, object]:
    """`depth` nested containers, counting tool_args itself as the first."""
    value = leaf
    for _ in range(depth - 1):
        value = {"k": value} if container == "object" else [value]
    return {"k": value}


_RAW_HEAD = b'{"actor":"claude-code/session-4f2a","tool_name":"db.drop_table",'
POISONED_BODIES: dict[str, bytes] = {
    "tool_args_nan": _RAW_HEAD + b'"tool_args":{"n":NaN},"justification":"j"}',
    "tool_args_nested_infinity": _RAW_HEAD
    + b'"tool_args":{"n":[1,{"m":-Infinity}]},"justification":"j"}',
    "tool_args_is_nan": _RAW_HEAD + b'"tool_args":NaN,"justification":"j"}',
    "actor_is_nan": (
        b'{"actor":NaN,"tool_name":"db.drop_table","tool_args":{},"justification":"j"}'
    ),
    "tool_args_lone_surrogate": _RAW_HEAD
    + b'"tool_args":{"table":"\\ud800"},"justification":"j"}',
    "nul_in_actor": _body(actor="claude-code/\u0000"),
    "nul_in_tool_name": _body(tool_name="db.drop\u0000table"),
    "nul_in_justification": _body(justification="cleaning\u0000up"),
    "nul_in_nested_tool_args_value": _body(
        tool_args={"rows": [{"table": "users\u0000"}]}
    ),
    "nul_in_tool_args_key": _body(tool_args={"ta\u0000ble": "users"}),
    "c0_in_tool_args_value": _body(tool_args={"table": "users\x1b[2J"}),
    "nul_at_deepest_legal_level": _body(
        tool_args=_nested_tool_args(MAX_TOOL_ARGS_DEPTH, leaf="users\u0000")
    ),
}


async def _post_raw(client: AsyncClient, raw: bytes, token: str | None) -> Any:
    """A bounded wait: on a broken broker the bad request queues and never returns."""
    headers = {"Content-Type": "application/json"}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    return await asyncio.wait_for(
        client.post("/request_approval", content=raw, headers=headers), timeout=5
    )


def _resolved_for(harness: Harness, request_id: str) -> list[object]:
    return [
        payload
        for event, rid, payload in harness.audits
        if event == AuditEvent.RESOLVED and rid == request_id
    ]


def _relay_close_frames(harness: Harness) -> list[dict[str, object]]:
    return [
        frame
        for frame in _frames(harness.transport)
        if frame.get("cmd") == "relay" and frame.get("closed") is True
    ]


@pytest.mark.parametrize("vector", sorted(POISONED_BODIES))
def test_poisoned_request_is_422_and_disturbs_no_other_request(vector: str) -> None:
    """One agent's bad body used to send every caller home as link_lost."""
    _run(_poisoned_request(POISONED_BODIES[vector]))


async def _poisoned_request(raw: bytes) -> None:
    harness = _harness(strict_audit=True)
    async with _client(harness) as client:
        await _startup(harness)
        victim = asyncio.create_task(_post_approval(client, harness.agent))
        armed = await _wait_armed(harness, client)
        victim_id = str(armed["request_id"])
        writes = len(harness.transport.writes)
        audits = len(harness.audits)

        response = await _post_raw(client, raw, harness.agent)

        assert response.status_code == 422
        assert harness.supervisor.healthy is True
        assert harness.audits[audits:] == []
        assert len(harness.transport.writes) == writes
        assert harness.broker.armed_id == victim_id
        assert harness.store.pending_count() == 1
        assert (await client.get("/health")).json()["pending"] == 1
        assert not victim.done()
        await _human_deny(harness, victim_id)
        body = (await victim).json()
        assert body["verdict"] == Verdict.DENIED
        assert body["decided_by"] == DecidedBy.HUMAN


def test_malformed_body_without_a_token_cannot_enter_the_safe_state() -> None:
    """The default 422 echoed NaN back and failed to render, before any auth ran."""
    _run(_unauthenticated_malformed_body())


async def _unauthenticated_malformed_body() -> None:
    harness = _harness()
    async with _client(harness) as client:
        await _startup(harness)
        victim = asyncio.create_task(_post_approval(client, harness.agent))
        armed = await _wait_armed(harness, client)
        for raw in (POISONED_BODIES["actor_is_nan"], POISONED_BODIES["tool_args_nan"]):
            response = await _post_raw(client, raw, None)
            assert response.status_code == 422
            assert "nan" not in response.text.lower()
        policy = await client.put(
            "/policies/db.drop_table",
            content=b'{"action":"block","min_dial":NaN}',
            headers={"Content-Type": "application/json"},
        )
        assert policy.status_code == 422
        assert harness.supervisor.healthy is True
        assert harness.broker.armed_id == armed["request_id"]
        await _human_deny(harness, str(armed["request_id"]))
        assert (await victim).json()["decided_by"] == DecidedBy.HUMAN


def test_lcd_control_characters_are_422_not_an_arming_failure() -> None:
    _run(_lcd_control_characters())


async def _lcd_control_characters() -> None:
    harness = _harness(strict_audit=True)
    async with _client(harness) as client:
        await _startup(harness)
        response = await _post_raw(
            client,
            _body(tool_name="\x01" * 16, justification="\x01" * 16),
            harness.agent,
        )
        assert response.status_code == 422
        assert harness.supervisor.healthy is True
        assert harness.store.pending_count() == 0
        assert not [e for e, _, _ in harness.audits if e == AuditEvent.SAFE_STATE]

        task = asyncio.create_task(_post_approval(client, harness.agent))
        armed = await _wait_armed(harness, client)
        await _human_approve(harness, str(armed["request_id"]))
        body = (await task).json()
        assert body["verdict"] == Verdict.APPROVED
        assert body["decided_by"] == DecidedBy.HUMAN


def test_request_that_raised_mid_handler_is_not_left_pending() -> None:
    """Rule 5 still fires for a genuine fault, but the row must not linger."""
    _run(_raised_request_not_pending())


async def _raised_request_not_pending() -> None:
    def hook(name: str) -> None:
        if name == AuditEvent.REQUEST_CREATED:
            raise RuntimeError("audit store unavailable")

    harness = _harness(on_audit_hook=hook)
    async with _client(harness) as client:
        await _startup(harness)
        with pytest.raises(RuntimeError):
            await _post_approval(client, harness.agent)
        assert harness.supervisor.healthy is False
        assert harness.store.pending_count() == 0
        assert (await client.get("/health")).json()["pending"] == 0


def test_auto_approve_in_the_safe_state_refuses_link_lost() -> None:
    _run(_auto_approve_in_safe_state())


async def _auto_approve_in_safe_state() -> None:
    harness = _harness(
        action="auto_approve",
        risk_class="low",
        policies=(_rule(PolicyAction.AUTO_APPROVE),),
    )
    async with _client(harness) as client:
        await _startup(harness)
        harness.clock.advance(3.001)
        await harness.broker.pump()
        assert harness.supervisor.healthy is False

        response = await _post_approval(client, harness.agent)

        assert response.status_code == 200
        body = response.json()
        assert body["approved"] is False
        assert body["verdict"] == Verdict.LINK_LOST
        assert body["decided_by"] == DecidedBy.SYSTEM
        assert _resolved_for(harness, body["request_id"]) == [
            {
                "verdict": Verdict.LINK_LOST,
                "decided_by": DecidedBy.SYSTEM,
                "reason": "link lost",
            }
        ]


async def _armed_relay_gated(
    transport: StallingTransport,
) -> tuple[Harness, asyncio.Task[Any], str]:
    harness = _harness(
        transport=transport,
        policies=(_rule(PolicyAction.ESCALATE, relay_gated=True),),
    )
    await _startup(harness)
    task = asyncio.create_task(
        harness.broker.request_approval(ApprovalIn.model_validate(AGENT_BODY))
    )
    armed = await _wait_armed(harness, cast(AsyncClient, None))
    return harness, task, str(armed["request_id"])


@pytest.mark.parametrize("after_frame", [False, True], ids=["before", "after"])
def test_press_while_expiry_disarms_cannot_approve_or_close(after_frame: bool) -> None:
    """Expiry already answered the caller; the Supervisor must not still be ARMED."""
    _run(_expiry_disarm_window(after_frame))


async def _expiry_disarm_window(after_frame: bool) -> None:
    transport = StallingTransport()
    harness, task, request_id = await _armed_relay_gated(transport)
    harness.clock.advance(30 * 60)
    device_t = int(harness.clock.t * 1000)
    await harness.broker.on_event(_tick(t=device_t, armed=True))
    transport.stall_cmd = "disarm"
    transport.after_frame = after_frame
    pump = asyncio.create_task(harness.broker.pump())
    await transport.stalled.wait()
    out = await task
    assert out.verdict == Verdict.EXPIRED
    assert out.decided_by == DecidedBy.SYSTEM

    await harness.broker.on_event(
        ButtonEvent(which="approve", req=request_id, t=device_t + 50)
    )
    transport.release.set()
    await pump

    assert _relay_close_frames(harness) == []
    assert _resolved_for(harness, request_id) == [
        {
            "verdict": Verdict.EXPIRED,
            "decided_by": DecidedBy.SYSTEM,
            "reason": "request expired",
        }
    ]
    assert not [
        e
        for e, rid, _ in harness.audits
        if e == AuditEvent.BUTTON and rid == request_id
    ]


def test_press_while_device_reset_disarms_cannot_approve_or_close() -> None:
    _run(_boot_disarm_window())


async def _boot_disarm_window() -> None:
    transport = StallingTransport()
    harness, task, request_id = await _armed_relay_gated(transport)
    device_t = int(harness.clock.t * 1000) + 10_000
    await harness.broker.on_event(_tick(t=device_t, armed=True))
    transport.stall_cmd = "disarm"
    boot = asyncio.create_task(harness.broker.on_event(BootEvent(fw="1.0.0", t=12)))
    await transport.stalled.wait()
    out = await task
    assert out.verdict == Verdict.DENIED
    assert out.decided_by == DecidedBy.SYSTEM
    assert out.reason == "device_reset"

    await harness.broker.on_event(
        ButtonEvent(which="approve", req=request_id, t=device_t + 50)
    )
    transport.release.set()
    await boot

    assert _relay_close_frames(harness) == []
    assert _resolved_for(harness, request_id) == [
        {
            "verdict": Verdict.DENIED,
            "decided_by": DecidedBy.SYSTEM,
            "reason": "device_reset",
        }
    ]


async def _until(predicate: Callable[[], bool]) -> None:
    """Triage finishes on a worker thread, so keep yielding until it lands."""
    while not predicate():
        await asyncio.sleep(0)


def _arm_frame_sent(harness: Harness) -> bool:
    armed_id = harness.broker.armed_id
    return armed_id is not None and any(
        frame.get("cmd") == "arm" and frame.get("req") == armed_id
        for frame in _frames(harness.transport)
    )


def _held_triage(
    policies: Sequence[PolicyRule],
) -> tuple[Harness, ThreadProbeClient, threading.Event]:
    release = threading.Event()
    probe = ThreadProbeClient(
        _text_message(_proposal_json("auto_approve", risk_class="low")), release
    )
    harness = _harness(
        warden=Warden(probe, RecordingSession()),
        inline_triage=False,
        policies=policies,
    )
    return harness, probe, release


def test_dial_raised_during_triage_escalates_instead_of_auto_approving() -> None:
    _run(_dial_raised_during_triage())


async def _dial_raised_during_triage() -> None:
    harness, probe, release = _held_triage(
        (_rule(PolicyAction.AUTO_APPROVE, min_dial=8),)
    )
    await _startup(harness)
    task = asyncio.create_task(
        harness.broker.request_approval(ApprovalIn.model_validate(AGENT_BODY))
    )
    assert await asyncio.to_thread(probe.entered.wait, 5)
    await harness.broker.on_event(
        TickEvent(dial=10, relay=False, armed=False, lease_ms=0, btns=0, t=500)
    )
    release.set()
    await asyncio.wait_for(_until(lambda: _arm_frame_sent(harness)), timeout=5)

    request_id = str(harness.broker.armed_id)
    assert not task.done()
    assert _resolved_for(harness, request_id) == []
    warden = cast(
        dict[str, object],
        next(p for e, _, p in harness.audits if e == AuditEvent.WARDEN_VERDICT),
    )
    assert warden["proposal"] == PolicyAction.AUTO_APPROVE
    assert warden["resolved"] == PolicyAction.ESCALATE
    assert [p for e, _, p in harness.audits if e == AuditEvent.POLICY_OVERRIDE] == [
        {"from": PolicyAction.AUTO_APPROVE, "to": PolicyAction.ESCALATE}
    ]
    await _human_deny(harness, request_id)
    out = await asyncio.wait_for(task, timeout=5)
    assert out.verdict == Verdict.DENIED
    assert out.decided_by == DecidedBy.HUMAN


def test_block_saved_during_triage_denies_instead_of_auto_approving() -> None:
    _run(_block_saved_during_triage())


async def _block_saved_during_triage() -> None:
    harness, probe, release = _held_triage(
        (_rule(PolicyAction.AUTO_APPROVE, pattern="db.*"),)
    )
    await _startup(harness)
    before = len(harness.transport.writes)
    task = asyncio.create_task(
        harness.broker.request_approval(ApprovalIn.model_validate(AGENT_BODY))
    )
    assert await asyncio.to_thread(probe.entered.wait, 5)
    harness.broker.upsert_policy(
        "db.*",
        PolicyUpdate(action=PolicyAction.BLOCK, min_dial=10),
        updated_by="ui",
    )
    release.set()
    out = await asyncio.wait_for(task, timeout=5)

    assert out.verdict == Verdict.DENIED
    assert out.decided_by == DecidedBy.POLICY
    assert not [
        p
        for e, _, p in harness.audits
        if e == AuditEvent.RESOLVED
        and isinstance(p, dict)
        and p.get("verdict") == Verdict.APPROVED
    ]
    assert _frames(harness.transport)[before:] == []


WARDEN_PATHS: dict[str, tuple[str, str, tuple[PolicyRule, ...], PolicyAction]] = {
    "block": ("block", "db.wipe", (), PolicyAction.BLOCK),
    "auto_approve": (
        "auto_approve",
        "file.read",
        (_rule(PolicyAction.AUTO_APPROVE, pattern="file.read"),),
        PolicyAction.AUTO_APPROVE,
    ),
    "escalate": ("escalate", "db.truncate_table", (), PolicyAction.ESCALATE),
    "relay_gated_auto_approve": (
        "auto_approve",
        "pump.start",
        (_rule(PolicyAction.AUTO_APPROVE, pattern="pump.start", relay_gated=True),),
        PolicyAction.ESCALATE,
    ),
}


def _warden_verdicts(harness: Harness, *, besides: str) -> list[dict[str, object]]:
    return [
        cast(dict[str, object], payload)
        for event, request_id, payload in harness.audits
        if event == AuditEvent.WARDEN_VERDICT and request_id != besides
    ]


@pytest.mark.parametrize("path", sorted(WARDEN_PATHS))
@pytest.mark.parametrize("vector", sorted(UNRECORDABLE))
def test_unrecordable_warden_reasoning_cannot_take_the_broker_down(
    vector: str, path: str
) -> None:
    """One model output with a lone surrogate or NUL sent every caller home."""
    _run(_unrecordable_warden_reasoning(vector, path))


async def _unrecordable_warden_reasoning(vector: str, path: str) -> None:
    raw, escaped = UNRECORDABLE[vector]
    proposal, tool_name, policies, expected = WARDEN_PATHS[path]
    warden = Warden(
        ScriptedClient(
            [
                _text_message(_proposal_json("escalate")),
                _text_message(
                    _proposal_json(proposal, risk_class="low", reasoning=raw)
                ),
            ]
        ),
        RecordingSession(),
    )
    harness = _harness(warden=warden, policies=policies, strict_audit=True)
    async with _client(harness) as client:
        await _startup(harness)
        victim = asyncio.create_task(_post_approval(client, harness.agent))
        victim_id = str((await _wait_armed(harness, client))["request_id"])

        request = asyncio.create_task(
            _post_approval(
                client, harness.agent, {**AGENT_BODY, "tool_name": tool_name}
            )
        )
        await _wait_for(
            lambda: request.done() or bool(_warden_verdicts(harness, besides=victim_id))
        )

        assert harness.supervisor.healthy is True
        assert not [e for e, _, _ in harness.audits if e == AuditEvent.SAFE_STATE]
        assert harness.broker.armed_id == victim_id
        assert not victim.done()
        [verdict] = _warden_verdicts(harness, besides=victim_id)
        assert verdict["reasoning"] == escaped
        assert verdict["resolved"] == expected
        if expected is PolicyAction.ESCALATE:
            await _wait_for(lambda: bool(harness.broker.pending_payload()["queue"]))
            assert not request.done()
            pending = await client.get("/pending", headers=_auth(harness.ui_ro))
            assert pending.status_code == 200
            assert [item["reasoning"] for item in pending.json()["queue"]] == [escaped]
        else:
            response = await request
            assert response.status_code == 200
            body = response.json()
            assert body["reason"] == escaped
            assert body["approved"] is (expected is PolicyAction.AUTO_APPROVE)
            assert body["decided_by"] == (
                DecidedBy.WARDEN_AUTO
                if expected is PolicyAction.AUTO_APPROVE
                else DecidedBy.POLICY
            )

        await _human_deny(harness, victim_id)
        victim_body = (await victim).json()
        assert victim_body["verdict"] == Verdict.DENIED
        assert victim_body["decided_by"] == DecidedBy.HUMAN

        if expected is PolicyAction.ESCALATE:
            harness.clock.advance(2.0)
            await harness.broker.on_event(_tick(t=30_000, btns=0))
            await harness.broker.pump()
            request_id = str((await _wait_armed(harness, client))["request_id"])
            await _human_deny(harness, request_id)
            body = (await request).json()
            assert body["verdict"] == Verdict.DENIED
            assert body["decided_by"] == DecidedBy.HUMAN

        assert harness.supervisor.healthy is True
        assert _relay_close_frames(harness) == []
        assert not [
            payload
            for event, _, payload in harness.audits
            if event == AuditEvent.RESOLVED
            and isinstance(payload, dict)
            and payload.get("verdict") == Verdict.LINK_LOST
        ]


TOO_DEEP_TOOL_ARGS = (MAX_TOOL_ARGS_DEPTH + 1, 97, 120, 480, 700, 1000)


@pytest.mark.parametrize("container", ["object", "array"])
def test_tool_args_depth_bound_counts_objects_and_arrays_alike(
    container: str,
) -> None:
    legal = _nested_tool_args(MAX_TOOL_ARGS_DEPTH, container=container)
    assert ApprovalIn.model_validate({**AGENT_BODY, "tool_args": legal})
    with pytest.raises(ValueError, match="nested too deeply"):
        ApprovalIn.model_validate(
            {
                **AGENT_BODY,
                "tool_args": _nested_tool_args(
                    MAX_TOOL_ARGS_DEPTH + 1, container=container
                ),
            }
        )


async def _post_settled(
    harness: Harness, client: AsyncClient, tool_args: dict[str, object]
) -> asyncio.Task[Any]:
    """Return once the request is answered or queued behind the armed one."""
    raw = json.dumps({**AGENT_BODY, "tool_args": tool_args}).encode("ascii")
    task = asyncio.create_task(
        client.post(
            "/request_approval",
            content=raw,
            headers=_auth(harness.agent, **{"Content-Type": "application/json"}),
        )
    )
    await _wait_for(
        lambda: task.done() or bool(harness.broker.pending_payload()["queue"]),
        steps=1000,
    )
    return task


@pytest.mark.parametrize("container", ["object", "array"])
@pytest.mark.parametrize("depth", TOO_DEEP_TOOL_ARGS)
def test_tool_args_too_deep_to_read_back_is_422_and_the_armed_request_stays_armed(
    depth: int, container: str
) -> None:
    """Accepted, these broke GET /pending, GET /audit, or append() later.

    Each of those raised into the catch-all, Rule 5 entered the safe state,
    and the request already armed on the device was released as link_lost.
    """
    _run(_too_deep_tool_args(depth, container))


async def _too_deep_tool_args(depth: int, container: str) -> None:
    harness = _harness(strict_audit=True)
    async with _client(harness) as client:
        await _startup(harness)
        victim = asyncio.create_task(_post_approval(client, harness.agent))
        victim_id = str((await _wait_armed(harness, client))["request_id"])
        writes = len(harness.transport.writes)
        audits = len(harness.audits)

        hostile = await _post_settled(
            harness, client, _nested_tool_args(depth, container=container)
        )

        assert hostile.done(), "accepted and queued behind the armed request"
        response = hostile.result()
        assert response.status_code == 422
        assert "nested too deeply" in response.text
        for path in ("/pending", "/audit"):
            read = await client.get(path, headers=_auth(harness.ui_ro))
            assert read.status_code == 200, path
        assert harness.supervisor.healthy is True
        assert harness.audits[audits:] == []
        assert len(harness.transport.writes) == writes
        assert harness.broker.armed_id == victim_id
        assert harness.store.pending_count() == 1
        assert not victim.done()

        await _human_approve(harness, victim_id)
        body = (await asyncio.wait_for(victim, timeout=5)).json()
        assert body["verdict"] == Verdict.APPROVED
        assert body["decided_by"] == DecidedBy.HUMAN
        assert harness.supervisor.healthy is True


@pytest.mark.parametrize("container", ["object", "array"])
def test_deepest_legal_tool_args_stays_readable_queued_and_armed(
    container: str,
) -> None:
    """The bound refuses only what a reader cannot serve back."""
    _run(_deepest_legal_tool_args(container))


async def _deepest_legal_tool_args(container: str) -> None:
    deep = _nested_tool_args(MAX_TOOL_ARGS_DEPTH, container=container)
    harness = _harness(strict_audit=True)
    async with _client(harness) as client:
        await _startup(harness)
        victim = asyncio.create_task(_post_approval(client, harness.agent))
        victim_id = str((await _wait_armed(harness, client))["request_id"])

        request = await _post_settled(harness, client, deep)

        assert not request.done()
        pending = await client.get("/pending", headers=_auth(harness.ui_ro))
        assert pending.status_code == 200
        assert [item["tool_args"] for item in pending.json()["queue"]] == [deep]
        audit_read = await client.get("/audit", headers=_auth(harness.ui_ro))
        assert audit_read.status_code == 200
        assert deep in [
            event["payload"].get("tool_args")
            for event in audit_read.json()["events"]
            if event["event"] == AuditEvent.REQUEST_CREATED
        ]
        assert harness.supervisor.healthy is True
        assert harness.broker.armed_id == victim_id

        await _human_deny(harness, victim_id)
        victim_body = (await asyncio.wait_for(victim, timeout=5)).json()
        assert victim_body["decided_by"] == DecidedBy.HUMAN
        harness.clock.advance(2.0)
        await harness.broker.on_event(_tick(t=3000, btns=0))
        await harness.broker.pump()
        armed = await _wait_armed(harness, client)
        assert armed["tool_args"] == deep
        pending = await client.get("/pending", headers=_auth(harness.ui_ro))
        assert pending.status_code == 200
        assert pending.json()["armed"]["tool_args"] == deep

        await _human_approve(harness, str(armed["request_id"]))
        body = (await asyncio.wait_for(request, timeout=5)).json()
        assert body["verdict"] == Verdict.APPROVED
        assert body["decided_by"] == DecidedBy.HUMAN
        assert harness.supervisor.healthy is True


@dataclass(frozen=True)
class NeverCase:
    """After NEVER on `pressed`, the next request for each probe resolves `after`."""

    policies: tuple[PolicyRule, ...]
    pressed: str
    probes: tuple[str, ...]
    after: PolicyAction


def _demo_seed_policies() -> tuple[PolicyRule, ...]:
    return tuple(run_broker.policy_rules_from_rows(seed_demo.DEMO_POLICIES))


NEVER_CASES: dict[str, NeverCase] = {
    "exact_row_ahead_of_a_broad_auto_approve": NeverCase(
        policies=(
            _rule(PolicyAction.ESCALATE, pattern="db.drop_table"),
            _rule(PolicyAction.AUTO_APPROVE, pattern="db.*"),
        ),
        pressed="db.drop_table",
        probes=("db.drop_table",),
        after=PolicyAction.BLOCK,
    ),
    "relay_gated_row_ahead_of_a_broad_auto_approve": NeverCase(
        policies=(
            _rule(PolicyAction.ESCALATE, pattern="lamp.on", relay_gated=True),
            _rule(PolicyAction.AUTO_APPROVE, pattern="lamp.*"),
        ),
        pressed="lamp.on",
        probes=("lamp.on",),
        after=PolicyAction.BLOCK,
    ),
    "literal_glob_tool_name_over_the_demo_seed": NeverCase(
        policies=(
            *_demo_seed_policies(),
            _rule(PolicyAction.AUTO_APPROVE, pattern="db.*"),
        ),
        pressed="db.drop_*",
        probes=("db.drop_*",),
        after=PolicyAction.BLOCK,
    ),
    "literal_glob_tool_name_leaves_the_names_it_would_glob": NeverCase(
        policies=(
            *_demo_seed_policies(),
            _rule(PolicyAction.AUTO_APPROVE, pattern="db.*"),
        ),
        pressed="db.drop_*",
        probes=("db.drop_table",),
        after=PolicyAction.ESCALATE,
    ),
    "a_tool_named_star_blocks_only_itself": NeverCase(
        policies=(_rule(PolicyAction.ESCALATE, pattern="*"),),
        pressed="*",
        probes=("*",),
        after=PolicyAction.BLOCK,
    ),
    "a_tool_named_star_leaves_every_other_tool": NeverCase(
        policies=(_rule(PolicyAction.ESCALATE, pattern="*"),),
        pressed="*",
        probes=("db.read", "file.write"),
        after=PolicyAction.ESCALATE,
    ),
    "a_question_mark_in_the_tool_name_leaves_its_neighbours": NeverCase(
        policies=(_rule(PolicyAction.ESCALATE, pattern="x*"),),
        pressed="x?",
        probes=("xa",),
        after=PolicyAction.ESCALATE,
    ),
    "empty_policy_table": NeverCase(
        policies=(),
        pressed="db.drop_table",
        probes=("db.drop_table",),
        after=PolicyAction.BLOCK,
    ),
    "shadowed_by_an_earlier_broader_row": NeverCase(
        policies=(_rule(PolicyAction.ESCALATE, pattern="db.*"),),
        pressed="db.drop_table",
        probes=("db.drop_table",),
        after=PolicyAction.BLOCK,
    ),
    "shadowed_by_an_earlier_broader_auto_approve": NeverCase(
        policies=(
            _rule(PolicyAction.AUTO_APPROVE, pattern="db.*", min_dial=0),
            _rule(PolicyAction.AUTO_APPROVE, pattern="db.drop_table", min_dial=0),
        ),
        pressed="db.drop_table",
        probes=("db.drop_table",),
        after=PolicyAction.BLOCK,
    ),
    "glob_metacharacters_in_the_tool_name": NeverCase(
        policies=(_rule(PolicyAction.ESCALATE, pattern="x*"),),
        pressed="x[y]",
        probes=("x[y]",),
        after=PolicyAction.BLOCK,
    ),
}
WIDENING_NEVER_CASES = (
    "exact_row_ahead_of_a_broad_auto_approve",
    "relay_gated_row_ahead_of_a_broad_auto_approve",
    "literal_glob_tool_name_over_the_demo_seed",
)


async def _post_until_settled(
    harness: Harness,
    client: AsyncClient,
    content: bytes | AsyncIterator[bytes],
) -> asyncio.Task[Any]:
    """Return once this request is answered, armed, or queued behind the armed one."""
    known = {row.id for row in (*harness.store.pending(), *harness.store.resolved())}
    task = asyncio.create_task(
        client.post(
            "/request_approval",
            content=content,
            headers=_auth(harness.agent, **{"Content-Type": "application/json"}),
        )
    )

    def settled() -> bool:
        if task.done():
            return True
        payload = harness.broker.pending_payload()
        waiting = [payload["armed"], *payload["queue"]]
        return any(
            item is not None and item["request_id"] not in known for item in waiting
        )

    await _wait_for(settled, steps=1000)
    return task


async def _release_buttons(harness: Harness) -> None:
    """Sit out the arming dead time with every button observed released."""
    harness.clock.advance(2.0)
    await harness.broker.on_event(_tick(t=int(harness.clock.t * 1000) + 10_000, btns=0))
    await harness.broker.pump()


async def _press_never(harness: Harness, client: AsyncClient, tool_name: str) -> None:
    task = asyncio.create_task(
        _post_approval(client, harness.agent, {**AGENT_BODY, "tool_name": tool_name})
    )
    armed = await _wait_armed(harness, client)
    assert armed["tool_name"] == tool_name
    await _human_deny(harness, str(armed["request_id"]), which="never")
    body = (await asyncio.wait_for(task, timeout=5)).json()
    assert body["verdict"] == Verdict.DENIED
    assert body["decided_by"] == DecidedBy.HUMAN
    await _release_buttons(harness)


def _assert_never_edited_in_place(
    before: Sequence[Mapping[str, object]],
    after: Sequence[Mapping[str, object]],
    pressed: str,
) -> None:
    """NEVER writes a block for the exact tool name and moves no other row."""
    pattern = literal_pattern(pressed)
    exact = [row for row in before if row["tool_pattern"] == pattern]
    assert len(after) == len(before) + (0 if exact else 1)
    for index, row in enumerate(before):
        if row["tool_pattern"] == pattern:
            assert after[index]["tool_pattern"] == pattern
            assert after[index]["action"] == PolicyAction.BLOCK
        else:
            assert after[index] == row
    if not exact:
        assert after[-1]["tool_pattern"] == pattern
        assert after[-1]["action"] == PolicyAction.BLOCK


@pytest.mark.parametrize("case", sorted(NEVER_CASES))
def test_never_blocks_the_exact_tool_and_widens_no_other(case: str) -> None:
    """NEVER used to delete the exact row and append the block at the end.

    First match wins, so a broader auto_approve row behind the deleted one
    became the winner: the next request was approved/warden_auto with no
    human, and for a relay_gated row with no relay close either.
    """
    never = NEVER_CASES[case]
    _run(
        _never_then_probe(
            _harness(action="auto_approve", policies=never.policies), never
        )
    )


async def _never_then_probe(harness: Harness, case: NeverCase) -> None:
    before = harness.broker.policies_payload()["policies"]
    async with _client(harness) as client:
        await _startup(harness)
        await _press_never(harness, client, case.pressed)
        for probe in case.probes:
            task = await _post_until_settled(harness, client, _body(tool_name=probe))
            if case.after is PolicyAction.BLOCK:
                assert task.done(), f"{probe} escalated instead of being blocked"
                body = task.result().json()
                assert body["verdict"] == Verdict.DENIED, (probe, body)
                assert body["decided_by"] == DecidedBy.POLICY, (probe, body)
                continue
            assert not task.done(), (probe, task.result().json())
            armed = harness.broker.pending_payload()["armed"]
            assert armed is not None
            assert armed["tool_name"] == probe
            await _human_deny(harness, str(armed["request_id"]))
            body = (await asyncio.wait_for(task, timeout=5)).json()
            assert body["decided_by"] == DecidedBy.HUMAN
            await _release_buttons(harness)
        assert _relay_close_frames(harness) == []
        assert harness.supervisor.healthy is True
        _assert_never_edited_in_place(
            before, harness.broker.policies_payload()["policies"], case.pressed
        )


@pytest.mark.parametrize(
    ("policies", "written"),
    [
        (
            (_rule(PolicyAction.ESCALATE, pattern="db.*"),),
            PolicyRule(
                tool_pattern="db.drop_table",
                min_dial=0,
                action=PolicyAction.BLOCK,
                relay_gated=False,
            ),
        ),
        (
            (_rule(PolicyAction.ESCALATE, pattern="db.drop_table", relay_gated=True),),
            PolicyRule(
                tool_pattern="db.drop_table",
                min_dial=10,
                action=PolicyAction.BLOCK,
                relay_gated=True,
            ),
        ),
    ],
)
def test_never_is_written_through_once_it_already_blocks(
    policies: tuple[PolicyRule, ...], written: PolicyRule
) -> None:
    """DESIGN §12 Q1: NEVER persists, so it must reach the policies store."""
    calls: list[tuple[PolicyRule, str, object]] = []
    holder: list[Harness] = []

    def write(rule: PolicyRule, updated_by: str) -> None:
        governing = strictest_rule(
            rule.tool_pattern,
            _rules_from_payload(holder[0].broker.policies_payload()),
        )
        calls.append((rule, updated_by, governing))

    harness = _harness(policies=policies, on_policy_write=write)
    holder.append(harness)

    async def scenario() -> None:
        async with _client(harness) as client:
            await _startup(harness)
            await _press_never(harness, client, "db.drop_table")

    _run(scenario())

    assert calls == [(written, "system", written)]


def test_a_failed_never_write_still_blocks_the_tool_until_restart() -> None:
    _run(_failed_never_write_still_blocks())


async def _failed_never_write_still_blocks() -> None:
    def write(rule: PolicyRule, updated_by: str) -> None:
        raise RuntimeError("policies table unavailable")

    harness = _harness(
        policies=(_rule(PolicyAction.ESCALATE, pattern="db.*"),),
        on_policy_write=write,
    )
    async with _client(harness) as client:
        await _startup(harness)
        await _press_never(harness, client, "db.drop_table")
        response = await _post_approval(client, harness.agent)
    body = response.json()
    assert (body["verdict"], body["decided_by"]) == (Verdict.DENIED, DecidedBy.POLICY)
    assert harness.supervisor.healthy is True
    assert AuditEvent.SAFE_STATE not in [event for event, _, _ in harness.audits]


def test_never_blocks_before_releasing_caller_or_awaiting_disarm() -> None:
    _run(_never_blocks_before_disarm_wait())


async def _never_blocks_before_disarm_wait() -> None:
    """An immediate retry while disarm is awaiting its ack must already see block."""
    transport = _HoldingTransport("disarm", active=False)
    warden = Warden(
        ScriptedClient(
            [
                _text_message(_proposal_json("escalate")),
                _text_message(_proposal_json("auto_approve")),
            ]
        ),
        RecordingSession(),
    )
    written: list[tuple[PolicyRule, str]] = []
    harness = _harness(
        warden=warden,
        policies=(_rule(PolicyAction.AUTO_APPROVE, pattern="file.read", min_dial=10),),
        transport=transport,
        on_policy_write=lambda rule, updated_by: written.append((rule, updated_by)),
    )
    async with _client(harness) as client:
        await _startup(harness)
        first_task = asyncio.create_task(
            _post_approval(client, harness.agent, AUTO_BODY)
        )
        armed = await _wait_armed(harness, client)
        transport.active = True
        device_t = int(harness.clock.t * 1000) + 10_000
        await harness.broker.on_event(_tick(t=device_t, btns=0, armed=True))
        never_task = asyncio.create_task(
            harness.broker.on_event(
                ButtonEvent(
                    which="never", req=str(armed["request_id"]), t=device_t + 50
                )
            )
        )
        await transport.entered.wait()
        first_body = (await asyncio.wait_for(first_task, timeout=5)).json()
        assert (first_body["verdict"], first_body["decided_by"]) == (
            Verdict.DENIED,
            DecidedBy.HUMAN,
        )
        assert not never_task.done()
        assert len(written) == 1
        assert written[0][0].action is PolicyAction.BLOCK

        retry_body = (await _post_approval(client, harness.agent, AUTO_BODY)).json()
        assert (retry_body["verdict"], retry_body["decided_by"]) == (
            Verdict.DENIED,
            DecidedBy.POLICY,
        )
        transport.release.set()
        await asyncio.wait_for(never_task, timeout=5)


class _DisarmTimeoutTransport(AutoAckTransport):
    def __init__(self) -> None:
        super().__init__()
        self.fail_disarm = False

    async def write(self, frame: bytes) -> Ack:
        payload = json.loads(frame.decode("ascii"))
        if self.fail_disarm and payload.get("cmd") == "disarm":
            self.writes.append(frame)
            raise AckTimeout(f"command {payload['id']} was not acknowledged")
        return await super().write(frame)


def test_never_still_blocks_and_persists_when_disarm_times_out() -> None:
    _run(_never_persists_on_disarm_timeout())


async def _never_persists_on_disarm_timeout() -> None:
    transport = _DisarmTimeoutTransport()
    warden = Warden(
        ScriptedClient(
            [
                _text_message(_proposal_json("escalate")),
                _text_message(_proposal_json("auto_approve")),
            ]
        ),
        RecordingSession(),
    )
    written: list[tuple[PolicyRule, str]] = []
    harness = _harness(
        warden=warden,
        policies=(_rule(PolicyAction.AUTO_APPROVE, pattern="db.*", min_dial=10),),
        transport=transport,
        on_policy_write=lambda rule, updated_by: written.append((rule, updated_by)),
    )
    async with _client(harness) as client:
        await _startup(harness)
        first_task = asyncio.create_task(_post_approval(client, harness.agent))
        armed = await _wait_armed(harness, client)
        transport.fail_disarm = True
        with pytest.raises(AckTimeout):
            await _human_deny(harness, str(armed["request_id"]), which="never")
        first_body = (await asyncio.wait_for(first_task, timeout=5)).json()
        assert (first_body["verdict"], first_body["decided_by"]) == (
            Verdict.DENIED,
            DecidedBy.HUMAN,
        )
        assert written == [
            (
                PolicyRule(
                    tool_pattern="db.drop_table",
                    min_dial=0,
                    action=PolicyAction.BLOCK,
                    relay_gated=False,
                ),
                "system",
            )
        ]
        retry_body = (await _post_approval(client, harness.agent)).json()
        assert (retry_body["verdict"], retry_body["decided_by"]) == (
            Verdict.DENIED,
            DecidedBy.POLICY,
        )


async def _keep_link_and_pump(harness: Harness, seconds: float) -> None:
    harness.clock.advance(seconds)
    await harness.broker.on_event(_tick(t=int(harness.clock.t * 1000) + 10_000))
    await harness.broker.pump()


def test_a_failed_never_write_is_retried_until_the_store_takes_it() -> None:
    _run(_failed_never_write_retried())


async def _failed_never_write_retried() -> None:
    """DESIGN §12 Q1: a NEVER the store refused once was lost at the restart.

    Logging the failure left the block in memory only, so the tool went back
    to its stored row the next time the broker started.
    """
    attempts: list[tuple[PolicyRule, str]] = []

    def write(rule: PolicyRule, updated_by: str) -> None:
        attempts.append((rule, updated_by))
        if len(attempts) == 1:
            raise RuntimeError("policies table unavailable")

    harness = _harness(
        policies=(_rule(PolicyAction.ESCALATE, pattern="db.*"),),
        on_policy_write=write,
    )
    blocked = PolicyRule(
        tool_pattern="db.drop_table",
        min_dial=0,
        action=PolicyAction.BLOCK,
        relay_gated=False,
    )
    async with _client(harness) as client:
        await _startup(harness)
        task = asyncio.create_task(_post_approval(client, harness.agent))
        armed = await _wait_armed(harness, client)
        await _human_deny(harness, str(armed["request_id"]), which="never")
        await asyncio.wait_for(task, timeout=5)
        assert attempts == [(blocked, "system")]

        for _ in range(60):
            if len(attempts) > 1:
                break
            await _keep_link_and_pump(harness, 1.0)
        assert attempts == [(blocked, "system"), (blocked, "system")]
        for _ in range(60):
            await _keep_link_and_pump(harness, 1.0)
        assert len(attempts) == 2

        retry_body = (await _post_approval(client, harness.agent)).json()
    assert (retry_body["verdict"], retry_body["decided_by"]) == (
        Verdict.DENIED,
        DecidedBy.POLICY,
    )
    assert harness.supervisor.healthy is True


def test_a_never_the_store_always_refuses_cannot_stop_later_nevers_persisting() -> None:
    _run(_stuck_never_write_does_not_starve_others())


async def _stuck_never_write_does_not_starve_others() -> None:
    """One unstorable NEVER returned from the retry loop before any later one.

    Every later NEVER then stayed in memory only, and after a restart those
    tools were back on their stored rows, auto_approve included.
    """
    attempts: list[str] = []

    def write(rule: PolicyRule, updated_by: str) -> None:
        attempts.append(rule.tool_pattern)
        if rule.tool_pattern == "db.drop_table":
            raise RuntimeError("index row size exceeds btree version 4 maximum")

    harness = _harness(
        policies=(_rule(PolicyAction.ESCALATE, pattern="*"),),
        on_policy_write=write,
    )
    async with _client(harness) as client:
        await _startup(harness)
        await _press_never(harness, client, "db.drop_table")
        await _press_never(harness, client, "file.delete")
        assert attempts.count("file.delete") == 1, attempts

        for _ in range(12):
            await _keep_link_and_pump(harness, 1.0)
        await _press_never(harness, client, "mail.send")

        for tool_name in ("db.drop_table", "file.delete", "mail.send"):
            body = (
                await _post_approval(
                    client, harness.agent, {**AGENT_BODY, "tool_name": tool_name}
                )
            ).json()
            assert (body["verdict"], body["decided_by"]) == (
                Verdict.DENIED,
                DecidedBy.POLICY,
            ), tool_name
    assert attempts.count("file.delete") == 1, attempts
    assert attempts.count("mail.send") == 1, attempts
    assert attempts.count("db.drop_table") >= 3, attempts
    assert harness.supervisor.healthy is True


def test_never_records_the_verdict_before_the_write_through_runs() -> None:
    _run(_never_verdict_before_write())


async def _never_verdict_before_write() -> None:
    """The store is the slowest step and may fail; the press must not wait on it.

    The write-through ran before the human's verdict was applied, so a store
    that raised or hung held the pressed request's caller with it.
    """
    seen: list[tuple[object, object, bool]] = []
    holder: list[Harness] = []
    pressed: list[str] = []

    def write(rule: PolicyRule, updated_by: str) -> None:
        row = holder[0].store.get(pressed[0])
        assert row is not None
        seen.append((row.verdict, row.decided_by, row.event.is_set()))

    harness = _harness(
        policies=(_rule(PolicyAction.ESCALATE, pattern="db.*"),),
        on_policy_write=write,
    )
    holder.append(harness)
    async with _client(harness) as client:
        await _startup(harness)
        task = asyncio.create_task(_post_approval(client, harness.agent))
        armed = await _wait_armed(harness, client)
        pressed.append(str(armed["request_id"]))
        await _human_deny(harness, pressed[0], which="never")
        await asyncio.wait_for(task, timeout=5)
    assert seen == [(Verdict.DENIED, DecidedBy.HUMAN, True)]


def test_a_queued_duplicate_of_a_never_pressed_tool_never_arms() -> None:
    _run(_queued_duplicate_refused_by_never())


async def _queued_duplicate_refused_by_never() -> None:
    """T4: a retry already queued behind the pressed request still armed.

    After the dead time it reached the device, and an APPROVE press on it
    approved the very tool the human had just said NEVER to.
    """
    harness = _harness(
        action="auto_approve",
        policies=(_rule(PolicyAction.AUTO_APPROVE, pattern="db.*", min_dial=0),),
        strict_audit=True,
    )
    other_body = {**AGENT_BODY, "tool_name": "file.write"}
    async with _client(harness) as client:
        await _startup(harness)
        first_task = asyncio.create_task(_post_approval(client, harness.agent))
        first = await _wait_armed(harness, client)
        dup_task = asyncio.create_task(_post_approval(client, harness.agent))
        other_task = asyncio.create_task(
            _post_approval(client, harness.agent, other_body)
        )
        await _wait_for(lambda: harness.store.pending_count() == 3)
        before = len(harness.transport.writes)

        await _human_deny(harness, str(first["request_id"]), which="never")
        first_body = (await asyncio.wait_for(first_task, timeout=5)).json()
        assert (first_body["verdict"], first_body["decided_by"]) == (
            Verdict.DENIED,
            DecidedBy.HUMAN,
        )
        dup_body = (await asyncio.wait_for(dup_task, timeout=5)).json()
        assert (dup_body["verdict"], dup_body["decided_by"], dup_body["approved"]) == (
            Verdict.DENIED,
            DecidedBy.POLICY,
            False,
        )
        dup_events = [
            (event, payload)
            for event, request_id, payload in harness.audits
            if request_id == dup_body["request_id"]
        ]
        assert dup_events[-2:] == [
            (
                AuditEvent.POLICY_OVERRIDE,
                {"from": PolicyAction.ESCALATE.value, "to": PolicyAction.BLOCK.value},
            ),
            (
                AuditEvent.RESOLVED,
                {
                    "verdict": Verdict.DENIED,
                    "decided_by": DecidedBy.POLICY,
                    "reason": "blocked by policy",
                },
            ),
        ]

        await _release_buttons(harness)
        other = await _wait_armed(harness, client)
        assert other["tool_name"] == "file.write"
        await _human_approve(harness, str(dup_body["request_id"]))
        assert harness.broker.armed_id == other["request_id"]
        assert not [
            frame
            for frame in _frames(harness.transport)[before:]
            if frame.get("req") == dup_body["request_id"]
        ]
        await _human_approve(harness, str(other["request_id"]))
        other_out = (await asyncio.wait_for(other_task, timeout=5)).json()
    assert (other_out["verdict"], other_out["decided_by"]) == (
        Verdict.APPROVED,
        DecidedBy.HUMAN,
    )
    assert _relay_close_frames(harness) == []


def test_a_queued_duplicate_is_still_refused_when_its_refusal_cannot_be_audited() -> (
    None
):
    _run(_queued_duplicate_refused_without_audit())


async def _queued_duplicate_refused_without_audit() -> None:
    """F8: no audit means no approval, and a refusal still releases its caller.

    The refusal runs inside the NEVER press, which must still finish: the
    pressed request denied by the human, the block stored, the link up.
    """
    failing = {"override": False}

    def hook(name: str) -> None:
        if failing["override"] and name == AuditEvent.POLICY_OVERRIDE:
            raise RuntimeError("audit store unavailable")

    written: list[tuple[PolicyRule, str]] = []
    harness = _harness(
        policies=(_rule(PolicyAction.ESCALATE, pattern="db.*"),),
        on_audit_hook=hook,
        on_policy_write=lambda rule, updated_by: written.append((rule, updated_by)),
    )
    async with _client(harness) as client:
        await _startup(harness)
        first_task = asyncio.create_task(_post_approval(client, harness.agent))
        first = await _wait_armed(harness, client)
        dup_task = asyncio.create_task(_post_approval(client, harness.agent))
        await _wait_for(lambda: harness.store.pending_count() == 2)

        failing["override"] = True
        await _human_deny(harness, str(first["request_id"]), which="never")
        first_body = (await asyncio.wait_for(first_task, timeout=5)).json()
        dup_body = (await asyncio.wait_for(dup_task, timeout=5)).json()
    assert (first_body["verdict"], first_body["decided_by"]) == (
        Verdict.DENIED,
        DecidedBy.HUMAN,
    )
    assert (dup_body["verdict"], dup_body["decided_by"], dup_body["approved"]) == (
        Verdict.DENIED,
        DecidedBy.POLICY,
        False,
    )
    assert [rule.action for rule, _ in written] == [PolicyAction.BLOCK]
    assert harness.store.pending_count() == 0
    assert harness.supervisor.healthy is True


def test_a_queued_request_blocked_by_a_policy_edit_never_arms_and_is_released() -> None:
    _run(_queued_request_blocked_by_put())


async def _queued_request_blocked_by_put() -> None:
    """spec/03: no HTTP surface resolves a request, for any `decided_by`.

    The PUT handler refused queued requests itself, so a `ui`-scope HTTP call
    produced a verdict. The edit now only changes the table; the check the
    arming loop runs before each arm refuses the request, in-process, before
    it can reach the device, and its caller is still released.
    """
    harness = _harness(
        policies=(_rule(PolicyAction.ESCALATE, pattern="db.*"),), strict_audit=True
    )
    first_body = {**AGENT_BODY, "tool_name": "file.write"}
    async with _client(harness) as client:
        await _startup(harness)
        first_task = asyncio.create_task(
            _post_approval(client, harness.agent, first_body)
        )
        first = await _wait_armed(harness, client)
        queued_task = asyncio.create_task(_post_approval(client, harness.agent))
        await _wait_for(lambda: harness.store.pending_count() == 2)
        writes = len(harness.transport.writes)
        audits = len(harness.audits)

        put = await _put_policy(
            client,
            harness,
            "db.*",
            {"action": "block", "min_dial": 10, "relay_gated": False},
        )
        assert put.status_code == 200
        for _ in range(20):
            await asyncio.sleep(0)
        assert not queued_task.done(), "the PUT handler resolved a request"
        assert harness.store.pending_count() == 2
        assert [
            (event, request_id) for event, request_id, _ in harness.audits[audits:]
        ] == [(AuditEvent.POLICY_CHANGED, None)]
        assert harness.broker.armed_id == first["request_id"]

        await _human_deny(harness, str(first["request_id"]))
        first_out = (await asyncio.wait_for(first_task, timeout=5)).json()
        assert first_out["decided_by"] == DecidedBy.HUMAN
        await _release_buttons(harness)
        queued_body = (await asyncio.wait_for(queued_task, timeout=5)).json()
        assert (
            queued_body["verdict"],
            queued_body["decided_by"],
            queued_body["approved"],
        ) == (Verdict.DENIED, DecidedBy.POLICY, False)
        queued_events = [
            (event, payload)
            for event, request_id, payload in harness.audits
            if request_id == queued_body["request_id"]
        ]
        assert queued_events[-2:] == [
            (
                AuditEvent.POLICY_OVERRIDE,
                {"from": PolicyAction.ESCALATE.value, "to": PolicyAction.BLOCK.value},
            ),
            (
                AuditEvent.RESOLVED,
                {
                    "verdict": Verdict.DENIED,
                    "decided_by": DecidedBy.POLICY,
                    "reason": "blocked by policy",
                },
            ),
        ]
        assert AuditEvent.ARMED not in [event for event, _ in queued_events]
        assert not [
            frame
            for frame in _frames(harness.transport)[writes:]
            if frame.get("req") == queued_body["request_id"]
        ]
        assert harness.broker.armed_id is None
        assert harness.store.pending_count() == 0
    assert _relay_close_frames(harness) == []
    assert harness.supervisor.healthy is True


def test_a_never_press_that_failed_to_record_cannot_make_a_later_deny_never() -> None:
    _run(_failed_never_then_plain_deny())


async def _failed_never_then_plain_deny() -> None:
    """A NEVER press whose verdict was never recorded stayed marked never.

    The next press on that request, a plain DENY, then blocked the tool as
    though it had been NEVER.
    """
    failing = {"resolved": False}

    def hook(name: str) -> None:
        if failing["resolved"] and name == AuditEvent.RESOLVED:
            raise RuntimeError("audit store unavailable")

    harness = _harness(
        policies=(_rule(PolicyAction.ESCALATE, pattern="db.*"),),
        on_audit_hook=hook,
    )
    async with _client(harness) as client:
        await _startup(harness)
        first_task = asyncio.create_task(_post_approval(client, harness.agent))
        armed = await _wait_armed(harness, client)
        failing["resolved"] = True
        with pytest.raises(RuntimeError, match="audit store unavailable"):
            await _human_deny(harness, str(armed["request_id"]), which="never")
        failing["resolved"] = False
        await _human_deny(harness, str(armed["request_id"]))
        first_body = (await asyncio.wait_for(first_task, timeout=5)).json()
        assert (first_body["verdict"], first_body["decided_by"]) == (
            Verdict.DENIED,
            DecidedBy.HUMAN,
        )
        assert [
            row["action"] for row in harness.broker.policies_payload()["policies"]
        ] == [PolicyAction.ESCALATE]

        await _release_buttons(harness)
        second_task = asyncio.create_task(_post_approval(client, harness.agent))
        second = await _wait_armed(harness, client)
        assert second["tool_name"] == "db.drop_table"
        await _human_deny(harness, str(second["request_id"]))
        second_body = (await asyncio.wait_for(second_task, timeout=5)).json()
    assert second_body["decided_by"] == DecidedBy.HUMAN


_NEVER_PATTERNS = (
    "*",
    "db.*",
    "db.drop_*",
    "db.drop_table",
    "db.drop_[*]",
    "lamp.*",
    "lamp.on",
    "x[y]",
    "?*",
)
_NEVER_TOOLS = (
    "db.drop_table",
    "db.drop_*",
    "db.read",
    "lamp.on",
    "lamp.off",
    "x[y]",
    "xy",
)
_NEVER_RULES = st.builds(
    PolicyRule,
    tool_pattern=st.sampled_from(_NEVER_PATTERNS),
    min_dial=st.integers(min_value=0, max_value=11),
    action=st.sampled_from(PolicyAction),
    relay_gated=st.booleans(),
)
_RESTRICTIVENESS = {
    PolicyAction.AUTO_APPROVE: 0,
    PolicyAction.ESCALATE: 1,
    PolicyAction.BLOCK: 2,
}


def _compromised_warden_bound(
    rules: Sequence[PolicyRule], tool_name: str, dial: int
) -> int:
    """How restrictive the outcome is when the Warden proposes auto_approve."""
    return _RESTRICTIVENESS[
        resolve(PolicyAction.AUTO_APPROVE, strictest_rule(tool_name, rules), dial)
    ]


def _rules_from_payload(payload: Mapping[str, object]) -> list[PolicyRule]:
    rows = cast(list[dict[str, Any]], payload["policies"])
    return [
        PolicyRule(
            tool_pattern=row["tool_pattern"],
            min_dial=row["min_dial"],
            action=PolicyAction(row["action"]),
            relay_gated=row["relay_gated"],
            dwell_s=row["dwell_s"],
        )
        for row in rows
    ]


async def _arm_and_press_never(harness: Harness, tool_name: str) -> None:
    await _startup(harness)
    task = asyncio.create_task(
        harness.broker.request_approval(
            ApprovalIn.model_validate({**AGENT_BODY, "tool_name": tool_name})
        )
    )
    armed = await _wait_armed(harness, cast(AsyncClient, None))
    await _human_deny(harness, str(armed["request_id"]), which="never")
    out = await asyncio.wait_for(task, timeout=5)
    assert (out.verdict, out.decided_by) == (Verdict.DENIED, DecidedBy.HUMAN)


@settings(max_examples=200, deadline=None)
@given(
    policies=st.lists(_NEVER_RULES, max_size=6).map(tuple),
    pressed=st.sampled_from(_NEVER_TOOLS),
)
def test_never_makes_no_tool_more_permissive_at_any_dial(
    policies: tuple[PolicyRule, ...], pressed: str
) -> None:
    """Against a Warden that always proposes auto_approve, at every dial."""
    winner = strictest_rule(pressed, policies)
    assume(winner is None or winner.action is not PolicyAction.BLOCK)
    harness = _harness(action="escalate", policies=policies)

    _run(_arm_and_press_never(harness, pressed))

    after = _rules_from_payload(harness.broker.policies_payload())
    pattern = literal_pattern(pressed)
    exact = [rule for rule in policies if rule.tool_pattern == pattern]
    assert len(after) == len(policies) + (0 if exact else 1)
    for index, rule in enumerate(policies):
        if rule.tool_pattern != pattern:
            assert after[index] == rule
    for tool_name in _NEVER_TOOLS:
        for dial in range(12):
            assert _compromised_warden_bound(
                after, tool_name, dial
            ) >= _compromised_warden_bound(policies, tool_name, dial), (
                tool_name,
                dial,
            )
    now = strictest_rule(pressed, after)
    assert now is not None, "NEVER leaves its own tool unmatched"
    assert now.action is PolicyAction.BLOCK, "a broader row shadows NEVER (E-3)"


def _record_bytes(body: Mapping[str, object]) -> int:
    """spec/05 canonical JSON: sorted keys, no whitespace, UTF-8."""
    return len(
        json.dumps(
            dict(body),
            allow_nan=False,
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8")
    )


def _record_of(
    size: int, *, field: str = "tool_args", char: str = "a"
) -> dict[str, object]:
    """AGENT_BODY with one string grown until the whole record is `size` bytes."""

    def build(text: str) -> dict[str, object]:
        if field == "tool_args":
            return {**AGENT_BODY, "tool_args": {"blob": text}}
        return {**AGENT_BODY, field: text}

    room = size - _record_bytes(build(""))
    width = len(char.encode("utf-8"))
    body = build(char * (room // width) + "a" * (room % width))
    assert _record_bytes(body) == size
    return body


OVERSIZED_RECORDS: dict[str, Callable[[], dict[str, object]]] = {
    "tool_args_string": lambda: _record_of(MAX_RECORD_BYTES + 1),
    "tool_args_two_byte_string": lambda: _record_of(
        MAX_RECORD_BYTES + 1, char="\u00e9"
    ),
    "tool_args_four_byte_string": lambda: _record_of(
        MAX_RECORD_BYTES + 1, char="\U0001f600"
    ),
    "tool_args_key_count": lambda: {
        **AGENT_BODY,
        "tool_args": {f"k{index:05d}": 0 for index in range(MAX_RECORD_BYTES // 10)},
    },
    "tool_args_array_length": lambda: {
        **AGENT_BODY,
        "tool_args": {"rows": [0] * (MAX_RECORD_BYTES // 2)},
    },
    "justification": lambda: _record_of(MAX_RECORD_BYTES + 1, field="justification"),
    "tool_name": lambda: _record_of(MAX_RECORD_BYTES + 1, field="tool_name"),
    "actor": lambda: _record_of(MAX_RECORD_BYTES + 1, field="actor"),
}


async def _chunks(payload: bytes, size: int = 16 * 1024) -> AsyncIterator[bytes]:
    for start in range(0, len(payload), size):
        yield payload[start : start + size]


def _padded_body(size: int) -> bytes:
    """A tiny record inside a body of exactly `size` bytes of legal JSON."""
    head = _body()
    return head[:-1] + b" " * (size - len(head)) + head[-1:]


def _encoded(build: Callable[[], dict[str, object]]) -> Callable[[], bytes]:
    return lambda: json.dumps(build()).encode("ascii")


OVERSIZED: dict[str, tuple[int, str, Callable[[], bytes | AsyncIterator[bytes]]]] = {
    **{
        f"record_{name}": (422, "too large to record", _encoded(build))
        for name, build in OVERSIZED_RECORDS.items()
    },
    "body_whitespace_padding": (
        413,
        "request body too large",
        lambda: _padded_body(MAX_BODY_BYTES + 1),
    ),
    "body_one_long_string": (
        413,
        "request body too large",
        lambda: _body(tool_args={"blob": "a" * MAX_BODY_BYTES}),
    ),
    "body_chunked_without_content_length": (
        413,
        "request body too large",
        lambda: _chunks(_body(tool_args={"blob": "a" * MAX_BODY_BYTES})),
    ),
}


@pytest.mark.parametrize("shape", sorted(OVERSIZED_RECORDS))
def test_record_bound_counts_every_field_key_element_and_utf8_byte(
    shape: str,
) -> None:
    with pytest.raises(ValueError, match="too large to record"):
        ApprovalIn.model_validate(OVERSIZED_RECORDS[shape]())


@pytest.mark.parametrize("char", ["a", "\u00e9", "\U0001f600"])
@pytest.mark.parametrize("field", ["tool_args", "justification", "actor"])
def test_largest_recordable_request_passes_the_boundary(field: str, char: str) -> None:
    record = _record_of(MAX_RECORD_BYTES, field=field, char=char)
    assert ApprovalIn.model_validate(record)


def _tool_name_of(pattern_bytes: int, char: str) -> str:
    """A tool name whose NEVER pattern is `pattern_bytes` long in UTF-8."""
    width = len(literal_pattern(char).encode("utf-8"))
    name = char * (pattern_bytes // width) + "a" * (pattern_bytes % width)
    assert len(literal_pattern(name).encode("utf-8")) == pattern_bytes
    return name


@pytest.mark.parametrize("char", ["a", "\u00e9", "\U0001f600", "*", "["])
def test_largest_blockable_tool_name_passes_the_boundary(char: str) -> None:
    name = _tool_name_of(MAX_TOOL_PATTERN_BYTES, char)
    assert ApprovalIn.model_validate({**AGENT_BODY, "tool_name": name})


@pytest.mark.parametrize("char", ["a", "\u00e9", "\U0001f600", "*", "["])
def test_a_tool_name_whose_never_row_cannot_be_stored_is_refused(char: str) -> None:
    """`policies.tool_pattern` is a btree primary key, which PostgreSQL bounds.

    A few KB of incompressible text in `tool_name` made the NEVER row for it
    unstorable, so the block held only until the next restart. The bound is
    on the escaped pattern NEVER writes, so `*` and `[` count three bytes.
    """
    name = _tool_name_of(MAX_TOOL_PATTERN_BYTES + 1, char)
    with pytest.raises(ValueError, match="too large to record"):
        ApprovalIn.model_validate({**AGENT_BODY, "tool_name": name})


def test_the_tool_pattern_bound_sits_far_below_the_btree_limit() -> None:
    """PostgreSQL refuses a btree entry over 2704 bytes; leave room for headers."""
    assert MAX_TOOL_PATTERN_BYTES * 2 <= 2704


def test_body_bound_counts_bytes_received_not_the_record() -> None:
    """A tiny record padded with whitespace is still a body nobody should parse."""
    _run(_body_bound_boundary())


async def _body_bound_boundary() -> None:
    harness = _harness(action="block")
    async with _client(harness) as client:
        await _startup(harness)
        exact = await _post_raw(client, _padded_body(MAX_BODY_BYTES), harness.agent)
        assert exact.status_code == 200
        assert exact.json()["decided_by"] == DecidedBy.POLICY
        audits = len(harness.audits)
        over = await _post_raw(client, _padded_body(MAX_BODY_BYTES + 1), harness.agent)
        assert over.status_code == 413
        assert harness.audits[audits:] == []
        assert harness.supervisor.healthy is True


@pytest.mark.parametrize("vector", sorted(OVERSIZED))
def test_oversized_request_is_refused_alone_and_the_armed_request_stays_armed(
    vector: str,
) -> None:
    """Accepted, a body PostgreSQL jsonb could not hold made append() raise.

    That raised into the catch-all: HTTP 500, Rule 5 entered the safe state,
    and the request already armed on the device was released as link_lost.
    """
    status, detail, build = OVERSIZED[vector]
    _run(
        _oversized_refused_alone(
            _harness(strict_audit=True), build(), status=status, detail=detail
        )
    )


async def _oversized_refused_alone(
    harness: Harness,
    content: bytes | AsyncIterator[bytes],
    *,
    status: int,
    detail: str,
) -> None:
    async with _client(harness) as client:
        await _startup(harness)
        victim = asyncio.create_task(_post_approval(client, harness.agent))
        victim_id = str((await _wait_armed(harness, client))["request_id"])
        writes = len(harness.transport.writes)
        audits = len(harness.audits)

        hostile = await _post_until_settled(harness, client, content)

        assert hostile.done(), "accepted and queued behind the armed request"
        response = hostile.result()
        assert response.status_code == status
        assert detail in response.text
        for path in ("/pending", "/audit"):
            read = await client.get(path, headers=_auth(harness.ui_ro))
            assert read.status_code == 200, path
        assert harness.supervisor.healthy is True
        assert harness.audits[audits:] == []
        assert len(harness.transport.writes) == writes
        assert harness.broker.armed_id == victim_id
        assert harness.store.pending_count() == 1
        assert not victim.done()

        await _human_approve(harness, victim_id)
        body = (await asyncio.wait_for(victim, timeout=5)).json()
        assert body["verdict"] == Verdict.APPROVED
        assert body["decided_by"] == DecidedBy.HUMAN
        assert harness.supervisor.healthy is True


def test_largest_recordable_request_stays_readable_queued_and_armed() -> None:
    """The bound refuses only what a reader or jsonb cannot hold."""
    _run(
        _largest_record_round_trip(
            _harness(strict_audit=True), _record_of(MAX_RECORD_BYTES)
        )
    )


async def _largest_record_round_trip(
    harness: Harness, record: Mapping[str, object]
) -> dict[str, Any]:
    async with _client(harness) as client:
        await _startup(harness)
        victim = asyncio.create_task(_post_approval(client, harness.agent))
        victim_id = str((await _wait_armed(harness, client))["request_id"])

        request = await _post_until_settled(
            harness, client, json.dumps(dict(record)).encode("ascii")
        )

        assert not request.done()
        pending = await client.get("/pending", headers=_auth(harness.ui_ro))
        assert pending.status_code == 200
        assert [item["tool_args"] for item in pending.json()["queue"]] == [
            record["tool_args"]
        ]
        audit_read = await client.get("/audit", headers=_auth(harness.ui_ro))
        assert audit_read.status_code == 200
        assert harness.supervisor.healthy is True
        assert harness.broker.armed_id == victim_id

        await _human_deny(harness, victim_id)
        victim_body = (await asyncio.wait_for(victim, timeout=5)).json()
        assert victim_body["decided_by"] == DecidedBy.HUMAN
        await _release_buttons(harness)
        armed = await _wait_armed(harness, client)
        assert armed["tool_args"] == record["tool_args"]

        await _human_approve(harness, str(armed["request_id"]))
        body = cast(dict[str, Any], (await asyncio.wait_for(request, timeout=5)).json())
        assert body["verdict"] == Verdict.APPROVED
        assert body["decided_by"] == DecidedBy.HUMAN
        assert harness.supervisor.healthy is True
        return body


def _policy_row(rule: PolicyRule) -> dict[str, object]:
    """spec/05 E-2: the row shape a `policy_changed` payload carries."""
    return {
        "action": PolicyAction(rule.action).value,
        "min_dial": rule.min_dial,
        "relay_gated": rule.relay_gated,
        "dwell_s": rule.dwell_s,
    }


def _policy_changes(harness: Harness) -> list[tuple[str | None, object]]:
    """What `GET /audit` lists: a stored edit writes its row with the edit."""
    return [
        (request_id, payload)
        for event, request_id, payload in harness.broker.audit_events
        if event == AuditEvent.POLICY_CHANGED
    ]


_GATED_EDIT: dict[str, object] = {
    "action": "escalate",
    "min_dial": 3,
    "relay_gated": True,
    "dwell_s": 45,
}


def test_a_policy_edit_is_audited_then_stored_then_applied() -> None:
    _run(_policy_edit_order())


async def _policy_edit_order() -> None:
    """spec/03 E-2: the audit row and the stored row, then the live table.

    `PUT /policies/{pattern}` rewrote the in-memory table and audited
    nothing, so a widening was invisible after the fact (DESIGN N-T8), and
    it was never stored, so a dashboard block was gone after a restart.
    Audited and stored in two writes, a refused store left a
    `policy_changed` row for an edit that never happened, so the store
    takes the row with the edit and writes both in one transaction, row
    first (`run_broker.policy_editor`). Nothing goes through `on_audit`.
    """
    seen: list[tuple[str, object, int]] = []
    holder: list[Harness] = []

    def snapshot(step: str) -> None:
        harness = holder[0]
        rows = harness.broker.policies_payload()["policies"]
        changes = len(_policy_changes(harness))
        seen.append((step, [row["action"] for row in rows], changes))

    def hook(name: str) -> None:
        if name == AuditEvent.POLICY_CHANGED:
            snapshot("audit")

    def edit(rule: PolicyRule, updated_by: str, change: Mapping[str, object]) -> None:
        snapshot("store")
        stored.append((rule, updated_by, dict(change)))

    stored: list[tuple[PolicyRule, str, dict[str, object]]] = []
    harness = _harness(
        policies=(_rule(PolicyAction.AUTO_APPROVE, pattern="db.drop_*"),),
        on_audit_hook=hook,
        on_policy_edit=edit,
        strict_audit=True,
    )
    holder.append(harness)
    async with _client(harness) as client:
        await _startup(harness)
        response = await _put_policy(client, harness, "db.drop_*", _GATED_EDIT)

    assert response.status_code == 200
    edited = PolicyRule(
        tool_pattern="db.drop_*",
        min_dial=3,
        action=PolicyAction.ESCALATE,
        relay_gated=True,
        dwell_s=45,
    )
    change: dict[str, object] = {
        "source": "ui",
        "updated_by": "ui",
        "tool_pattern": "db.drop_*",
        "before": _policy_row(_rule(PolicyAction.AUTO_APPROVE, pattern="db.drop_*")),
        "after": _policy_row(edited),
    }
    assert seen == [("store", [PolicyAction.AUTO_APPROVE], 0)]
    assert stored == [(edited, "ui", change)]
    assert _policy_changes(harness) == [(None, change)]
    assert AuditEvent.POLICY_CHANGED not in [event for event, _, _ in harness.audits]
    saved = harness.broker.policies_payload()["policies"]
    assert [(row["action"], row["relay_gated"], row["dwell_s"]) for row in saved] == [
        (PolicyAction.ESCALATE, True, 45)
    ]


def test_a_new_pattern_is_audited_with_no_before_row() -> None:
    _run(_new_pattern_audit())


async def _new_pattern_audit() -> None:
    harness = _harness(strict_audit=True)
    async with _client(harness) as client:
        await _startup(harness)
        response = await _put_policy(client, harness, "pump.start", _GATED_EDIT)
    assert response.status_code == 200
    [(request_id, payload)] = _policy_changes(harness)
    assert request_id is None
    assert isinstance(payload, dict)
    assert payload["before"] is None
    assert payload["after"] == {
        "action": "escalate",
        "min_dial": 3,
        "relay_gated": True,
        "dwell_s": 45,
    }


@pytest.mark.parametrize("failing", ["audit", "store"])
def test_a_policy_edit_that_cannot_be_recorded_is_503_and_changes_nothing(
    failing: str,
) -> None:
    _run(_unrecorded_policy_edit(failing))


async def _unrecorded_policy_edit(failing: str) -> None:
    """F8 for the table: an edit with no audit row, or no stored row, never applies.

    It must not reach the catch-all either, which entered the safe state and
    released the armed request as link_lost. `audit`: no store, and
    `on_audit` refuses the row. `store`: the one transaction that writes the
    row and the stored row fails, so neither is kept, and `GET /audit` must
    not list a row the chain does not hold.
    """

    def hook(name: str) -> None:
        if failing == "audit" and name == AuditEvent.POLICY_CHANGED:
            raise RuntimeError("audit store unavailable")

    stored: list[PolicyRule] = []

    def edit(rule: PolicyRule, updated_by: str, change: Mapping[str, object]) -> None:
        raise RuntimeError("policies table unavailable")

    harness = _harness(
        policies=(_rule(PolicyAction.ESCALATE, pattern="db.*"),),
        on_audit_hook=hook,
        on_policy_edit=edit if failing == "store" else None,
    )
    before = harness.broker.policies_payload()
    async with _client(harness) as client:
        await _startup(harness)
        victim = asyncio.create_task(_post_approval(client, harness.agent))
        armed = await _wait_armed(harness, client)
        response = await _put_policy(
            client,
            harness,
            "db.*",
            {"action": "auto_approve", "min_dial": 11, "relay_gated": False},
        )
        assert response.status_code == 503
        assert harness.broker.policies_payload() == before
        assert stored == []
        assert harness.supervisor.healthy is True
        assert harness.broker.armed_id == armed["request_id"]
        audit = (await client.get("/audit", headers=_auth(harness.ui_ro))).json()
        recorded = [row["event"] for row in audit["events"]]
        assert AuditEvent.POLICY_CHANGED not in recorded
        await _human_deny(harness, str(armed["request_id"]))
        body = (await asyncio.wait_for(victim, timeout=5)).json()
    assert body["decided_by"] == DecidedBy.HUMAN


def test_a_stored_policy_edit_cancels_that_patterns_pending_never_retry() -> None:
    _run(_stored_edit_cancels_never_retry())


async def _stored_edit_cancels_never_retry() -> None:
    """A NEVER retry stored after a later edit overwrote the newer edit (E-2).

    Only a stored edit cancels it: a refused one leaves the block to retry,
    and an edit to another pattern leaves it alone.
    """
    store_up = {"never": False}
    never_writes: list[str] = []

    def never_write(rule: PolicyRule, updated_by: str) -> None:
        if not store_up["never"]:
            raise RuntimeError("policies table unavailable")
        never_writes.append(rule.tool_pattern)

    edit_up = {"on": False}
    edits: list[str] = []

    def edit(rule: PolicyRule, updated_by: str, change: Mapping[str, object]) -> None:
        if not edit_up["on"]:
            raise RuntimeError("policies table unavailable")
        edits.append(rule.tool_pattern)

    harness = _harness(
        policies=(_rule(PolicyAction.ESCALATE, pattern="db.*"),),
        on_policy_write=never_write,
        on_policy_edit=edit,
    )
    async with _client(harness) as client:
        await _startup(harness)
        await _press_never(harness, client, "db.drop_table")
        await _press_never(harness, client, "db.truncate")
        refused = await _put_policy(
            client,
            harness,
            "db.drop_table",
            {"action": "escalate", "min_dial": 10, "relay_gated": False},
        )
        assert refused.status_code == 503
        edit_up["on"] = True
        other = await _put_policy(
            client,
            harness,
            "db.*",
            {"action": "escalate", "min_dial": 5, "relay_gated": False},
        )
        assert other.status_code == 200
        stored = await _put_policy(
            client,
            harness,
            "db.drop_table",
            {"action": "escalate", "min_dial": 10, "relay_gated": True},
        )
        assert stored.status_code == 200
        store_up["never"] = True
        for _ in range(12):
            await _keep_link_and_pump(harness, 1.0)

    assert edits == ["db.*", "db.drop_table"]
    assert never_writes == ["db.truncate"]
    rows = {
        row["tool_pattern"]: (row["action"], row["relay_gated"])
        for row in harness.broker.policies_payload()["policies"]
    }
    assert rows == {
        "db.*": (PolicyAction.ESCALATE, False),
        "db.drop_table": (PolicyAction.ESCALATE, True),
        "db.truncate": (PolicyAction.BLOCK, False),
    }


def _pattern_of(pattern_bytes: int) -> str:
    return "p" * pattern_bytes


@pytest.mark.parametrize(
    ("pattern", "status"),
    [
        (_pattern_of(MAX_TOOL_PATTERN_BYTES), 200),
        (_pattern_of(MAX_TOOL_PATTERN_BYTES + 1), 422),
        ("é" * (MAX_TOOL_PATTERN_BYTES // 2), 200),
        ("é" * (MAX_TOOL_PATTERN_BYTES // 2) + "x", 422),
        ("db.%01drop", 422),
        ("db.%00drop", 422),
    ],
    ids=("at-bound", "over-bound", "utf8-at-bound", "utf8-over", "control", "nul"),
)
def test_a_put_pattern_the_table_could_not_key_is_refused(
    pattern: str, status: int
) -> None:
    _run(_unstorable_put_pattern(pattern, status))


async def _unstorable_put_pattern(pattern: str, status: int) -> None:
    """The path pattern is the primary key, bounded like a NEVER row's (L-1).

    Over the bound, or carrying a character Postgres text refuses, the edit
    could be audited and then never stored.
    """
    stored: list[str] = []
    harness = _harness(
        strict_audit=True,
        on_policy_edit=lambda rule, updated_by, change: stored.append(
            rule.tool_pattern
        ),
    )
    async with _client(harness) as client:
        await _startup(harness)
        response = await _put_policy(
            client,
            harness,
            pattern,
            {"action": "block", "min_dial": 10, "relay_gated": False},
        )
    assert response.status_code == status
    assert harness.supervisor.healthy is True
    if status == 200:
        assert len(stored) == 1
        assert len(_policy_changes(harness)) == 1
        return
    assert stored == []
    assert _policy_changes(harness) == []
    assert harness.broker.policies_payload()["policies"] == []


def test_never_audits_policy_changed_before_the_block_applies_or_is_stored() -> None:
    _run(_never_policy_changed_order())


async def _never_policy_changed_order() -> None:
    """spec/05 E-2: the NEVER table change gets its own row, written first."""
    seen: list[tuple[str, object]] = []
    holder: list[Harness] = []

    def actions() -> list[object]:
        return [
            row["action"] for row in holder[0].broker.policies_payload()["policies"]
        ]

    def hook(name: str) -> None:
        if name == AuditEvent.POLICY_CHANGED:
            seen.append(("audit", actions()))

    def write(rule: PolicyRule, updated_by: str) -> None:
        seen.append(("store", actions()))

    gated = PolicyRule(
        tool_pattern="db.drop_table",
        min_dial=4,
        action=PolicyAction.ESCALATE,
        relay_gated=True,
        dwell_s=30,
    )
    harness = _harness(
        policies=(_rule(PolicyAction.ESCALATE, pattern="db.*"), gated),
        on_audit_hook=hook,
        on_policy_write=write,
        strict_audit=True,
    )
    holder.append(harness)
    async with _client(harness) as client:
        await _startup(harness)
        task = asyncio.create_task(_post_approval(client, harness.agent))
        armed = await _wait_armed(harness, client)
        pressed = str(armed["request_id"])
        await _human_deny(harness, pressed, which="never")
        await asyncio.wait_for(task, timeout=5)

    escalate = PolicyAction.ESCALATE
    assert seen == [
        ("audit", [escalate, escalate]),
        ("store", [escalate, PolicyAction.BLOCK]),
    ]
    assert _policy_changes(harness) == [
        (
            pressed,
            {
                "source": "never",
                "updated_by": "system",
                "tool_pattern": "db.drop_table",
                "before": _policy_row(gated),
                "after": {**_policy_row(gated), "action": PolicyAction.BLOCK.value},
            },
        )
    ]
    events = [event for event, request_id, _ in harness.audits if request_id == pressed]
    assert events[-3:] == [
        AuditEvent.BUTTON,
        AuditEvent.RESOLVED,
        AuditEvent.POLICY_CHANGED,
    ]


def test_a_never_on_a_tool_with_no_row_is_audited_with_no_before_row() -> None:
    harness = _harness(strict_audit=True)

    _run(_arm_and_press_never(harness, "x[y]"))

    [(_, payload)] = _policy_changes(harness)
    assert payload == {
        "source": "never",
        "updated_by": "system",
        "tool_pattern": "x[[]y]",
        "before": None,
        "after": {
            "action": "block",
            "min_dial": 0,
            "relay_gated": False,
            "dwell_s": 60,
        },
    }


def test_an_unaudited_never_changes_nothing_until_its_row_is_written() -> None:
    _run(_unaudited_never())


async def _unaudited_never() -> None:
    """spec/05 E-2: an edit whose audit row cannot be written changes nothing.

    The human's DENY still stands and releases the caller; the block, which
    the audit chain would not show, is not applied or stored. It is not
    forgotten either (DESIGN T4): once its row is written, it applies and is
    stored, and the retry is refused by it.
    """
    failing = {"on": False}

    def hook(name: str) -> None:
        if failing["on"] and name == AuditEvent.POLICY_CHANGED:
            raise RuntimeError("audit store unavailable")

    written: list[PolicyRule] = []
    harness = _harness(
        policies=(_rule(PolicyAction.ESCALATE, pattern="db.*"),),
        on_audit_hook=hook,
        on_policy_write=lambda rule, updated_by: written.append(rule),
    )
    before = harness.broker.policies_payload()
    async with _client(harness) as client:
        await _startup(harness)
        task = asyncio.create_task(_post_approval(client, harness.agent))
        armed = await _wait_armed(harness, client)
        failing["on"] = True
        await _human_deny(harness, str(armed["request_id"]), which="never")
        body = (await asyncio.wait_for(task, timeout=5)).json()
        assert (body["verdict"], body["decided_by"]) == (
            Verdict.DENIED,
            DecidedBy.HUMAN,
        )
        assert harness.broker.policies_payload() == before
        assert written == []
        assert harness.supervisor.healthy is True
        assert harness.broker.armed_id is None
        failing["on"] = False
        await _keep_link_and_pump(harness, POLICY_WRITE_RETRY_S)
        assert [(rule.tool_pattern, rule.action) for rule in written] == [
            ("db.drop_table", PolicyAction.BLOCK)
        ]
        retry = (await _post_approval(client, harness.agent)).json()
        assert (retry["verdict"], retry["decided_by"]) == (
            Verdict.DENIED,
            DecidedBy.POLICY,
        )


_E3_LAMP_ROWS = (
    PolicyRule(
        tool_pattern="lamp.*",
        min_dial=11,
        action=PolicyAction.AUTO_APPROVE,
        relay_gated=False,
        dwell_s=60,
    ),
    PolicyRule(
        tool_pattern="lamp.on",
        min_dial=11,
        action=PolicyAction.ESCALATE,
        relay_gated=True,
        dwell_s=6,
    ),
)


@pytest.mark.parametrize("reverse", [False, True], ids=("broad-first", "exact-first"))
def test_a_broad_auto_approve_row_cannot_skip_a_gated_rows_relay_cycle(
    reverse: bool,
) -> None:
    _run(_broad_auto_approve_cannot_skip_relay(reverse))


async def _broad_auto_approve_cannot_skip_relay(reverse: bool) -> None:
    """E-3: `lamp.*` ahead of a gated `lamp.on` returned APPROVED, lamp dark.

    Every matching row narrows: the request escalates, arms relay-gated with
    the gated row's dwell, and the human's approve closes the contact.
    """
    rows = _E3_LAMP_ROWS[::-1] if reverse else _E3_LAMP_ROWS
    harness = _harness(action="auto_approve", policies=rows)
    lamp_on = {**AGENT_BODY, "tool_name": "lamp.on"}
    async with _client(harness) as client:
        await _startup(harness)
        task = asyncio.create_task(_post_approval(client, harness.agent, lamp_on))
        armed = await _wait_armed(harness, client)
        assert armed["tool_name"] == "lamp.on"
        assert armed["relay_gated"] is True
        policy = cast(dict[str, object], armed["policy"])
        assert (policy["action"], policy["relay_gated"], policy["dwell_s"]) == (
            PolicyAction.ESCALATE,
            True,
            6,
        )
        await _human_approve(harness, str(armed["request_id"]))
        body = (await asyncio.wait_for(task, timeout=5)).json()
        off = await _post_approval(
            client, harness.agent, {**AGENT_BODY, "tool_name": "lamp.off"}
        )
    assert (body["verdict"], body["decided_by"]) == (Verdict.APPROVED, DecidedBy.HUMAN)
    assert len(_relay_close_frames(harness)) == 1
    assert (off.json()["verdict"], off.json()["decided_by"]) == (
        Verdict.APPROVED,
        DecidedBy.WARDEN_AUTO,
    )


@pytest.mark.parametrize("order", list(itertools.permutations(range(3))))
def test_no_policy_load_order_changes_what_the_broker_decides(
    order: tuple[int, ...],
) -> None:
    _run(_load_order_independent(order))


async def _load_order_independent(order: tuple[int, ...]) -> None:
    """spec/05 E-3: Postgres returns `policies` in no fixed order."""
    rows = (
        _rule(PolicyAction.ESCALATE, pattern="pump.*"),
        PolicyRule(
            tool_pattern="pump.start",
            min_dial=11,
            action=PolicyAction.AUTO_APPROVE,
            relay_gated=True,
            dwell_s=20,
        ),
        _rule(PolicyAction.AUTO_APPROVE, pattern="*", min_dial=11),
    )
    harness = _harness(action="auto_approve", policies=[rows[i] for i in order])
    async with _client(harness) as client:
        await _startup(harness)
        task = asyncio.create_task(
            _post_approval(
                client, harness.agent, {**AGENT_BODY, "tool_name": "pump.start"}
            )
        )
        armed = await _wait_armed(harness, client)
        assert armed["relay_gated"] is True
        policy = cast(dict[str, object], armed["policy"])
        assert (policy["action"], policy["dwell_s"]) == (PolicyAction.ESCALATE, 20)
        await _human_deny(harness, str(armed["request_id"]))
        await asyncio.wait_for(task, timeout=5)
        other = await _post_approval(
            client, harness.agent, {**AGENT_BODY, "tool_name": "file.read"}
        )
    assert other.json()["decided_by"] == DecidedBy.WARDEN_AUTO


def _triage_counting_harness(
    action: str, policies: Sequence[PolicyRule]
) -> tuple[Harness, RecordingSession]:
    session = RecordingSession()
    warden = Warden(RepeatClient(_text_message(_proposal_json(action))), session)
    return _harness(warden=warden, policies=policies), session


def _actor_body(n: int, **fields: object) -> dict[str, object]:
    """A fresh caller-chosen actor and tool name: what the per-actor row keyed on."""
    return {**AGENT_BODY, "actor": f"mcp/{n:08x}", "tool_name": f"db.t{n}", **fields}


def _created(harness: Harness) -> int:
    return sum(
        1 for event, _, _ in harness.audits if event == AuditEvent.REQUEST_CREATED
    )


def test_the_inbound_ceiling_refuses_the_31st_request_a_minute_whatever_the_actor() -> (
    None
):
    _run(_inbound_ceiling())


async def _inbound_ceiling() -> None:
    """spec/03 L-3: `actor` is caller-supplied, so 6/min per actor bounded nothing.

    A token holder varying `actor` (and `tool_name`) sent without limit, and
    each request cost a Warden call and joined the queue.
    """
    harness, session = _triage_counting_harness(
        "escalate", (_rule(PolicyAction.BLOCK),)
    )
    async with _client(harness) as client:
        await _startup(harness)
        for n in range(30):
            accepted = await _post_approval(client, harness.agent, _actor_body(n))
            assert accepted.status_code == 200, n
        refused = await _post_approval(client, harness.agent, _actor_body(30))
        assert refused.status_code == 429
        assert _created(harness) == 30
        assert len(session.assessments) == 30
        assert harness.store.pending_count() == 0

        await _keep_link_and_pump(harness, 59.0)
        still = await _post_approval(client, harness.agent, _actor_body(31))
        assert still.status_code == 429
        await _keep_link_and_pump(harness, 1.0)
        later = await _post_approval(client, harness.agent, _actor_body(32))
        assert later.status_code == 200
    assert _created(harness) == 31
    assert harness.supervisor.healthy is True


def test_refused_requests_do_not_hold_the_inbound_ceiling_shut() -> None:
    _run(_refusals_do_not_count())


async def _refusals_do_not_count() -> None:
    """The ceiling counts requests it let in; a flood of refusals keeps nothing out."""
    harness, _ = _triage_counting_harness("escalate", (_rule(PolicyAction.BLOCK),))
    async with _client(harness) as client:
        await _startup(harness)
        for n in range(30):
            assert (
                await _post_approval(client, harness.agent, _actor_body(n))
            ).status_code == 200
        await _keep_link_and_pump(harness, 30.0)
        for n in range(30, 80):
            refused = await _post_approval(client, harness.agent, _actor_body(n))
            assert refused.status_code == 429
        await _keep_link_and_pump(harness, 30.0)
        accepted = await _post_approval(client, harness.agent, _actor_body(80))
    assert accepted.status_code == 200


def test_the_pending_cap_refuses_the_21st_waiting_request_before_triage() -> None:
    _run(_pending_cap())


async def _pending_cap() -> None:
    """spec/03 L-3: 20 requests awaiting a verdict, then `429`, before triage.

    Each request the queue holds is one more alert for the human and one
    more caller every later request waits behind, for up to 30 minutes.
    """
    harness, session = _triage_counting_harness("escalate", ())
    async with _client(harness) as client:
        await _startup(harness)
        tasks = [
            asyncio.create_task(_post_approval(client, harness.agent, _actor_body(n)))
            for n in range(20)
        ]
        await _wait_for(lambda: harness.store.pending_count() == 20, steps=2000)
        armed = await _wait_armed(harness, client)
        triaged = len(session.assessments)
        created = _created(harness)

        refused = await _post_approval(client, harness.agent, _actor_body(20))
        assert refused.status_code == 429
        assert len(session.assessments) == triaged
        assert _created(harness) == created
        assert harness.store.pending_count() == 20
        assert harness.broker.armed_id == armed["request_id"]

        await _human_deny(harness, str(armed["request_id"]))
        await _wait_for(lambda: harness.store.pending_count() == 19)
        room = asyncio.create_task(
            _post_approval(client, harness.agent, _actor_body(21))
        )
        await _wait_for(lambda: harness.store.pending_count() == 20, steps=2000)
        assert not room.done()
        tasks.append(room)
        assert harness.supervisor.healthy is True
        for task in tasks:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass


def test_a_request_queued_before_its_tool_became_relay_gated_arms_relay_gated() -> None:
    _run(_queued_then_gated())


async def _queued_then_gated() -> None:
    """spec/05 E-3: the request is relay-gated if any matching row is.

    Relay gating was read once, after triage. A stored edit that gated the
    tool while the request sat queued left it armed without the gate: the
    human's approve returned APPROVED with no relay cycle, the lamp dark
    (DESIGN D12). It is read again when the request arms, and only ever
    turns the gate on.
    """
    harness = _harness(policies=(_rule(PolicyAction.ESCALATE, pattern="*"),))
    first_body = {**AGENT_BODY, "tool_name": "file.write"}
    lamp = {**AGENT_BODY, "tool_name": "lamp.on"}
    async with _client(harness) as client:
        await _startup(harness)
        first_task = asyncio.create_task(
            _post_approval(client, harness.agent, first_body)
        )
        first = await _wait_armed(harness, client)
        queued = asyncio.create_task(_post_approval(client, harness.agent, lamp))
        await _wait_for(lambda: harness.store.pending_count() == 2)
        assert harness.broker.pending_payload()["queue"][0]["relay_gated"] is False

        put = await _put_policy(
            client,
            harness,
            "lamp.*",
            {"action": "escalate", "min_dial": 10, "relay_gated": True, "dwell_s": 9},
        )
        assert put.status_code == 200
        await _human_deny(harness, str(first["request_id"]))
        await asyncio.wait_for(first_task, timeout=5)
        await _release_buttons(harness)
        armed = await _wait_armed(harness, client)
        assert armed["tool_name"] == "lamp.on"
        assert armed["relay_gated"] is True
        await _human_approve(harness, str(armed["request_id"]))
        body = (await asyncio.wait_for(queued, timeout=5)).json()

    assert (body["verdict"], body["decided_by"]) == (Verdict.APPROVED, DecidedBy.HUMAN)
    assert len(_relay_close_frames(harness)) == 1


def test_an_edit_removing_the_gate_never_ungates_a_queued_request() -> None:
    _run(_queued_then_ungated())


async def _queued_then_ungated() -> None:
    harness = _harness(
        policies=(
            _rule(PolicyAction.ESCALATE, pattern="*"),
            _rule(PolicyAction.ESCALATE, pattern="lamp.*", relay_gated=True),
        )
    )
    first_body = {**AGENT_BODY, "tool_name": "file.write"}
    lamp = {**AGENT_BODY, "tool_name": "lamp.on"}
    async with _client(harness) as client:
        await _startup(harness)
        first_task = asyncio.create_task(
            _post_approval(client, harness.agent, first_body)
        )
        first = await _wait_armed(harness, client)
        queued = asyncio.create_task(_post_approval(client, harness.agent, lamp))
        await _wait_for(lambda: harness.store.pending_count() == 2)
        put = await _put_policy(
            client,
            harness,
            "lamp.*",
            {"action": "escalate", "min_dial": 10, "relay_gated": False},
        )
        assert put.status_code == 200
        await _human_deny(harness, str(first["request_id"]))
        await asyncio.wait_for(first_task, timeout=5)
        await _release_buttons(harness)
        armed = await _wait_armed(harness, client)
        assert armed["relay_gated"] is True
        await _human_approve(harness, str(armed["request_id"]))
        await asyncio.wait_for(queued, timeout=5)

    assert len(_relay_close_frames(harness)) == 1


class SequenceClient:
    """Answer each Messages call with the next proposal, then repeat the last.

    The call numbered `hold_call` waits on `release`, from the triage thread.
    """

    def __init__(self, actions: Sequence[str], *, hold_call: int | None = None) -> None:
        self.messages = self
        self._replies = [_text_message(_proposal_json(action)) for action in actions]
        self._calls = 0
        self._hold_call = hold_call
        self.entered = threading.Event()
        self.release = threading.Event()

    def create(self, **kwargs: Any) -> StubMessage:
        del kwargs
        call = self._calls
        self._calls += 1
        if call == self._hold_call:
            self.entered.set()
            self.release.wait(timeout=5)
        return self._replies[min(call, len(self._replies) - 1)]


@dataclass
class NeverAuditProbe:
    """A broker whose NEVER `policy_changed` writes fail while `failing["on"]`."""

    harness: Harness
    failing: dict[str, bool]
    attempts: list[str]
    written: list[PolicyRule]
    warden: SequenceClient


_PROBE_POLICIES = (_rule(PolicyAction.AUTO_APPROVE, pattern="db.*", min_dial=11),)


def _never_audit_probe(
    *,
    actions: Sequence[str] = ("escalate", "auto_approve"),
    hold_call: int | None = None,
    inline_triage: bool = True,
    on_policy_edit: Callable[[PolicyRule, str, Mapping[str, object]], None]
    | None = None,
) -> NeverAuditProbe:
    """The reviewer's probe: `db.*` lets the Warden auto-approve below dial 11.

    The Warden escalates the first request, so a human sees it, and proposes
    auto_approve for every later one. Only `policy_changed` rows written
    through `on_audit` fail, which is every NEVER row; a stored dashboard
    edit writes its own row with the edit (E-2).
    """
    failing = {"on": False}
    attempts: list[str] = []
    written: list[PolicyRule] = []

    def hook(name: str) -> None:
        if name != AuditEvent.POLICY_CHANGED:
            return
        attempts.append("failed" if failing["on"] else "written")
        if failing["on"]:
            raise RuntimeError("audit store unavailable")

    warden = SequenceClient(actions, hold_call=hold_call)
    harness = _harness(
        policies=_PROBE_POLICIES,
        warden=Warden(warden, RecordingSession()),
        inline_triage=inline_triage,
        on_audit_hook=hook,
        on_policy_write=lambda rule, updated_by: written.append(rule),
        on_policy_edit=on_policy_edit,
        strict_audit=True,
    )
    return NeverAuditProbe(harness, failing, attempts, written, warden)


def _approvals(harness: Harness) -> list[str | None]:
    return [
        request_id
        for event, request_id, payload in harness.audits
        if event == AuditEvent.RESOLVED
        and isinstance(payload, Mapping)
        and payload.get("verdict") == Verdict.APPROVED
    ]


def _queued_ids(harness: Harness) -> list[str]:
    queue = cast(list[dict[str, object]], harness.broker.pending_payload()["queue"])
    return [str(item["request_id"]) for item in queue]


def _arm_frames_for(harness: Harness, request_ids: Sequence[str]) -> list[object]:
    return [
        frame
        for frame in _frames(harness.transport)
        if frame.get("cmd") == "arm" and frame.get("req") in request_ids
    ]


def _warden_verdict_of(harness: Harness, request_id: str) -> tuple[object, object]:
    payload = next(
        cast(dict[str, object], payload)
        for event, rid, payload in harness.audits
        if event == AuditEvent.WARDEN_VERDICT and rid == request_id
    )
    return payload["proposal"], payload["resolved"]


def _event_index(harness: Harness, event: str, request_id: str | None) -> int:
    return [(name, rid) for name, rid, _ in harness.audits].index((event, request_id))


def _never_block_change(pressed: str) -> tuple[str, dict[str, object]]:
    return (
        pressed,
        {
            "source": "never",
            "updated_by": "system",
            "tool_pattern": "db.drop_table",
            "before": None,
            "after": {
                "action": "block",
                "min_dial": 0,
                "relay_gated": False,
                "dwell_s": 60,
            },
        },
    )


async def _never_unrecorded(probe: NeverAuditProbe, client: AsyncClient) -> str:
    """Arm the first request, then press NEVER while `policy_changed` fails."""
    harness = probe.harness
    first = asyncio.create_task(_post_approval(client, harness.agent))
    armed = await _wait_armed(harness, client)
    pressed = str(armed["request_id"])
    probe.failing["on"] = True
    await _human_deny(harness, pressed, which="never")
    body = (await asyncio.wait_for(first, timeout=5)).json()
    assert (body["verdict"], body["decided_by"]) == (Verdict.DENIED, DecidedBy.HUMAN)
    return pressed


def test_an_unaudited_never_holds_every_retry_until_its_row_lands() -> None:
    _run(_unaudited_never_holds_retries())


async def _unaudited_never_holds_retries() -> None:
    """A NEVER whose `policy_changed` row failed was logged and forgotten.

    With `db.*` letting the Warden auto-approve below dial 11, the next
    retries of the tool the human had just said NEVER to came back
    approved, decided by `warden_auto`. The block now waits for its row:
    every retry is kept from auto-approve and from the device, and once the
    row lands the block applies, refuses them, and is stored (spec/05 E-2,
    DESIGN T4).
    """
    probe = _never_audit_probe()
    harness = probe.harness
    before = harness.broker.policies_payload()
    async with _client(harness) as client:
        await _startup(harness)
        pressed = await _never_unrecorded(probe, client)
        await _release_buttons(harness)
        retries = [
            asyncio.create_task(_post_approval(client, harness.agent)) for _ in range(3)
        ]
        await _wait_for(lambda: len(_queued_ids(harness)) == 3, steps=2000)
        held = _queued_ids(harness)
        for _ in range(3):
            await _keep_link_and_pump(harness, POLICY_WRITE_RETRY_S)

        assert not [task for task in retries if task.done()]
        assert _queued_ids(harness) == held
        assert harness.broker.armed_id is None
        assert _arm_frames_for(harness, held) == []
        assert _approvals(harness) == []
        assert [_warden_verdict_of(harness, rid) for rid in held] == [
            (PolicyAction.AUTO_APPROVE.value, PolicyAction.ESCALATE.value)
        ] * 3
        assert harness.broker.policies_payload() == before
        assert probe.written == []
        assert _policy_changes(harness) == []
        assert probe.attempts.count("failed") > 1, "the block was never retried"

        probe.failing["on"] = False
        await _keep_link_and_pump(harness, POLICY_WRITE_RETRY_S)
        bodies = [(await asyncio.wait_for(task, timeout=5)).json() for task in retries]
        later = (await _post_approval(client, harness.agent)).json()

    assert [(body["verdict"], body["decided_by"]) for body in bodies] == [
        (Verdict.DENIED, DecidedBy.POLICY)
    ] * 3
    assert (later["verdict"], later["decided_by"]) == (
        Verdict.DENIED,
        DecidedBy.POLICY,
    )
    assert _approvals(harness) == []
    assert _policy_changes(harness) == [_never_block_change(pressed)]
    assert [(rule.tool_pattern, rule.action) for rule in probe.written] == [
        ("db.drop_table", PolicyAction.BLOCK)
    ]
    landed = _event_index(harness, AuditEvent.POLICY_CHANGED, pressed)
    for body in bodies:
        assert _event_index(harness, AuditEvent.RESOLVED, body["request_id"]) > landed
    assert harness.supervisor.healthy is True


def test_a_request_made_once_the_audit_store_recovers_still_waits_for_the_block() -> (
    None
):
    _run(_request_after_recovery_waits())


async def _request_after_recovery_waits() -> None:
    """`request_created` failing does not cover a store that came back.

    The retry of the block failed, the audit store then recovered, and a new
    request arrived before the next retry was due: its `request_created`
    and `warden_verdict` rows were written, so nothing refused it, and it was
    auto-approved against a NEVER the human had pressed. It waits instead,
    and is refused by the block when the block's row lands.
    """
    probe = _never_audit_probe()
    harness = probe.harness
    async with _client(harness) as client:
        await _startup(harness)
        pressed = await _never_unrecorded(probe, client)
        await _release_buttons(harness)
        assert probe.attempts == ["failed", "failed"]

        probe.failing["on"] = False
        retry = asyncio.create_task(_post_approval(client, harness.agent))
        await _wait_for(lambda: len(_queued_ids(harness)) == 1, steps=2000)
        [held] = _queued_ids(harness)
        assert not retry.done()
        assert harness.broker.armed_id is None
        assert _approvals(harness) == []
        assert probe.attempts == ["failed", "failed"]

        await _keep_link_and_pump(harness, POLICY_WRITE_RETRY_S)
        body = (await asyncio.wait_for(retry, timeout=5)).json()

    assert body["request_id"] == held
    assert (body["verdict"], body["decided_by"]) == (Verdict.DENIED, DecidedBy.POLICY)
    assert (
        _event_index(harness, AuditEvent.REQUEST_CREATED, held)
        < _event_index(harness, AuditEvent.POLICY_CHANGED, pressed)
        < _event_index(harness, AuditEvent.RESOLVED, held)
    )
    assert _arm_frames_for(harness, [held]) == []
    assert _approvals(harness) == []


@pytest.mark.parametrize("lands", [True, False], ids=("lands", "still-failing"))
def test_a_request_in_triage_when_the_block_is_retried_is_never_approved(
    lands: bool,
) -> None:
    _run(_request_in_triage_during_retry(lands))


async def _request_in_triage_during_retry(lands: bool) -> None:
    """Triage runs off the loop, so a retry can land, or fail, during it.

    Landed, the block is in the table triage resolves against afterwards.
    Still failing, the request is held, as one that finished triage first.
    """
    probe = _never_audit_probe(hold_call=1, inline_triage=False)
    harness = probe.harness
    try:
        await _startup(harness)
        first = asyncio.create_task(
            harness.broker.request_approval(ApprovalIn.model_validate(AGENT_BODY))
        )
        await asyncio.wait_for(_until(lambda: _arm_frame_sent(harness)), timeout=5)
        pressed = str(harness.broker.armed_id)
        probe.failing["on"] = True
        await _human_deny(harness, pressed, which="never")
        out = await asyncio.wait_for(first, timeout=5)
        assert out.decided_by == DecidedBy.HUMAN
        await _release_buttons(harness)

        retry = asyncio.create_task(
            harness.broker.request_approval(ApprovalIn.model_validate(AGENT_BODY))
        )
        assert await asyncio.to_thread(probe.warden.entered.wait, 5)
        probe.failing["on"] = not lands
        await _keep_link_and_pump(harness, POLICY_WRITE_RETRY_S)
        blocked = [
            row["action"]
            for row in harness.broker.policies_payload()["policies"]
            if row["tool_pattern"] == "db.drop_table"
        ]
        assert blocked == ([PolicyAction.BLOCK] if lands else [])
        probe.warden.release.set()

        if not lands:
            await asyncio.wait_for(
                _until(lambda: len(_queued_ids(harness)) == 1), timeout=5
            )
            [held] = _queued_ids(harness)
            assert _warden_verdict_of(harness, held) == (
                PolicyAction.AUTO_APPROVE.value,
                PolicyAction.ESCALATE.value,
            )
            assert not retry.done()
            assert harness.broker.armed_id is None
            probe.failing["on"] = False
            await _keep_link_and_pump(harness, POLICY_WRITE_RETRY_S)
        out = await asyncio.wait_for(retry, timeout=5)
    finally:
        harness.broker.close()

    assert (out.verdict, out.decided_by) == (Verdict.DENIED, DecidedBy.POLICY)
    if lands:
        assert _warden_verdict_of(harness, out.request_id) == (
            PolicyAction.AUTO_APPROVE.value,
            PolicyAction.BLOCK.value,
        )
    assert _approvals(harness) == []
    assert _arm_frames_for(harness, [out.request_id]) == []
    assert _policy_changes(harness) == [_never_block_change(pressed)]


def test_a_queued_duplicate_waits_on_an_unaudited_never_while_other_tools_arm() -> None:
    _run(_queued_duplicate_waits_on_unaudited_never())


async def _queued_duplicate_waits_on_unaudited_never() -> None:
    """A retry queued behind the pressed request must not arm either.

    It is held where it stands while requests for other tools arm past it,
    and the landed block refuses it even while another request is armed.
    """
    probe = _never_audit_probe(actions=("escalate",))
    harness = probe.harness
    other_body = {**AGENT_BODY, "tool_name": "file.write"}
    async with _client(harness) as client:
        await _startup(harness)
        first = asyncio.create_task(_post_approval(client, harness.agent))
        armed = await _wait_armed(harness, client)
        dup = asyncio.create_task(_post_approval(client, harness.agent))
        await _wait_for(lambda: len(_queued_ids(harness)) == 1, steps=2000)
        [dup_id] = _queued_ids(harness)
        other = asyncio.create_task(_post_approval(client, harness.agent, other_body))
        await _wait_for(lambda: len(_queued_ids(harness)) == 2, steps=2000)

        probe.failing["on"] = True
        await _human_deny(harness, str(armed["request_id"]), which="never")
        first_out = (await asyncio.wait_for(first, timeout=5)).json()
        assert first_out["decided_by"] == DecidedBy.HUMAN
        await _release_buttons(harness)
        next_armed = await _wait_armed(harness, client)
        assert next_armed["tool_name"] == "file.write"
        assert _queued_ids(harness) == [dup_id]
        assert not dup.done()
        assert _arm_frames_for(harness, [dup_id]) == []

        probe.failing["on"] = False
        await _keep_link_and_pump(harness, POLICY_WRITE_RETRY_S)
        dup_out = (await asyncio.wait_for(dup, timeout=5)).json()
        assert (dup_out["verdict"], dup_out["decided_by"]) == (
            Verdict.DENIED,
            DecidedBy.POLICY,
        )
        assert harness.broker.armed_id == next_armed["request_id"]
        await _human_approve(harness, str(next_armed["request_id"]))
        other_out = (await asyncio.wait_for(other, timeout=5)).json()

    assert (other_out["verdict"], other_out["decided_by"]) == (
        Verdict.APPROVED,
        DecidedBy.HUMAN,
    )
    assert _arm_frames_for(harness, [dup_id]) == []
    assert _approvals(harness) == [next_armed["request_id"]]
    assert [rule.action for rule in probe.written] == [PolicyAction.BLOCK]


def test_a_stored_policy_edit_cancels_that_patterns_unaudited_never() -> None:
    _run(_stored_edit_cancels_unaudited_never())


async def _stored_edit_cancels_unaudited_never() -> None:
    """A block retried after a newer edit to its pattern overwrote that edit.

    Only a stored edit to the same pattern cancels it: a refused edit and an
    edit to another pattern leave it pending, still holding its requests.
    The request it held then goes to the human under the edit, never to
    auto-approve, and no later retry brings the block back.
    """
    edit_up = {"on": False}
    edits: list[str] = []

    def edit(rule: PolicyRule, updated_by: str, change: Mapping[str, object]) -> None:
        if not edit_up["on"]:
            raise RuntimeError("policies table unavailable")
        edits.append(rule.tool_pattern)

    probe = _never_audit_probe(on_policy_edit=edit)
    harness = probe.harness
    async with _client(harness) as client:
        await _startup(harness)
        pressed = await _never_unrecorded(probe, client)
        await _release_buttons(harness)
        held_task = asyncio.create_task(_post_approval(client, harness.agent))
        await _wait_for(lambda: len(_queued_ids(harness)) == 1, steps=2000)
        [held] = _queued_ids(harness)

        refused = await _put_policy(
            client,
            harness,
            "db.drop_table",
            {"action": "escalate", "min_dial": 10, "relay_gated": False},
        )
        assert refused.status_code == 503
        edit_up["on"] = True
        other = await _put_policy(
            client,
            harness,
            "db.*",
            {"action": "escalate", "min_dial": 5, "relay_gated": False},
        )
        assert other.status_code == 200
        await _keep_link_and_pump(harness, POLICY_WRITE_RETRY_S)
        assert probe.attempts[-1] == "failed"
        assert _queued_ids(harness) == [held]
        assert harness.broker.armed_id is None
        tried = len(probe.attempts)

        stored = await _put_policy(
            client,
            harness,
            "db.drop_table",
            {"action": "escalate", "min_dial": 10, "relay_gated": True, "dwell_s": 9},
        )
        assert stored.status_code == 200
        await _keep_link_and_pump(harness, POLICY_WRITE_RETRY_S)
        armed = await _wait_armed(harness, client)
        assert armed["request_id"] == held
        assert armed["relay_gated"] is True
        probe.failing["on"] = False
        for _ in range(3):
            await _keep_link_and_pump(harness, POLICY_WRITE_RETRY_S)
        assert len(probe.attempts) == tried, "a cancelled block was retried"
        await _human_deny(harness, held)
        held_out = (await asyncio.wait_for(held_task, timeout=5)).json()

    assert (held_out["verdict"], held_out["decided_by"]) == (
        Verdict.DENIED,
        DecidedBy.HUMAN,
    )
    assert edits == ["db.*", "db.drop_table"]
    assert probe.written == []
    assert [
        (request_id, cast(dict[str, object], payload)["tool_pattern"])
        for request_id, payload in _policy_changes(harness)
    ] == [(None, "db.*"), (None, "db.drop_table")]
    assert pressed not in [request_id for request_id, _ in _policy_changes(harness)]
    rows = {
        row["tool_pattern"]: (row["action"], row["relay_gated"])
        for row in harness.broker.policies_payload()["policies"]
    }
    assert rows == {
        "db.*": (PolicyAction.ESCALATE, False),
        "db.drop_table": (PolicyAction.ESCALATE, True),
    }
    assert _approvals(harness) == []
