"""Relay interlock and cycle: Rules 4, 4a, 4b, 4c."""

from __future__ import annotations

import asyncio
import json
from collections import Counter, deque
from collections.abc import AsyncIterator, Callable
from contextlib import suppress
from itertools import pairwise

import pytest
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st
from test_supervisor import (
    AutoAckTransport,
    Clock,
    StallingTransport,
    WirePort,
    _frames,
    _run,
    tick_line,
    wired,
)

from airgap.protocol import (
    Ack,
    ArmCommand,
    BootEvent,
    ButtonEvent,
    DisarmCommand,
    FlagCommand,
    IdAllocator,
    LcdCommand,
    LeaseExpiredEvent,
    LedCommand,
    RelayCommand,
    RelayRenewCommand,
    TickEvent,
    ToneCommand,
    decode,
)
from airgap.supervisor import Supervisor, SupervisorRejection
from airgap.transport import AckTimeout, SerialTransport
from airgap.vocab import (
    AckErrorCode,
    AuditEvent,
    DecidedBy,
    LedState,
    TonePattern,
    Verdict,
)

RID = "a91f3c2e"
OTHER = "deadbeef"


class RelayAwareTransport(AutoAckTransport):
    """Acks `relay_renew` with `not_closed` while the contact is open."""

    def __init__(self) -> None:
        super().__init__()
        self.contact_closed = False

    async def write(self, frame: bytes) -> Ack:
        payload = json.loads(frame.decode("ascii"))
        cmd = payload.get("cmd")
        if cmd == "relay_renew":
            self.writes.append(frame)
            if self.timeout_on_relay:
                raise NotImplementedError
            if not self.contact_closed:
                return Ack(int(payload["id"]), False, AckErrorCode.NOT_CLOSED)
            return Ack(int(payload["id"]), True)
        ack = await super().write(frame)
        if cmd == "relay":
            self.contact_closed = bool(payload["closed"])
        return ack


def _tick(
    *,
    t: int,
    btns: int = 0,
    relay: bool = False,
    armed: bool = True,
    lease_ms: int = 10_000,
) -> TickEvent:
    return TickEvent(
        dial=5,
        relay=relay,
        armed=armed,
        lease_ms=lease_ms,
        btns=btns,
        t=t,
    )


def _approve(*, req: str = RID, t: int = 1_000) -> ButtonEvent:
    return ButtonEvent(which="approve", req=req, t=t)


def _deny(*, req: str = RID, t: int = 1_000, which: str = "deny") -> ButtonEvent:
    if which == "never":
        return ButtonEvent(which="never", req=req, t=t)
    return ButtonEvent(which="deny", req=req, t=t)


def _closes(transport: AutoAckTransport) -> list[dict[str, object]]:
    return [
        frame
        for frame in _frames(transport)
        if frame.get("cmd") == "relay" and frame.get("closed") is True
    ]


def _opens(transport: AutoAckTransport) -> list[dict[str, object]]:
    return [
        frame
        for frame in _frames(transport)
        if frame.get("cmd") == "relay" and frame.get("closed") is False
    ]


def _cmds(transport: AutoAckTransport) -> list[str]:
    return [str(frame["cmd"]) for frame in _frames(transport)]


def _make(
    *,
    transport: AutoAckTransport | None = None,
) -> tuple[
    Supervisor,
    AutoAckTransport,
    Clock,
    list[tuple[str, str, str]],
    list[tuple[str, str | None, object]],
    list[tuple[str, str]],
    list[str],
]:
    clock = Clock()
    transport = transport or AutoAckTransport()
    resolves: list[tuple[str, str, str]] = []
    audits: list[tuple[str, str | None, object]] = []
    pending: list[tuple[str, str]] = []
    order: list[str] = []

    original_write = transport.write

    async def _logged_write(frame: bytes) -> Ack:
        payload = json.loads(frame.decode("ascii"))
        order.append(f"write:{payload['cmd']}:{payload.get('closed', '')}")
        return await original_write(frame)

    transport.write = _logged_write  # type: ignore[method-assign]

    supervisor = Supervisor(
        transport,
        clock=clock,
        on_resolve_pending=lambda request_id, verdict: pending.append(
            (request_id, verdict)
        ),
        on_resolve=lambda request_id, verdict, decided_by: (
            order.append(f"resolve:{verdict}:{decided_by}"),
            resolves.append((request_id, verdict, decided_by)),
        ),
        on_audit=lambda event, request_id, payload: (
            order.append(f"audit:{event}"),
            audits.append((event, request_id, payload)),
        ),
    )
    return supervisor, transport, clock, resolves, audits, pending, order


def _arm_acked(
    supervisor: Supervisor,
    *,
    request_id: str = RID,
    relay_gated: bool = True,
    dwell_s: int = 60,
    cmd_id: int = 1,
    device_t: int = 100,
) -> None:
    supervisor.arm(request_id, relay_gated=relay_gated, dwell_s=dwell_s)
    _run(supervisor.on_event(_tick(t=device_t, btns=0)))
    _run(supervisor.send(ArmCommand(id=cmd_id, req=request_id)))


def _advance(
    supervisor: Supervisor,
    clock: Clock,
    seconds: float,
    *,
    btns: int = 0,
    relay: bool = False,
    armed: bool = True,
) -> None:
    clock.advance(seconds)
    _run(
        supervisor.on_event(
            _tick(
                t=int(clock.t * 1000),
                btns=btns,
                relay=relay,
                armed=armed,
            )
        )
    )
    _run(supervisor.check_watchdog())


def test_interlock_condition_1_fails_when_not_armed() -> None:
    supervisor, transport, _, _, _, _, _ = _make()

    _run(supervisor.on_event(_approve()))
    with pytest.raises(SupervisorRejection, match="condition 1"):
        _run(supervisor.send(RelayCommand(id=1, closed=True)))
    assert _closes(transport) == []


def test_interlock_condition_2_fails_without_approve_button() -> None:
    supervisor, transport, _, _, _, _, _ = _make()
    _arm_acked(supervisor)

    with pytest.raises(SupervisorRejection, match="condition 2"):
        _run(supervisor.send(RelayCommand(id=2, closed=True)))
    assert _closes(transport) == []


def test_interlock_condition_3_fails_on_req_mismatch() -> None:
    supervisor, transport, _, _, _, _, _ = _make()
    _arm_acked(supervisor)
    _run(supervisor.on_event(_approve(req=OTHER, t=200)))

    with pytest.raises(SupervisorRejection, match="condition 3"):
        _run(supervisor.send(RelayCommand(id=2, closed=True)))
    assert _closes(transport) == []


def test_interlock_condition_4_fails_when_button_precedes_arm_ack() -> None:
    supervisor, transport, _, _, _, _, _ = _make()
    supervisor.arm(RID, relay_gated=True)
    _run(supervisor.on_event(_tick(t=50, btns=0)))
    _run(supervisor.on_event(_approve(t=50)))
    _run(supervisor.send(ArmCommand(id=1, req=RID)))

    with pytest.raises(SupervisorRejection, match="condition 4"):
        _run(supervisor.send(RelayCommand(id=2, closed=True)))
    assert _closes(transport) == []


def test_interlock_condition_5_fails_after_30_seconds() -> None:
    supervisor, transport, clock, _, _, _, _ = _make()
    _arm_acked(supervisor, device_t=100)
    clock.advance(30.0)
    _run(supervisor.on_event(_tick(t=30_200, btns=0)))
    _run(supervisor.on_event(_approve(t=200)))

    with pytest.raises(SupervisorRejection, match="condition 5"):
        _run(supervisor.send(RelayCommand(id=2, closed=True)))
    assert _closes(transport) == []


def test_resolve_then_close_succeeds_because_armed_survives() -> None:
    supervisor, transport, _, resolves, _, _, order = _make()
    _arm_acked(supervisor)
    _run(supervisor.on_event(_approve(t=200)))

    assert resolves == [(RID, Verdict.APPROVED, DecidedBy.HUMAN)]
    assert _closes(transport)
    resolve_at = next(i for i, item in enumerate(order) if item.startswith("resolve:"))
    close_at = next(
        i for i, item in enumerate(order) if item.startswith("write:relay:True")
    )
    assert resolve_at < close_at


@pytest.mark.parametrize("which", ["deny", "never"])
def test_deny_while_armed_resolves_denied_human_without_close(which: str) -> None:
    supervisor, transport, _, resolves, audits, _, order = _make()
    _arm_acked(supervisor, relay_gated=True)
    _run(supervisor.on_event(_deny(t=200, which=which)))

    assert resolves == [(RID, Verdict.DENIED, DecidedBy.HUMAN)]
    assert _closes(transport) == []
    assert not any(
        frame.get("cmd") == "relay" and frame.get("closed") is True
        for frame in _frames(transport)
    )
    audit_names = [event for event, _, _ in audits]
    assert AuditEvent.BUTTON in audit_names
    assert AuditEvent.RESOLVED in audit_names
    resolved_payload = next(
        payload for event, _, payload in audits if event == AuditEvent.RESOLVED
    )
    assert resolved_payload == {
        "verdict": Verdict.DENIED,
        "decided_by": DecidedBy.HUMAN,
    }
    button_payload = next(
        payload for event, _, payload in audits if event == AuditEvent.BUTTON
    )
    assert button_payload == {"which": which}
    audit_resolved = next(
        i for i, item in enumerate(order) if item == f"audit:{AuditEvent.RESOLVED}"
    )
    resolve_at = next(i for i, item in enumerate(order) if item.startswith("resolve:"))
    disarm_at = next(
        i for i, item in enumerate(order) if item.startswith("write:disarm")
    )
    assert audit_resolved < disarm_at
    assert resolve_at < disarm_at


def test_mismatched_deny_does_not_resolve() -> None:
    supervisor, transport, _, resolves, _, _, _ = _make()
    _arm_acked(supervisor, relay_gated=True)
    _run(supervisor.on_event(_deny(req=OTHER, t=200)))
    assert resolves == []
    assert _closes(transport) == []
    _run(supervisor.on_event(_deny(t=200)))
    assert resolves == [(RID, Verdict.DENIED, DecidedBy.HUMAN)]
    assert _closes(transport) == []


def test_deny_before_arm_ack_does_not_resolve() -> None:
    supervisor, transport, _, resolves, _, _, _ = _make()
    supervisor.arm(RID, relay_gated=True)
    _run(supervisor.on_event(_tick(t=50, btns=0)))
    _run(supervisor.on_event(_deny(t=50)))
    assert resolves == []
    assert _closes(transport) == []
    _run(supervisor.send(ArmCommand(id=1, req=RID)))
    _run(supervisor.on_event(_deny(t=200)))
    assert resolves == [(RID, Verdict.DENIED, DecidedBy.HUMAN)]
    assert _closes(transport) == []


def test_mismatched_req_never_closes() -> None:
    supervisor, transport, _, resolves, _, _, _ = _make()
    _arm_acked(supervisor)
    _run(supervisor.on_event(_approve(req=OTHER, t=200)))
    assert _closes(transport) == []
    assert resolves == []


def test_button_while_disarmed_never_closes() -> None:
    supervisor, transport, _, resolves, _, _, _ = _make()
    _run(supervisor.on_event(_approve()))
    assert _closes(transport) == []
    assert resolves == []


def test_replayed_button_closes_at_most_once() -> None:
    supervisor, transport, clock, _, _, _, _ = _make()
    _arm_acked(supervisor)
    button = _approve(t=200)
    _run(supervisor.on_event(button))
    clock.advance(1.0)
    _run(supervisor.on_event(button))
    assert len(_closes(transport)) == 1


def test_button_held_across_arm_cannot_approve() -> None:
    supervisor, transport, _, resolves, _, _, _ = _make()
    _run(supervisor.on_event(_tick(t=40, btns=1)))
    _run(supervisor.on_event(_approve(t=40)))
    supervisor.arm(RID, relay_gated=True)
    _run(supervisor.send(ArmCommand(id=1, req=RID)))
    _run(supervisor.on_event(_approve(t=40)))
    assert _closes(transport) == []
    assert resolves == []


def test_relay_renew_accepted_while_closed_not_closed_while_open_never_closes() -> None:
    transport = RelayAwareTransport()
    supervisor, _, _, _, _, _, _ = _make(transport=transport)

    _run(supervisor.send(RelayRenewCommand(id=1)))
    assert transport.contact_closed is False
    assert _closes(transport) == []
    assert any(frame.get("cmd") == "relay_renew" for frame in _frames(transport))

    _arm_acked(supervisor, cmd_id=2)
    _run(supervisor.on_event(_approve(t=200)))
    assert transport.contact_closed is True
    _run(supervisor.send(RelayRenewCommand(id=3)))
    assert transport.contact_closed is True
    assert len(_closes(transport)) == 1


def test_rule_4b_cycle_in_order() -> None:
    transport = RelayAwareTransport()
    supervisor, _, clock, resolves, audits, _, order = _make(transport=transport)
    _arm_acked(supervisor, dwell_s=6)
    _run(supervisor.on_event(_approve(t=200)))

    assert resolves == [(RID, Verdict.APPROVED, DecidedBy.HUMAN)]
    assert _closes(transport)

    _advance(supervisor, clock, 3.0, relay=True)
    _advance(supervisor, clock, 3.0, relay=True)

    write_cmds = [
        item
        for item in order
        if item.startswith("write:") and not item.startswith("write:arm")
    ]
    assert write_cmds[0].startswith("write:relay:True")
    assert "write:relay_renew:" in write_cmds
    assert write_cmds[-2] == "write:relay:False"
    assert write_cmds[-1] == "write:disarm:"
    audit_names = [event for event, _, _ in audits]
    assert AuditEvent.RESOLVED in audit_names
    assert AuditEvent.RELAY_OPENED in audit_names
    opened_at = order.index(f"audit:{AuditEvent.RELAY_OPENED}")
    disarm_at = order.index("write:disarm:")
    assert opened_at < disarm_at
    assert len(_opens(transport)) >= 1


def test_renewal_continues_after_verdict_never_stops_on_verdict() -> None:
    transport = RelayAwareTransport()
    supervisor, _, clock, resolves, _, _, _ = _make(transport=transport)
    _arm_acked(supervisor, dwell_s=9)
    _run(supervisor.on_event(_approve(t=200)))
    assert resolves
    before = _cmds(transport).count("relay_renew")
    _advance(supervisor, clock, 3.0, relay=True)
    _advance(supervisor, clock, 3.0, relay=True)
    after = _cmds(transport).count("relay_renew")
    assert after - before >= 2


def test_renewal_stops_on_dwell_expiry() -> None:
    transport = RelayAwareTransport()
    supervisor, _, clock, _, _, _, _ = _make(transport=transport)
    _arm_acked(supervisor, dwell_s=6)
    _run(supervisor.on_event(_approve(t=200)))
    _advance(supervisor, clock, 3.0, relay=True)
    _advance(supervisor, clock, 3.0, relay=True)
    renews = _cmds(transport).count("relay_renew")
    _advance(supervisor, clock, 3.0, relay=False, armed=False)
    assert _cmds(transport).count("relay_renew") == renews
    assert _opens(transport)


def test_renewal_stops_on_explicit_open() -> None:
    transport = RelayAwareTransport()
    supervisor, _, clock, _, _, _, _ = _make(transport=transport)
    _arm_acked(supervisor, dwell_s=60)
    _run(supervisor.on_event(_approve(t=200)))
    _run(supervisor.send(RelayCommand(id=40, closed=False)))
    renews = _cmds(transport).count("relay_renew")
    _advance(supervisor, clock, 3.0)
    assert _cmds(transport).count("relay_renew") == renews


def test_renewal_stops_on_safe_state() -> None:
    transport = RelayAwareTransport()
    supervisor, _, clock, _, _, _, _ = _make(transport=transport)
    _arm_acked(supervisor, dwell_s=60)
    _run(supervisor.on_event(_approve(t=200)))
    clock.advance(3.001)
    _run(supervisor.check_watchdog())
    assert supervisor.healthy is False
    renews = _cmds(transport).count("relay_renew")
    clock.advance(3.0)
    _run(supervisor.check_watchdog())
    assert _cmds(transport).count("relay_renew") == renews


def test_renewal_stops_on_disarm() -> None:
    transport = RelayAwareTransport()
    supervisor, _, clock, _, _, _, _ = _make(transport=transport)
    _arm_acked(supervisor, dwell_s=60)
    _run(supervisor.on_event(_approve(t=200)))
    supervisor.disarm()
    renews = _cmds(transport).count("relay_renew")
    _advance(supervisor, clock, 3.0)
    assert _cmds(transport).count("relay_renew") == renews


def test_consent_channel_sends_no_relay_command() -> None:
    supervisor, transport, _, resolves, _, _, _ = _make()
    _arm_acked(supervisor, relay_gated=False)
    _run(supervisor.on_event(_approve(t=200)))
    assert resolves == [(RID, Verdict.APPROVED, DecidedBy.HUMAN)]
    assert [frame for frame in _frames(transport) if frame.get("cmd") == "relay"] == []
    assert "relay_renew" not in _cmds(transport)


def test_auto_approved_never_closes_even_when_relay_gated() -> None:
    supervisor, transport, _, resolves, _, _, _ = _make()
    _arm_acked(supervisor, relay_gated=True)
    with pytest.raises(SupervisorRejection, match="condition 2"):
        _run(supervisor.send(RelayCommand(id=2, closed=True)))
    assert _closes(transport) == []
    assert resolves == []
    assert not any(
        frame.get("cmd") == "relay" and frame.get("closed") is True
        for frame in _frames(transport)
    )


def test_audit_and_resolve_precede_close_frame() -> None:
    supervisor, transport, _, _, audits, _, order = _make()
    _arm_acked(supervisor)
    _run(supervisor.on_event(_approve(t=200)))

    audit_resolved = next(
        i for i, item in enumerate(order) if item == f"audit:{AuditEvent.RESOLVED}"
    )
    resolve_at = next(i for i, item in enumerate(order) if item.startswith("resolve:"))
    close_at = next(
        i for i, item in enumerate(order) if item.startswith("write:relay:True")
    )
    assert audit_resolved < close_at
    assert resolve_at < close_at
    assert AuditEvent.BUTTON in {event for event, _, _ in audits}


def test_lease_expired_mid_dwell_does_not_change_verdict() -> None:
    transport = RelayAwareTransport()
    supervisor, _, _, resolves, audits, pending, _ = _make(transport=transport)
    supervisor.track_pending(RID)
    _arm_acked(supervisor, dwell_s=60)
    _run(supervisor.on_event(_approve(t=200)))
    assert resolves == [(RID, Verdict.APPROVED, DecidedBy.HUMAN)]
    _run(supervisor.on_event(LeaseExpiredEvent(t=5_000)))
    assert resolves == [(RID, Verdict.APPROVED, DecidedBy.HUMAN)]
    assert pending == []
    assert any(event == AuditEvent.LEASE_EXPIRED for event, _, _ in audits)
    fault = next(
        payload for event, _, payload in audits if event == AuditEvent.LEASE_EXPIRED
    )
    assert isinstance(fault, dict)
    assert fault.get("cycle_incomplete") is True


def test_lease_expired_while_unarmed_touches_no_queued_request() -> None:
    supervisor, transport, _, resolves, audits, pending, _ = _make()
    supervisor.track_pending(OTHER)
    _run(supervisor.on_event(LeaseExpiredEvent(t=1)))
    assert pending == []
    assert resolves == []
    assert any(event == AuditEvent.LEASE_EXPIRED for event, _, _ in audits)
    assert _opens(transport)
    _arm_acked(supervisor, request_id=OTHER, cmd_id=2)
    assert supervisor.healthy is True


def test_unarmed_lease_expired_open_does_not_block_gated_close() -> None:
    supervisor, transport, _, resolves, audits, _, order = _make()
    _run(supervisor.on_event(LeaseExpiredEvent(t=1)))
    assert _opens(transport)

    _arm_acked(supervisor, cmd_id=2)
    _run(supervisor.on_event(_approve(t=200)))

    assert _closes(transport)
    assert resolves == [(RID, Verdict.APPROVED, DecidedBy.HUMAN)]
    audit_resolved = next(
        i for i, item in enumerate(order) if item == f"audit:{AuditEvent.RESOLVED}"
    )
    resolve_at = next(i for i, item in enumerate(order) if item.startswith("resolve:"))
    close_at = next(
        i for i, item in enumerate(order) if item.startswith("write:relay:True")
    )
    assert audit_resolved < close_at
    assert resolve_at < close_at
    assert AuditEvent.BUTTON in {event for event, _, _ in audits}


def test_condition_4_fails_without_tick() -> None:
    supervisor, transport, _, resolves, _, _, _ = _make()
    supervisor.arm(RID, relay_gated=True)
    _run(supervisor.send(ArmCommand(id=1, req=RID)))
    _run(supervisor.on_event(_approve(req=RID, t=0)))
    assert _closes(transport) == []
    assert resolves == []


def test_dead_time_and_buttons_released_required_before_next_arm() -> None:
    supervisor, transport, clock, resolves, _, _, _ = _make()
    _arm_acked(supervisor, relay_gated=False, dwell_s=60)
    _run(supervisor.on_event(_approve(t=200)))
    assert resolves

    _run(supervisor.on_event(_approve(req=OTHER, t=300)))
    assert _closes(transport) == []

    with pytest.raises(SupervisorRejection):
        supervisor.arm(OTHER, relay_gated=True)

    clock.advance(2.0)
    with pytest.raises(SupervisorRejection):
        supervisor.arm(OTHER, relay_gated=True)

    _run(supervisor.on_event(_tick(t=int(clock.t * 1000), btns=0, armed=False)))
    supervisor.arm(OTHER, relay_gated=True)
    _run(supervisor.send(ArmCommand(id=2, req=OTHER)))
    _run(supervisor.on_event(_approve(req=OTHER, t=int(clock.t * 1000) + 1)))
    assert _closes(transport)


class CloseRefusingTransport(RelayAwareTransport):
    """The device answers the close with `busy` and leaves the contact open."""

    async def write(self, frame: bytes) -> Ack:
        payload = json.loads(frame.decode("ascii"))
        if payload.get("cmd") == "relay" and payload.get("closed") is True:
            self.writes.append(frame)
            return Ack(int(payload["id"]), False, AckErrorCode.BUSY)
        return await super().write(frame)


def test_refused_close_is_loud_opens_disarms_and_never_cycles() -> None:
    """Rule 4a resolves first, so a refused close must not leave ARMED behind."""
    transport = CloseRefusingTransport()
    supervisor, _, clock, resolves, audits, _, order = _make(transport=transport)
    _arm_acked(supervisor, dwell_s=60)
    _run(supervisor.on_event(_approve(t=200)))

    assert resolves == [(RID, Verdict.APPROVED, DecidedBy.HUMAN)]
    assert transport.contact_closed is False
    names = [event for event, _, _ in audits]
    assert AuditEvent.RELAY_CLOSED not in names
    fault = [
        (request_id, payload)
        for event, request_id, payload in audits
        if event == AuditEvent.RELAY_OPENED
    ]
    assert fault == [(RID, {"fault": "close_failed", "reason": "close ack busy"})]
    close_at = order.index("write:relay:True")
    fault_at = order.index(f"audit:{AuditEvent.RELAY_OPENED}")
    open_at = order.index("write:relay:False")
    disarm_at = order.index("write:disarm:")
    assert close_at < fault_at < open_at < disarm_at

    renews = _cmds(transport).count("relay_renew")
    _advance(supervisor, clock, 3.0)
    _advance(supervisor, clock, 3.0)
    assert _cmds(transport).count("relay_renew") == renews == 0

    _run(supervisor.on_event(_approve(t=200)))
    assert len(_closes(transport)) == 1
    _arm_acked(supervisor, request_id=OTHER, cmd_id=9, device_t=int(clock.t * 1000) + 1)
    assert supervisor.healthy is True


def test_close_ack_timeout_audits_safe_state_naming_the_armed_request() -> None:
    supervisor, transport, _, resolves, audits, _, order = _make()
    _arm_acked(supervisor)
    transport.timeout_on_relay = True

    with pytest.raises(AckTimeout):
        _run(supervisor.on_event(_approve(t=200)))

    assert resolves == [(RID, Verdict.APPROVED, DecidedBy.HUMAN)]
    safe = [payload for event, _, payload in audits if event == AuditEvent.SAFE_STATE]
    assert safe == [{"reason": "ack_timeout", "armed": RID}]
    assert order.index(f"audit:{AuditEvent.RESOLVED}") < order.index(
        f"audit:{AuditEvent.SAFE_STATE}"
    )
    with pytest.raises(SupervisorRejection, match="condition 1|safe state"):
        _run(supervisor.send(RelayCommand(id=50, closed=True)))


def test_safe_state_mid_dwell_opens_audits_relay_opened_and_disarms() -> None:
    transport = RelayAwareTransport()
    supervisor, _, clock, resolves, audits, _, order = _make(transport=transport)
    _arm_acked(supervisor, dwell_s=60)
    _run(supervisor.on_event(_approve(t=200)))
    assert transport.contact_closed is True

    clock.advance(3.001)
    _run(supervisor.check_watchdog())

    assert transport.contact_closed is False
    assert resolves == [(RID, Verdict.APPROVED, DecidedBy.HUMAN)]
    safe_at = order.index(f"audit:{AuditEvent.SAFE_STATE}")
    opened_at = order.index(f"audit:{AuditEvent.RELAY_OPENED}")
    assert safe_at < opened_at
    safe = next(p for e, _, p in audits if e == AuditEvent.SAFE_STATE)
    assert safe == {"reason": "tick_starvation", "armed": RID}
    with pytest.raises(SupervisorRejection):
        _run(supervisor.send(RelayCommand(id=60, closed=True)))
    with pytest.raises(SupervisorRejection, match="safe state"):
        supervisor.arm(OTHER)


def test_refused_close_still_opens_and_disarms_when_the_fault_audit_raises() -> None:
    """An audit store failure must not leave the contact uncommanded or ARMED."""
    transport = CloseRefusingTransport()
    clock = Clock()
    attempted: list[str] = []

    def on_audit(event: str, request_id: str | None, payload: object) -> None:
        del request_id, payload
        attempted.append(str(event))
        if event == AuditEvent.RELAY_OPENED:
            raise RuntimeError("audit store unavailable")

    supervisor = Supervisor(transport, clock=clock, on_audit=on_audit)
    _arm_acked(supervisor, dwell_s=60)

    _run(supervisor.on_event(_approve(t=200)))

    assert AuditEvent.RELAY_OPENED in attempted
    cmds = _cmds(transport)
    close_at = cmds.index("relay")
    assert _frames(transport)[close_at]["closed"] is True
    assert "relay" in cmds[close_at + 1 :]
    assert _opens(transport)
    assert "disarm" in cmds[close_at + 1 :]
    assert transport.contact_closed is False
    _advance(supervisor, clock, 3.0)
    _arm_acked(supervisor, request_id=OTHER, cmd_id=9, device_t=int(clock.t * 1000) + 1)
    assert supervisor.healthy is True


def test_approve_after_deny_while_disarm_is_in_flight_never_closes() -> None:
    """Deny resolved R; a press inside the disarm ack wait must fail condition 1."""

    async def scenario() -> None:
        transport = StallingTransport()
        supervisor, _, _, resolves, audits, _, _ = _make(transport=transport)
        supervisor.arm(RID, relay_gated=True)
        await supervisor.on_event(_tick(t=100, btns=0))
        await supervisor.send(ArmCommand(id=1, req=RID))
        transport.stall_cmd = "disarm"
        deny = asyncio.create_task(supervisor.on_event(_deny(t=200)))
        await transport.stalled.wait()

        await supervisor.on_event(_approve(t=300))
        transport.release.set()
        await deny

        assert resolves == [(RID, Verdict.DENIED, DecidedBy.HUMAN)]
        assert _closes(transport) == []
        assert [p for e, _, p in audits if e == AuditEvent.RESOLVED] == [
            {"verdict": Verdict.DENIED, "decided_by": DecidedBy.HUMAN}
        ]
        assert [p for e, _, p in audits if e == AuditEvent.BUTTON] == [
            {"which": "deny"}
        ]

    _run(scenario())


def test_button_while_safe_state_actuates_cannot_mint_a_human_verdict() -> None:
    """Safe state released R as link_lost; a press during its writes is no verdict."""

    async def scenario() -> None:
        transport = StallingTransport()
        supervisor, _, _, resolves, audits, pending, _ = _make(transport=transport)
        supervisor.arm(RID, relay_gated=True)
        await supervisor.on_event(_tick(t=100, btns=0))
        await supervisor.send(ArmCommand(id=1, req=RID))
        supervisor.track_pending(RID)
        transport.stall_cmd = "led"
        safe = asyncio.create_task(supervisor.enter_safe_state("tick_starvation"))
        await transport.stalled.wait()

        await supervisor.on_event(_approve(t=300))
        await supervisor.on_event(_deny(t=310))
        transport.release.set()
        await safe

        assert pending == [(RID, Verdict.LINK_LOST)]
        assert resolves == []
        assert _closes(transport) == []
        names = [event for event, _, _ in audits]
        assert AuditEvent.RESOLVED not in names
        assert AuditEvent.BUTTON not in names

    _run(scenario())


def _press_line(t: int, *, req: str = RID) -> bytes:
    frame = {"ev": "btn", "which": "approve", "req": req, "t": t}
    return json.dumps(frame, separators=(",", ":")).encode("ascii") + b"\n"


_BOOT_LINE = b'{"ev":"boot","fw":"1.0.0","t":12}\n'


class _WireRig:
    """A device on a pyserial-shaped port that ticks once a second.

    Nothing reads the port unless a test drains it, the way a busy or stalled
    host loop left an approve press waiting with newer ticks behind it (R-1).
    The watchdog runs only when a test gives it a turn.
    """

    def __init__(self, *, device_t: int = 100, stray_ack: bytes | None = None) -> None:
        self.port = WirePort()
        self.clock = Clock()
        self.device_t = device_t
        self.resolves: list[tuple[str, str, str]] = []
        self.released: list[tuple[str, str]] = []
        self.audits: list[tuple[str, str | None, object]] = []
        transport = wired(self.port)
        if stray_ack is not None:
            self.port.send(stray_ack)
            transport.poll_ticks()
        self.supervisor = Supervisor(
            transport,
            clock=self.clock,
            on_resolve=lambda request_id, verdict, decided_by: self.resolves.append(
                (request_id, verdict, decided_by)
            ),
            on_resolve_pending=lambda request_id, verdict: self.released.append(
                (request_id, verdict)
            ),
            on_audit=lambda event, request_id, payload: self.audits.append(
                (event, request_id, payload)
            ),
        )
        self._lines = transport.read_lines()
        self._sent = 0
        self._fed = 0

    def send(self, line: bytes) -> bytes:
        self.port.send(line)
        self._sent += 1
        return line

    async def start(self) -> None:
        self.send(tick_line(self.device_t))
        await self.drain_rest()

    async def arm(
        self, request_id: str = RID, *, cmd_id: int = 1, relay_gated: bool = True
    ) -> None:
        self.supervisor.arm(request_id, relay_gated=relay_gated)
        await self.supervisor.send(ArmCommand(id=cmd_id, req=request_id))
        self.supervisor.track_pending(request_id)

    async def tick(self, seconds: int = 1, *, watchdog: bool = True) -> None:
        for _ in range(seconds):
            self.clock.advance(1.0)
            self.device_t += 1000
            self.send(tick_line(self.device_t, armed=True))
            if watchdog:
                await self.supervisor.check_watchdog()

    def press(self, *, after_ms: int = 0, req: str = RID) -> bytes:
        return self.send(_press_line(self.device_t + after_ms, req=req))

    def restart(self) -> None:
        self.send(_BOOT_LINE)
        self.device_t = 12

    async def drain_through(self, wanted: bytes) -> None:
        while True:
            line = await anext(self._lines)
            self._fed += 1
            await self.supervisor.feed_line(line)
            if line == wanted:
                return

    async def drain_rest(self) -> None:
        while self._fed < self._sent:
            self._fed += 1
            await self.supervisor.feed_line(await anext(self._lines))

    def frames(self, cmd: str) -> list[dict[str, object]]:
        decoded = [json.loads(frame.decode("ascii")) for frame in self.port.written]
        return [frame for frame in decoded if frame.get("cmd") == cmd]

    def closes(self) -> list[dict[str, object]]:
        return [frame for frame in self.frames("relay") if frame["closed"] is True]

    def recorded(self, event: AuditEvent) -> list[object]:
        return [payload for name, _, payload in self.audits if name == event]


def test_condition_5_rejects_a_press_handled_31_s_late_behind_unread_ticks() -> None:
    """R-1: the press waited unread while the device kept ticking behind it.

    The drain then handled it in wire order, before any of those ticks, so
    neither the time it was handled nor the last handled tick showed its age.
    The ticks that arrived meanwhile do.
    """

    async def scenario() -> None:
        rig = _WireRig()
        await rig.start()
        await rig.arm()
        await rig.tick()
        stale = rig.press()
        await rig.tick(31)
        assert rig.supervisor.healthy is True

        await rig.drain_through(stale)

        assert rig.resolves == []
        assert rig.closes() == []
        assert rig.recorded(AuditEvent.BUTTON) == []
        assert rig.recorded(AuditEvent.RESOLVED) == []

        await rig.drain_rest()
        rig.clock.advance(0.05)
        fresh = rig.press(after_ms=50)
        await rig.drain_through(fresh)

        assert rig.resolves == [(RID, Verdict.APPROVED, DecidedBy.HUMAN)]
        assert len(rig.closes()) == 1

    _run(scenario())


@pytest.mark.parametrize(
    ("late_s", "honoured"),
    [
        (0.0, True),
        (5.0, True),
        (28.5, True),
        (28.9, True),
        (29.0, False),
        (29.5, False),
        (30.0, False),
        (120.0, False),
    ],
)
def test_condition_5_bounds_how_late_a_press_may_be_handled(
    late_s: float, honoured: bool
) -> None:
    """Ordinary drain lag is not a denial; 30 s since the press is.

    The watchdog pinged when it saw the tick before the press, and the press
    follows that ping's ack on the wire. That ping vouches only from the
    frame written before it, the arm a second earlier, so the host can show
    the press younger than `late_s` plus that second. Under 30 s is honoured;
    30 s or more is refused.
    """

    async def scenario() -> None:
        rig = _WireRig()
        await rig.start()
        await rig.arm()
        await rig.tick()
        press = rig.press()
        whole = int(late_s)
        await rig.tick(whole)
        rig.clock.advance(late_s - whole)

        await rig.drain_through(press)

        if honoured:
            assert rig.resolves == [(RID, Verdict.APPROVED, DecidedBy.HUMAN)]
            assert len(rig.closes()) == 1
        else:
            assert rig.resolves == []
            assert rig.closes() == []

    _run(scenario())


def test_condition_5_rejects_a_press_that_waited_in_the_port_through_a_stall() -> None:
    """The loop stalled for 34 s, so no watchdog saw the ticks behind the press.

    After the stall the drain reached the press first. Ticks seen before the
    stall still pin the device clock to the host's.
    """

    async def scenario() -> None:
        rig = _WireRig()
        await rig.start()
        await rig.arm()
        await rig.tick(2)
        press = rig.press(after_ms=50)
        await rig.tick(34, watchdog=False)

        await rig.drain_through(press)

        assert rig.resolves == []
        assert rig.closes() == []

        await rig.drain_rest()
        await rig.supervisor.check_watchdog()
        assert rig.supervisor.healthy is True

    _run(scenario())


def test_condition_5_dates_a_press_that_no_watchdog_turn_ever_saw_coming() -> None:
    """Condition 5 must not depend on the watchdog having had a turn.

    The loop stalled straight after arming, so no tick was ever seen arriving
    before the drain reached the press. The ticks the drain took off the port
    with it are the newest device time there is.
    """

    async def scenario() -> None:
        rig = _WireRig()
        await rig.start()
        await rig.arm()
        await rig.tick(2, watchdog=False)
        press = rig.press(after_ms=50)
        await rig.tick(34, watchdog=False)

        await rig.drain_through(press)

        assert rig.resolves == []
        assert rig.closes() == []

    _run(scenario())


def test_condition_5_rejects_a_press_from_a_device_that_then_fell_silent() -> None:
    """No tick ever arrives after the press, and the loop stalls past 30 s.

    There is nothing newer to date the press against, but the tick seen just
    before it is enough. The silence itself is still Rule 5's to answer.
    """

    async def scenario() -> None:
        rig = _WireRig()
        await rig.start()
        await rig.arm()
        await rig.tick(2)
        press = rig.press(after_ms=50)
        rig.clock.advance(31.0)

        await rig.drain_through(press)

        assert rig.resolves == []
        assert rig.closes() == []

        rig.clock.advance(3.001)
        await rig.supervisor.check_watchdog()
        assert rig.released == [(RID, Verdict.LINK_LOST)]

    _run(scenario())


def test_condition_5_rejects_a_stale_press_when_the_device_restarted_after_it() -> None:
    """Ticks from after the restart cannot be compared with the press.

    The ticks seen before the restart still can, and the press is judged
    before the restart is reached in wire order, so they are still there.
    """

    async def scenario() -> None:
        rig = _WireRig()
        await rig.start()
        await rig.arm()
        await rig.tick()
        press = rig.press(after_ms=50)
        await rig.tick(31)
        rig.restart()
        await rig.tick(2)

        await rig.drain_through(press)

        assert rig.resolves == []
        assert rig.closes() == []

    _run(scenario())


def test_ticks_from_before_a_device_restart_do_not_age_a_later_press() -> None:
    """After an hour of uptime the restarted clock reads seconds again.

    Once the restart has been handled, a fresh press against a newly armed
    request must not look an hour old.
    """

    async def scenario() -> None:
        rig = _WireRig(device_t=3_600_100)
        await rig.start()
        await rig.arm()
        await rig.tick(3)
        rig.restart()
        await rig.tick(2)
        await rig.drain_rest()
        rig.supervisor.disarm()

        await rig.arm(OTHER, cmd_id=2)
        await rig.tick()
        press = rig.press(after_ms=50, req=OTHER)
        await rig.drain_through(press)

        assert rig.resolves == [(OTHER, Verdict.APPROVED, DecidedBy.HUMAN)]
        assert len(rig.closes()) == 1

    _run(scenario())


def test_a_stale_press_just_after_a_handled_restart_is_still_dated() -> None:
    """Handling the restart drops every sighting, including newer ones.

    The device had been up two seconds and its boot line was lost. The next
    request armed while the drain was still behind the restart, so its press
    passes condition 4, and the press then waited 31 s. When the drain reaches
    it every tick behind it has already been counted, so judging the press
    must sight the newest one again rather than wait for another to arrive.
    """

    async def scenario() -> None:
        rig = _WireRig()
        await rig.start()
        await rig.arm()
        await rig.tick(2)
        rig.device_t = 12
        await rig.tick(2)
        rig.supervisor.disarm()
        await rig.arm(OTHER, cmd_id=2)
        press = rig.press(after_ms=50, req=OTHER)
        await rig.tick(31)

        await rig.drain_through(press)

        assert rig.resolves == []
        assert rig.closes() == []

    _run(scenario())


@pytest.mark.parametrize("device_ms", [990, 1010])
def test_ticks_from_more_than_one_window_before_the_press_do_not_age_it(
    device_ms: int,
) -> None:
    """An hour on a device clock 1% off drifts 36 s from the host's.

    Dating a fresh press against a tick that old would refuse it. Only ticks
    within one window of the press count, where drift is a fraction of a
    second. The watchdog looks at the port every second, as the host loop
    does, so the tick just before the press bounds it.
    """

    async def scenario() -> None:
        rig = _WireRig()
        await rig.start()
        await rig.arm()
        for _ in range(3636):
            rig.clock.advance(1.0)
            rig.device_t += device_ms
            rig.send(tick_line(rig.device_t, armed=True))
            await rig.supervisor.check_watchdog()
            await rig.drain_rest()
        press = rig.press(after_ms=50)
        await rig.drain_through(press)

        assert rig.resolves == [(RID, Verdict.APPROVED, DecidedBy.HUMAN)]
        assert len(rig.closes()) == 1

    _run(scenario())


def test_a_press_after_an_hour_without_a_look_at_the_port_approves_nothing() -> None:
    """One tick seen after 3636 s with no look at the port, then a press.

    On a device clock 1% slow that press is fresh. On an accurate one the
    same lines are a press sent 35.95 s before it was judged, and the tick
    beside it could have waited out the whole gap. Nothing tells the two
    apart, so condition 5 cannot be shown to hold.
    """

    async def scenario() -> None:
        rig = _WireRig()
        await rig.start()
        await rig.arm()
        rig.clock.advance(3636.0)
        rig.device_t = 3_600_100
        rig.send(tick_line(rig.device_t, armed=True))
        press = rig.press(after_ms=50)

        await rig.drain_through(press)

        assert rig.resolves == []
        assert rig.closes() == []

    _run(scenario())


def test_a_port_that_fails_while_a_press_is_dated_enters_safe_state() -> None:
    """The press cannot be dated against a port that cannot be read."""

    async def scenario() -> None:
        rig = _WireRig()
        await rig.start()
        await rig.arm()
        await rig.tick()
        rig.port.error = OSError("serial port vanished")

        await rig.supervisor.feed_line(_press_line(rig.device_t + 50))

        assert rig.supervisor.healthy is False
        assert rig.recorded(AuditEvent.SAFE_STATE) == [
            {"reason": "serial_error", "armed": RID}
        ]
        assert rig.released == [(RID, Verdict.LINK_LOST)]
        assert rig.resolves == []
        assert rig.closes() == []

    _run(scenario())


def test_renewal_outlives_the_30_s_window_once_a_fresh_press_closed() -> None:
    """Condition 5 gates the close only; holding the contact is renewal's job."""

    async def scenario() -> None:
        rig = _WireRig()
        await rig.start()
        await rig.arm()
        await rig.tick()
        press = rig.press(after_ms=50)
        await rig.drain_through(press)
        assert len(rig.closes()) == 1

        await rig.tick(45)

        assert len(rig.frames("relay_renew")) == 15
        assert [f for f in rig.frames("relay") if f["closed"] is False] == []

    _run(scenario())


async def _stall_through_a_press(rig: _WireRig, *, relay_gated: bool = True) -> bytes:
    """Arm, watch five ticks arrive, then stall the loop 31 s before a press.

    Nothing reads the port again until a test drains it, so the last tick
    any look at the port saw is more than one window older than the press.
    """
    await rig.start()
    await rig.arm(relay_gated=relay_gated)
    await rig.tick(5)
    await rig.tick(31, watchdog=False)
    return rig.press(after_ms=50)


@pytest.mark.parametrize("relay_gated", [True, False])
@pytest.mark.parametrize("uptime_ms", [100, 100_100])
def test_a_stale_press_whose_later_ticks_are_from_a_restart_approves_nothing(
    relay_gated: bool, uptime_ms: int
) -> None:
    """The loop stalled from 31 s before the press to 31 s after it.

    The device restarted 1 s after the press, so every tick behind the press
    is on a new clock whose t is below the press's, which makes the press
    look younger than it is. The restart is only reached after the press in
    wire order. None of that is evidence the press is fresh.
    """

    async def scenario() -> None:
        rig = _WireRig(device_t=uptime_ms)
        press = await _stall_through_a_press(rig, relay_gated=relay_gated)
        await rig.tick(watchdog=False)
        rig.restart()
        await rig.tick(30, watchdog=False)

        await rig.drain_through(press)

        assert rig.resolves == []
        assert rig.closes() == []
        assert rig.recorded(AuditEvent.BUTTON) == []
        assert rig.recorded(AuditEvent.RESOLVED) == []

    _run(scenario())


@pytest.mark.parametrize("relay_gated", [True, False])
@pytest.mark.parametrize("ticks_after", [0, 1])
def test_a_stale_press_from_a_device_that_went_silent_in_a_stall_approves_nothing(
    relay_gated: bool, ticks_after: int
) -> None:
    """The loop stalled from 31 s before the press to 31 s after it.

    The device stopped ticking within a second of the press. The newest tick
    is first seen only when the loop resumes, so it can have been sent at
    any time in the 62 s stall and says nothing about when the press was.
    The silence itself is still Rule 5's to answer.
    """

    async def scenario() -> None:
        rig = _WireRig()
        press = await _stall_through_a_press(rig, relay_gated=relay_gated)
        await rig.tick(ticks_after, watchdog=False)
        rig.clock.advance(31.0 - ticks_after)

        await rig.drain_through(press)

        assert rig.resolves == []
        assert rig.closes() == []
        assert rig.recorded(AuditEvent.BUTTON) == []

        await rig.drain_rest()
        rig.clock.advance(3.001)
        await rig.supervisor.check_watchdog()
        assert rig.released == [(RID, Verdict.LINK_LOST)]
        assert rig.closes() == []

    _run(scenario())


@pytest.mark.parametrize("since_press_s", [40, 65, 66, 70])
def test_a_press_behind_a_lagging_drain_stays_stale_once_its_sightings_are_evicted(
    since_press_s: int,
) -> None:
    """The watchdog kept seeing ticks arrive while the drain fell behind.

    The device restarted 2 s after the press and kept ticking on its new
    clock until the sightings from the press's own boot, the oldest ones
    kept, were evicted. Evidence that is gone cannot vouch for the press.
    """

    async def scenario() -> None:
        rig = _WireRig(device_t=1_000_100)
        await rig.start()
        await rig.arm()
        await rig.tick(2)
        press = rig.press(after_ms=50)
        await rig.tick(2)
        rig.restart()
        await rig.tick(since_press_s - 2)
        assert rig.supervisor.healthy is True

        await rig.drain_through(press)

        assert rig.resolves == []
        assert rig.closes() == []
        assert rig.recorded(AuditEvent.BUTTON) == []

    _run(scenario())


def test_a_fresh_press_approves_once_the_loop_is_watching_again_after_a_stall() -> None:
    """Refusing a press nobody can date must not refuse the next one.

    After the stale press is refused the drain catches up and the watchdog
    sees the next tick arrive. A press just after it is dated by that tick.
    """

    async def scenario() -> None:
        rig = _WireRig()
        stale = await _stall_through_a_press(rig)
        await rig.tick(31, watchdog=False)

        await rig.drain_through(stale)
        assert rig.resolves == []

        await rig.drain_rest()
        await rig.tick()
        fresh = rig.press(after_ms=50)
        await rig.drain_through(fresh)

        assert rig.resolves == [(RID, Verdict.APPROVED, DecidedBy.HUMAN)]
        assert len(rig.closes()) == 1

    _run(scenario())


class _FirstArmAckLost(AutoAckTransport):
    """The first `arm` frame reaches the device but its ack never comes back."""

    def __init__(self) -> None:
        super().__init__()
        self.lost = False

    async def write(self, frame: bytes) -> Ack:
        payload = json.loads(frame.decode("ascii"))
        if payload.get("cmd") == "arm" and not self.lost:
            self.lost = True
            self.writes.append(frame)
            raise AckTimeout(f"command {payload['id']} was not acknowledged")
        return await super().write(frame)


def test_a_resent_arm_does_not_make_an_older_press_look_fresh() -> None:
    """The device armed on the first frame; only its ack was lost.

    A press can carry R from that first write on. Dating it from the resend
    40 s later would call a press sent 35 s ago 1 s old.
    """
    supervisor, transport, clock, resolves, _, _, _ = _make(
        transport=_FirstArmAckLost()
    )
    supervisor.arm(RID, relay_gated=True)
    _run(supervisor.on_event(_tick(t=100)))
    with pytest.raises(AckTimeout):
        _run(supervisor.send(ArmCommand(id=1, req=RID)))
    clock.advance(40.0)
    _run(supervisor.send(ArmCommand(id=2, req=RID)))

    _run(supervisor.on_event(_approve(t=5_100)))

    assert resolves == []
    assert _closes(transport) == []


class _PacedRig(_WireRig):
    """The device ticks on each whole host second; the host looks on its own beat.

    Host time is kept in whole milliseconds so the two beats never drift, and
    a frame the device sends at host time `h` ms carries `t = 100 + h`: the
    clocks agree. A look that lands on a tick's millisecond goes first, so a
    ping it writes is acked ahead of that tick, and the newest tick behind a
    press is seen as late as it can be.
    """

    def __init__(self, *, look_every_ms: int, stray_ack: bytes | None = None) -> None:
        super().__init__(stray_ack=stray_ack)
        self.now_ms = 0
        self._look_every_ms = look_every_ms

    async def run_to(
        self,
        until_ms: int,
        *,
        drain: bool,
        looks: bool = True,
        ticks: bool = True,
    ) -> None:
        """Ticks nothing drains stay in the port, behind whatever came before."""
        while True:
            look = self._next_look_after(self.now_ms) if looks else until_ms + 1
            tick = (self.now_ms // 1000 + 1) * 1000 if ticks else until_ms + 1
            step = min(look, tick)
            if step > until_ms:
                break
            self._at(step)
            if step == look:
                await self.supervisor.check_watchdog()
            if step == tick:
                self.device_t = 100 + step
                self.send(tick_line(self.device_t, armed=True))
                if drain:
                    await self.drain_rest()
        self._at(until_ms)

    def press_now(self) -> bytes:
        return self.send(_press_line(100 + self.now_ms))

    def _next_look_after(self, ms: int) -> int:
        return (ms // self._look_every_ms + 1) * self._look_every_ms

    def _at(self, ms: int) -> None:
        self.now_ms = ms
        self.clock.t = ms / 1000


def _refused(rig: _WireRig | _FifoRig | _LineRig) -> None:
    assert rig.resolves == []
    assert rig.closes() == []
    assert rig.recorded(AuditEvent.BUTTON) == []
    assert rig.recorded(AuditEvent.RESOLVED) == []


_PRESS_AT_MS = 40_050


@pytest.mark.parametrize("age_ms", [30_000, 30_500, 30_900])
def test_condition_5_refuses_a_30_s_press_when_the_host_looks_once_a_second(
    age_ms: int,
) -> None:
    """Later ticks waited unread behind the press; the watchdog saw each arrive.

    The newest was first seen when the press was judged, so the least age it
    gives is under 30 s. The last ping acked ahead of the press was written
    at the look 50 ms before it, so host time cannot show the press under
    30 s. A bound from the look before the tick, plus slack, let 30.9 s by.
    """

    async def scenario() -> None:
        rig = _PacedRig(look_every_ms=1000)
        await rig.start()
        await rig.arm()
        await rig.run_to(_PRESS_AT_MS, drain=True)
        press = rig.press_now()
        await rig.run_to(_PRESS_AT_MS + age_ms, drain=False)

        await rig.drain_through(press)

        _refused(rig)

    _run(scenario())


@pytest.mark.parametrize("age_ms", [30_000, 30_020, 30_040])
def test_condition_5_refuses_a_30_s_press_when_the_host_looks_every_50_ms(
    age_ms: int,
) -> None:
    """The production host loop looks at the port every 50 ms."""

    async def scenario() -> None:
        rig = _PacedRig(look_every_ms=50)
        await rig.start()
        await rig.arm()
        await rig.run_to(_PRESS_AT_MS, drain=True)
        press = rig.press_now()
        await rig.run_to(_PRESS_AT_MS + age_ms, drain=False)

        await rig.drain_through(press)

        _refused(rig)

    _run(scenario())


@pytest.mark.parametrize("look_every_ms", [1000, 50])
@pytest.mark.parametrize(
    ("after_tick_ms", "late_ms"), [(50, 0), (950, 0), (50, 5_000), (950, 5_000)]
)
def test_a_press_the_host_was_watching_for_is_still_honoured(
    look_every_ms: int, after_tick_ms: int, late_ms: int
) -> None:
    """Fail-closed must not mean a watched press goes unanswered.

    The arm was sent 40 s earlier, so only the ticks around the press can
    vouch for it, including when the drain falls 5 s behind.
    """

    async def scenario() -> None:
        rig = _PacedRig(look_every_ms=look_every_ms)
        await rig.start()
        await rig.arm()
        pressed_at = 40_000 + after_tick_ms
        await rig.run_to(pressed_at, drain=True)
        press = rig.press_now()
        await rig.run_to(pressed_at + late_ms, drain=False)

        await rig.drain_through(press)

        assert rig.resolves == [(RID, Verdict.APPROVED, DecidedBy.HUMAN)]
        assert len(rig.closes()) == 1

    _run(scenario())


@pytest.mark.parametrize("relay_gated", [True, False])
def test_condition_5_refuses_a_30_5_s_press_from_a_device_silent_through_a_stall(
    relay_gated: bool,
) -> None:
    """The loop stalled 62 s: 31.5 s before the press and 30.5 s after it.

    The device ticked into the port until the press, then fell silent. Ticks
    seen before the stall were sent 32.5 s or more before the press. Device
    time says how much more, and subtracting it leaves no room for the
    uncertainty in the look; host time alone puts the press past 30 s.
    """

    async def scenario() -> None:
        rig = _PacedRig(look_every_ms=1000)
        await rig.start()
        await rig.arm(relay_gated=relay_gated)
        await rig.run_to(41_000, drain=True)
        await rig.run_to(72_500, drain=False, looks=False)
        press = rig.press_now()
        await rig.run_to(103_000, drain=False, looks=False, ticks=False)

        await rig.drain_through(press)

        _refused(rig)

        await rig.drain_rest()
        rig.clock.advance(3.001)
        await rig.supervisor.check_watchdog()
        assert rig.released == [(RID, Verdict.LINK_LOST)]
        assert rig.closes() == []

    _run(scenario())


@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize("rate", [1.015, 1.02])
def test_a_fast_device_clock_cannot_vouch_for_a_45_s_press_after_an_hour_stall(
    rate: float, restart: bool
) -> None:
    """The device clock runs 1.5% or 2% fast through a 3600 s host stall.

    The press came 45 s before the stall ended. Its device time since the
    last tick seen before the stall overstates the host time by 54 s or
    more, which subtracted from the stall made the press look 28 s old. The
    device then fell silent, or restarted and ticked on its new clock.
    """

    async def scenario() -> None:
        rig = _WireRig()
        await rig.start()
        await rig.arm()

        def tick_at(k: int) -> float:
            return k / rate

        for k in range(1, 6):
            rig.clock.t = tick_at(k) - 0.04
            await rig.supervisor.check_watchdog()
            rig.clock.t = tick_at(k)
            rig.send(tick_line(100 + 1000 * k, armed=True))
            await rig.drain_rest()
        pressed_at = tick_at(5) - 0.04 + 3600 - 45
        k = 6
        while tick_at(k) < pressed_at:
            rig.send(tick_line(100 + 1000 * k, armed=True))
            k += 1
        press = rig.send(_press_line(100 + round(pressed_at * rate * 1000)))
        if restart:
            rig.send(_BOOT_LINE)
            for second in range(1, 45):
                rig.send(tick_line(12 + 1000 * second))
        rig.clock.t = pressed_at + 45

        await rig.drain_through(press)

        _refused(rig)

    _run(scenario())


@pytest.mark.parametrize("inflated_ms", [50_000, 361_400])
def test_an_inflated_press_t_cannot_make_a_45_s_press_look_fresh(
    inflated_ms: int,
) -> None:
    """A press that decodes with a corrupted `t` is no evidence of its own age.

    The watchdog saw every tick before and after the press arrive. Device
    time from the press frame would have cancelled the 45 s the host saw.
    """

    async def scenario() -> None:
        rig = _WireRig()
        await rig.start()
        await rig.arm()
        await rig.tick(2)
        press = rig.press(after_ms=50 + inflated_ms)
        await rig.tick(45)

        await rig.drain_through(press)

        _refused(rig)

    _run(scenario())


@pytest.mark.parametrize("skew_ms", [50_000, 361_400, -5_000])
def test_a_press_whose_t_contradicts_the_ticks_before_it_closes_nothing(
    skew_ms: int,
) -> None:
    """DESIGN F4 ignores a corrupted `req`; a corrupted `t` is no better.

    The press is judged at once, so host time alone would pass it. But the
    device cannot have counted 50 s, or 361 s, since a tick the host saw
    arrive a second ago, and its clock does not run backwards past the tick
    before the press. A consistent press straight after still approves.
    """

    async def scenario() -> None:
        rig = _WireRig()
        await rig.start()
        await rig.arm()
        await rig.tick(10)
        bad = rig.press(after_ms=50 + skew_ms)

        await rig.drain_through(bad)

        _refused(rig)

        rig.clock.advance(0.05)
        good = rig.press(after_ms=100)
        await rig.drain_through(good)

        assert rig.resolves == [(RID, Verdict.APPROVED, DecidedBy.HUMAN)]
        assert len(rig.closes()) == 1

    _run(scenario())


def test_pings_run_only_while_the_armed_request_waits() -> None:
    """Pings start once `arm` is acked and stop at the verdict.

    Renewal is not started early by them: it begins with the close, every
    3 s, exactly as before.
    """

    async def scenario() -> None:
        rig = _WireRig()
        await rig.start()
        await rig.tick(2)
        assert rig.frames("ping") == []

        await rig.arm()
        await rig.tick(3)
        assert len(rig.frames("ping")) == 3
        assert rig.frames("relay_renew") == []

        press = rig.press(after_ms=50)
        await rig.drain_through(press)
        assert len(rig.closes()) == 1
        await rig.tick(10)

        assert len(rig.frames("ping")) == 3
        assert len(rig.frames("relay_renew")) == 3

    _run(scenario())


_ACK_DEADLINE_MS = 100


def _ack_line(command_id: int) -> bytes:
    return json.dumps({"id": command_id, "ok": True}).encode("ascii") + b"\n"


class _FifoLink:
    """A device whose lines, acks included, reach the host in the order sent.

    Each line arrives `latency_ms` after the device sent it and never ahead
    of one sent before it, so latency delays an ack exactly as it delays an
    event. The device acks a command the instant it is written, except that
    with `ping_ack_delay_ms` set it answers pings that much later, past the
    deadline, and with `ping_acks_lost` set it never answers them. As in
    SerialTransport, acks are matched on id alone: a write takes the first
    ack line under its id that lands inside the 100 ms deadline, whichever
    frame the device sent it for, and otherwise raises, while its own ack
    still arrives in its turn. Every ack that arrives is reported by id, in
    arrival order, matched or not. Arrived lines wait, in order, until the
    host reads them. A line the device never sent can be landed at the host
    ahead of device lines still in transit, and one under the id of each
    frame in `extra_ack_on_write` lands the instant that frame is written.
    """

    def __init__(self, clock: Clock) -> None:
        self.clock = clock
        self.latency_ms = 0
        self.ping_ack_delay_ms = 0
        self.ping_acks_lost = False
        self.extra_ack_on_write: set[int] = set()
        self.writes: list[bytes] = []
        self.sent: list[bytes] = []
        self.late_acks = 0
        self.answered: list[int] = []
        self._ack_ids: list[int] = []
        self._acks_taken = 0
        self._scheduled: list[tuple[int, bytes]] = []
        self._in_flight: deque[tuple[int, bytes]] = deque()
        self._last_arrival_ms = 0
        self._arrived: deque[bytes] = deque()
        self._lines_arrived = 0
        self._places: dict[int, int] = {}
        self._ticks_arrived = 0
        self._newest_tick_t: int | None = None

    @property
    def connected(self) -> bool:
        return True

    def send(self, line: bytes) -> bytes:
        now_ms = self._now_ms()
        self._flush_scheduled(now_ms)
        self._put(now_ms, line)
        return line

    async def write(self, frame: bytes) -> Ack:
        self.writes.append(frame)
        payload = json.loads(frame.decode("ascii"))
        command_id = int(payload["id"])
        written_ms = self._now_ms()
        self._flush_scheduled(written_ms)
        if command_id in self.extra_ack_on_write:
            self.extra_ack_on_write.discard(command_id)
            self.inject_ack(command_id, at_ms=written_ms)
        if payload["cmd"] == "ping" and self.ping_acks_lost:
            pass
        elif payload["cmd"] == "ping" and self.ping_ack_delay_ms:
            sent_ms = written_ms + self.ping_ack_delay_ms
            self._scheduled.append((sent_ms, _ack_line(command_id)))
        else:
            self._put(written_ms, _ack_line(command_id))
        arrival_ms = self._first_arrival_of_ack(command_id)
        if arrival_ms is None or arrival_ms - written_ms >= _ACK_DEADLINE_MS:
            self.late_acks += 1
            raise AckTimeout(f"command {command_id} was not acknowledged")
        self._take_arrived(until_ms=arrival_ms)
        self.answered.append(command_id)
        return Ack(command_id, True)

    async def read_lines(self) -> AsyncIterator[bytes]:
        while (line := self.next_arrived()) is not None:
            yield line

    def poll_ticks(self) -> int:
        self._take_arrived()
        return self._ticks_arrived

    def newest_tick_t(self) -> int | None:
        return self._newest_tick_t

    def lines_before_ack(self, command_id: int) -> int | None:
        return self._places.get(command_id)

    def take_acks(self) -> dict[int, int]:
        taken = Counter(self._ack_ids[self._acks_taken :])
        self._acks_taken = len(self._ack_ids)
        return dict(taken)

    def close(self) -> None:
        return None

    def rewrite_in_flight_ack(self, command_id: int, as_id: int) -> None:
        """Corrupt one ack in transit into another id, still valid JSON."""
        for index, (arrival_ms, line) in enumerate(self._in_flight):
            decoded = decode(line)
            if isinstance(decoded, Ack) and decoded.id == command_id:
                self._in_flight[index] = (arrival_ms, _ack_line(as_id))
                return
        raise AssertionError(f"no ack for {command_id} is in flight")

    def inject_ack(self, command_id: int, *, at_ms: int) -> None:
        """Land an ack line the device never sent at the host at `at_ms`.

        It queues behind lines that have already arrived by then but ahead of
        any device line still in transit, the way a line corrupted or forged
        near the host would.
        """
        index = sum(1 for arrival_ms, _ in self._in_flight if arrival_ms <= at_ms)
        self._in_flight.insert(index, (at_ms, _ack_line(command_id)))

    def next_arrived(self) -> bytes | None:
        self._take_arrived()
        return self._arrived.popleft() if self._arrived else None

    def last_ping_ack(self) -> bytes:
        frame = next(
            frame
            for frame in reversed(self.writes)
            if json.loads(frame.decode("ascii"))["cmd"] == "ping"
        )
        return _ack_line(int(json.loads(frame.decode("ascii"))["id"]))

    def _now_ms(self) -> int:
        return round(self.clock.t * 1000)

    def _put(self, sent_ms: int, line: bytes) -> int:
        arrival_ms = max(sent_ms + self.latency_ms, self._last_arrival_ms)
        self._last_arrival_ms = arrival_ms
        self._in_flight.append((arrival_ms, line))
        self.sent.append(line)
        return arrival_ms

    def _first_arrival_of_ack(self, command_id: int) -> int | None:
        for arrival_ms, line in self._in_flight:
            decoded = decode(line)
            if isinstance(decoded, Ack) and decoded.id == command_id:
                return arrival_ms
        return None

    def _flush_scheduled(self, until_ms: int) -> None:
        due = sorted(item for item in self._scheduled if item[0] <= until_ms)
        self._scheduled = [item for item in self._scheduled if item[0] > until_ms]
        for sent_ms, line in due:
            self._put(sent_ms, line)

    def _take_arrived(self, *, until_ms: int | None = None) -> None:
        now_ms = self._now_ms()
        self._flush_scheduled(now_ms)
        horizon = now_ms if until_ms is None else max(now_ms, until_ms)
        while self._in_flight and self._in_flight[0][0] <= horizon:
            _, line = self._in_flight.popleft()
            decoded = decode(line)
            if isinstance(decoded, Ack):
                self._places[decoded.id] = self._lines_arrived
                self._ack_ids.append(decoded.id)
                continue
            self._lines_arrived += 1
            if isinstance(decoded, TickEvent):
                self._ticks_arrived += 1
                self._newest_tick_t = decoded.t
            self._arrived.append(line)


class _FifoRig:
    """A host loop and a device on a `_FifoLink`, in whole host milliseconds.

    The device ticks on each whole host second with `t = 100 + ms`, so the
    two clocks agree, and the host looks every `look_every_ms`, which the
    production loop does every 50 ms. A look on a tick's millisecond goes
    first. With `drain`, every arrived line is handled at each step, as
    `serve_link` does; without it, lines wait on the host in order.
    """

    def __init__(
        self, *, look_every_ms: int = 50, stray_ack: bytes | None = None
    ) -> None:
        self.clock = Clock()
        self.link = _FifoLink(self.clock)
        if stray_ack is not None:
            self.link.send(stray_ack)
            self.link.poll_ticks()
        self.resolves: list[tuple[str, str, str]] = []
        self.released: list[tuple[str, str]] = []
        self.audits: list[tuple[str, str | None, object]] = []
        self.supervisor = Supervisor(
            self.link,
            clock=self.clock,
            on_resolve=lambda request_id, verdict, decided_by: self.resolves.append(
                (request_id, verdict, decided_by)
            ),
            on_resolve_pending=lambda request_id, verdict: self.released.append(
                (request_id, verdict)
            ),
            on_audit=lambda event, request_id, payload: self.audits.append(
                (event, request_id, payload)
            ),
        )
        self.now_ms = 0
        self._look_every_ms = look_every_ms

    async def start(self, *, relay_gated: bool) -> None:
        """One tick, then `arm` at host time 0 on a prompt line."""
        self.link.send(tick_line(100))
        await self.drain_rest()
        self.supervisor.arm(RID, relay_gated=relay_gated)
        await self.supervisor.send(ArmCommand(id=1, req=RID))
        self.supervisor.track_pending(RID)

    async def run_to(
        self, until_ms: int, *, drain: bool, looks: bool = True, ticks: bool = True
    ) -> None:
        while True:
            look = self._next_look_after(self.now_ms) if looks else until_ms + 1
            tick = (self.now_ms // 1000 + 1) * 1000 if ticks else until_ms + 1
            step = min(look, tick)
            if step > until_ms:
                break
            self.at(step)
            if step == look:
                await self.supervisor.check_watchdog()
            if step == tick:
                self.link.send(tick_line(100 + step, armed=True))
            if drain:
                await self.drain_rest()
        self.at(until_ms)

    async def run_to_ping(self, after_ms: int) -> int:
        """Drain look by look until a ping is written at or after `after_ms`.

        Float host time can put a ping one look later than 500 ms after the
        last, so its time is found, not assumed.
        """
        await self.run_to(after_ms - 1, drain=True)
        written = len(self.pings())
        while len(self.pings()) == written:
            await self.run_to(self._next_look_after(self.now_ms), drain=True)
        return self.now_ms

    def at(self, ms: int) -> None:
        self.now_ms = ms
        self.clock.t = ms / 1000

    async def look(self) -> None:
        await self.supervisor.check_watchdog()

    def press_now(self) -> bytes:
        return self.link.send(_press_line(100 + self.now_ms))

    async def drain_through(self, wanted: bytes) -> None:
        while True:
            line = self.link.next_arrived()
            assert line is not None, "the line has not reached the host yet"
            await self.supervisor.feed_line(line)
            if line == wanted:
                return

    async def drain_rest(self) -> None:
        while (line := self.link.next_arrived()) is not None:
            await self.supervisor.feed_line(line)

    def closes(self) -> list[dict[str, object]]:
        decoded = [json.loads(frame.decode("ascii")) for frame in self.link.writes]
        return [f for f in decoded if f.get("cmd") == "relay" and f["closed"] is True]

    def pings(self) -> list[bytes]:
        return [
            frame
            for frame in self.link.writes
            if json.loads(frame.decode("ascii"))["cmd"] == "ping"
        ]

    def recorded(self, event: AuditEvent) -> list[object]:
        return [payload for name, _, payload in self.audits if name == event]

    def _next_look_after(self, ms: int) -> int:
        return (ms // self._look_every_ms + 1) * self._look_every_ms


@pytest.mark.parametrize("relay_gated", [True, False])
def test_a_press_30_1_s_old_on_a_line_lagging_400_ms_approves_nothing(
    relay_gated: bool,
) -> None:
    """Every line, acks included, lags 400 ms from 31 s before the press.

    The press is judged 30.1 s after the device sent it. The tick before it
    arrived 400 ms after it was sent, so the look before that tick, less a
    100 ms transit no spec names, made the press look 29.9 s old and closed
    the relay, or minted approved/human with no close. Every ping in the lag
    misses its ack deadline, and the last one acked on time was written 61 s
    before the press is judged, so nothing shows the press under 30 s.
    """

    async def scenario() -> None:
        rig = _FifoRig()
        await rig.start(relay_gated=relay_gated)
        await rig.run_to(_PRESS_AT_MS - 31_000, drain=True)
        rig.link.latency_ms = 400
        await rig.run_to(_PRESS_AT_MS, drain=True)
        press = rig.press_now()
        await rig.run_to(_PRESS_AT_MS + 30_100, drain=False)

        await rig.drain_through(press)

        _refused(rig)
        assert rig.link.late_acks > 0
        assert rig.supervisor.healthy is True
        assert rig.released == []

    _run(scenario())


@pytest.mark.parametrize("relay_gated", [True, False])
@pytest.mark.parametrize("look_every_ms", [50, 1000])
@pytest.mark.parametrize("after_tick_ms", [50, 950])
def test_a_watched_press_28_s_old_on_a_prompt_line_is_still_honoured(
    relay_gated: bool, look_every_ms: int, after_tick_ms: int
) -> None:
    """The drain falls 28 s behind a press on a healthy local link.

    The arm is 40 s old, so only a ping can vouch. The newest ping acked
    ahead of the press was written at most one look and one ping interval
    before it, well inside the 2 s left of the window.
    """

    async def scenario() -> None:
        rig = _PacedRig(look_every_ms=look_every_ms)
        await rig.start()
        await rig.arm(relay_gated=relay_gated)
        pressed_at = 40_000 + after_tick_ms
        await rig.run_to(pressed_at, drain=True)
        press = rig.press_now()
        await rig.run_to(pressed_at + 28_000, drain=False)

        await rig.drain_through(press)

        assert rig.resolves == [(RID, Verdict.APPROVED, DecidedBy.HUMAN)]
        assert len(rig.closes()) == (1 if relay_gated else 0)

    _run(scenario())


@pytest.mark.parametrize("relay_gated", [True, False])
def test_a_fresh_press_approves_while_every_ping_ack_is_late(
    relay_gated: bool,
) -> None:
    """The device answers pings 150 ms late; everything else is prompt.

    No late ack vouches, and none is a fault either: no ping timeout escapes,
    the supervisor stays healthy, and nothing enters the safe state. A press
    10 s after the arm is vouched for by the arm.
    """

    async def scenario() -> None:
        rig = _FifoRig()
        await rig.start(relay_gated=relay_gated)
        rig.link.ping_ack_delay_ms = 150
        await rig.run_to(10_050, drain=True)
        assert len(rig.pings()) == rig.link.late_acks > 10

        press = rig.press_now()
        await rig.drain_through(press)

        assert rig.resolves == [(RID, Verdict.APPROVED, DecidedBy.HUMAN)]
        assert len(rig.closes()) == (1 if relay_gated else 0)
        assert rig.supervisor.healthy is True
        assert rig.recorded(AuditEvent.SAFE_STATE) == []
        assert rig.released == []

    _run(scenario())


async def _stall_after_watching_to_10_s(rig: _FifoRig, until_ms: int) -> None:
    """Watch to 10 s, then the loop stalls while the device keeps ticking.

    By `until_ms` the arm and every ping acked so far are over 30 s old.
    """
    await rig.start(relay_gated=True)
    await rig.run_to(10_000, drain=True)
    await rig.run_to(until_ms, drain=False, looks=False)


def test_a_ping_acked_after_the_press_does_not_vouch_for_it() -> None:
    """The loop resumes 100 ms after the press and pings at once.

    That ping's ack follows the press on the wire, so it says nothing about
    when the press was sent. The press is refused, though it is 200 ms old.
    """

    async def scenario() -> None:
        rig = _FifoRig()
        await _stall_after_watching_to_10_s(rig, 40_900)
        press = rig.press_now()
        rig.at(41_000)
        await rig.look()
        ack = rig.link.last_ping_ack()
        rig.at(41_100)

        await rig.drain_through(press)

        assert rig.link.sent.index(press) < rig.link.sent.index(ack)
        _refused(rig)

    _run(scenario())


def test_a_ping_acked_just_before_the_press_vouches_for_it() -> None:
    """The loop resumes and pings twice, and the press follows the second's ack.

    The second ping vouches from the first, written 500 ms before it, so the
    press is shown younger than the 600 ms since, though the arm and every
    ping before the stall are 31 s old.
    """

    async def scenario() -> None:
        rig = _FifoRig()
        await _stall_after_watching_to_10_s(rig, 41_000)
        await rig.look()
        rig.at(41_500)
        await rig.look()
        ack = rig.link.last_ping_ack()
        rig.at(41_520)
        press = rig.press_now()
        rig.at(41_600)

        await rig.drain_through(press)

        assert rig.link.sent.index(ack) < rig.link.sent.index(press)
        assert rig.resolves == [(RID, Verdict.APPROVED, DecidedBy.HUMAN)]
        assert len(rig.closes()) == 1

    _run(scenario())


def test_the_first_ping_after_a_stall_vouches_only_from_the_frame_before_it() -> None:
    """The loop resumes after 31 s and pings once; the press follows its ack.

    That ack is the ping's own and the press is 80 ms old. But acks match on
    id alone, and one line the device never sent, landing as the ping is
    written, looks the same while the press could still be in transit from
    before the stall (the stall cases of
    `test_one_extra_ack_under_the_id_of_the_ping_being_written_dates_nothing_later`).
    So the ping shows the press younger only than the frame written before
    it, the last ping before the stall, and with the arm as old nothing shows
    the press under 30 s. It is refused; the next ping, 500 ms on, vouches.
    """

    async def scenario() -> None:
        rig = _FifoRig()
        await _stall_after_watching_to_10_s(rig, 41_000)
        await rig.look()
        ack = rig.link.last_ping_ack()
        rig.at(41_020)
        press = rig.press_now()
        rig.at(41_100)

        await rig.drain_through(press)

        assert rig.link.sent.index(ack) < rig.link.sent.index(press)
        _refused(rig)
        assert rig.supervisor.healthy is True

    _run(scenario())


def test_a_ping_whose_ack_came_late_never_vouches_even_ahead_of_the_press() -> None:
    """As above, but every line now lags 150 ms, so the ping's ack is late.

    It still arrives ahead of the press. A late ack proves nothing, so the
    press is refused, though it is 200 ms old, rather than let a slow line
    stand in for a fast one.
    """

    async def scenario() -> None:
        rig = _FifoRig()
        await _stall_after_watching_to_10_s(rig, 41_000)
        rig.link.latency_ms = 150
        await rig.look()
        ack = rig.link.last_ping_ack()
        rig.at(41_200)
        press = rig.press_now()
        rig.at(41_400)

        await rig.drain_through(press)

        assert rig.link.sent.index(ack) < rig.link.sent.index(press)
        assert rig.link.late_acks == 1
        _refused(rig)
        assert rig.supervisor.healthy is True

    _run(scenario())


class _PlacingTransport(AutoAckTransport):
    """Acks in time, placing each ack after every line the test has fed.

    An id in `late` has its next ack miss the deadline and land after it.
    """

    def __init__(self) -> None:
        super().__init__()
        self.late: set[int] = set()
        self.lines = 0

    async def write(self, frame: bytes) -> Ack:
        command_id = int(json.loads(frame.decode("ascii"))["id"])
        if command_id in self.late:
            self.late.discard(command_id)
            self.writes.append(frame)
            self.acked.append(command_id)
            raise AckTimeout(f"command {command_id} was not acknowledged")
        return await super().write(frame)

    def lines_before_ack(self, command_id: int) -> int | None:
        return self.lines


def _first_ping_id() -> int:
    probe = AutoAckTransport()
    supervisor = Supervisor(probe, clock=Clock())
    supervisor.arm(RID)
    _run(supervisor.send(ArmCommand(id=1, req=RID)))
    _run(supervisor.tick_cycle())
    return int(json.loads(probe.writes[-1].decode("ascii"))["id"])


@pytest.mark.parametrize("reused", [False, True])
def test_a_ping_under_an_id_whose_ack_was_once_late_never_vouches(
    reused: bool,
) -> None:
    """Acks are matched on id alone, so a late one may answer a later frame.

    An earlier command timed out under the id the first ping then takes. An
    ack under that id could still be on its way and be taken for the ping's,
    placing a ping written now ahead of a press sent long before. That
    command's own ack lands late, so nothing is owed when the ping is written
    and only the late id stops it vouching. The arm is 40 s old, so the ping
    is the only thing that could vouch, from the LED frame written just
    before it.
    """
    ping_id = _first_ping_id()

    async def scenario() -> None:
        clock = Clock()
        transport = _PlacingTransport()
        resolves: list[tuple[str, str, str]] = []
        supervisor = Supervisor(
            transport,
            clock=clock,
            on_resolve=lambda request_id, verdict, decided_by: resolves.append(
                (request_id, verdict, decided_by)
            ),
        )

        async def feed(line: bytes) -> None:
            transport.lines += 1
            await supervisor.feed_line(line)

        await feed(tick_line(100))
        supervisor.arm(RID, relay_gated=False)
        await supervisor.send(ArmCommand(id=1, req=RID))
        if reused:
            transport.late = {ping_id}
            with pytest.raises(AckTimeout):
                await supervisor.send(LedCommand(id=ping_id, state=LedState.RED))
        clock.advance(40.0)
        await supervisor.send(LedCommand(id=2, state=LedState.AMBER))
        await feed(tick_line(40_100, armed=True))
        assert json.loads(transport.writes[-1].decode("ascii")) == {
            "id": ping_id,
            "cmd": "ping",
        }
        clock.advance(0.05)
        await feed(_press_line(40_150))

        if reused:
            assert resolves == []
        else:
            assert resolves == [(RID, Verdict.APPROVED, DecidedBy.HUMAN)]

    _run(scenario())


def _ping_id(frame: bytes) -> int:
    return int(json.loads(frame.decode("ascii"))["id"])


@pytest.mark.parametrize("rewrite", [True, False])
@pytest.mark.parametrize("relay_gated", [True, False])
def test_a_late_ping_ack_rewritten_to_the_next_ping_id_vouches_for_nothing(
    relay_gated: bool, rewrite: bool
) -> None:
    """D1: acks match on id alone, so a late one can pass for a later ping's.

    From 31 s before the press every line lags 550 ms, so each ping misses
    its deadline and its ack lands inside the next ping's 100 ms wait. The
    last ping before the press has that ack's id rewritten in transit to the
    next ping's, still valid JSON. The device sent it before the press, so it
    precedes the press on the wire, but the next ping was written after the
    press. Taken as that ping's ack, it made a press judged 30.1 s after the
    device sent it look 29.6 s old: approved/human, and, relay-gated, a
    close. Without the rewrite the next ping times out and nothing vouches.
    """

    async def scenario() -> None:
        rig = _FifoRig()
        await rig.start(relay_gated=relay_gated)
        await rig.run_to(_PRESS_AT_MS - 31_000, drain=True)
        rig.link.latency_ms = 550
        await rig.run_to(_PRESS_AT_MS, drain=True)
        press = rig.press_now()
        last = _ping_id(rig.pings()[-1])
        if rewrite:
            rig.link.rewrite_in_flight_ack(last, last + 1)
        await rig.run_to(_PRESS_AT_MS + 30_100, drain=False)

        await rig.drain_through(press)

        assert (last + 1 in rig.link.answered) is rewrite
        _refused(rig)
        assert rig.supervisor.healthy is True
        assert rig.released == []

    _run(scenario())


@pytest.mark.parametrize("relay_gated", [True, False])
@pytest.mark.parametrize("look_every_ms", [50, 1000])
def test_a_watched_press_25_s_old_on_a_prompt_line_is_still_honoured(
    relay_gated: bool, look_every_ms: int
) -> None:
    """Refusing a press 25 s old on a healthy local link is not acceptable.

    As in the 28 s case, the arm is 40 s old and a ping acked ahead of the
    press vouches. No ack was ever late, so none was owed when it was written.
    """

    async def scenario() -> None:
        rig = _PacedRig(look_every_ms=look_every_ms)
        await rig.start()
        await rig.arm(relay_gated=relay_gated)
        await rig.run_to(_PRESS_AT_MS, drain=True)
        press = rig.press_now()
        await rig.run_to(_PRESS_AT_MS + 25_000, drain=False)

        await rig.drain_through(press)

        assert rig.resolves == [(RID, Verdict.APPROVED, DecidedBy.HUMAN)]
        assert len(rig.closes()) == (1 if relay_gated else 0)

    _run(scenario())


@pytest.mark.parametrize("relay_gated", [True, False])
def test_pings_vouch_again_once_every_late_ack_has_landed(relay_gated: bool) -> None:
    """A late ack is no fault, and once it has landed nothing is owed.

    The device answers pings 150 ms late for the first 5 s, then promptly.
    Each late ack still arrives before the next ping is written, so no ack is
    on its way that could pass for a later ping's. The arm is 40 s old, so
    the watched press 28 s old is honoured only because such a ping vouches.
    """

    async def scenario() -> None:
        rig = _FifoRig()
        await rig.start(relay_gated=relay_gated)
        rig.link.ping_ack_delay_ms = 150
        await rig.run_to(5_000, drain=True)
        assert rig.link.late_acks > 0
        rig.link.ping_ack_delay_ms = 0
        await rig.run_to(_PRESS_AT_MS, drain=True)
        press = rig.press_now()
        await rig.run_to(_PRESS_AT_MS + 28_000, drain=False)

        await rig.drain_through(press)

        assert rig.resolves == [(RID, Verdict.APPROVED, DecidedBy.HUMAN)]
        assert len(rig.closes()) == (1 if relay_gated else 0)
        assert rig.supervisor.healthy is True
        assert rig.recorded(AuditEvent.SAFE_STATE) == []

    _run(scenario())


@pytest.mark.parametrize(
    ("pressed_at_ms", "judged_after_ms", "honoured"),
    [(10_050, 0, True), (_PRESS_AT_MS, 28_000, True), (_PRESS_AT_MS, 30_000, False)],
)
def test_a_ping_ack_that_never_lands_still_lets_later_pings_vouch(
    pressed_at_ms: int, judged_after_ms: int, honoured: bool
) -> None:
    """The device never answers the pings of the first second, then is prompt.

    The host cannot tell a lost ack from one still on its way, and one on
    its way could yet pass for a later ping's, so those pings stay owed for
    good. Refusing every later press more than 30 s after the arm for that is
    not acceptable: each later ping vouches from one frame further back for
    each one owed. That is no fault: nothing enters the safe state. A press
    10 s after the arm is vouched for by the arm, a watched press 28.0 s old,
    40 s after the arm, by a ping, and one 30.0 s old is refused.
    """

    async def scenario() -> None:
        rig = _FifoRig()
        await rig.start(relay_gated=True)
        rig.link.ping_acks_lost = True
        await rig.run_to(1_000, drain=True)
        assert rig.link.late_acks > 0
        rig.link.ping_acks_lost = False
        await rig.run_to(pressed_at_ms, drain=True)
        press = rig.press_now()
        await rig.run_to(pressed_at_ms + judged_after_ms, drain=False)

        await rig.drain_through(press)

        if honoured:
            assert rig.resolves == [(RID, Verdict.APPROVED, DecidedBy.HUMAN)]
            assert len(rig.closes()) == 1
        else:
            _refused(rig)
        assert rig.supervisor.healthy is True
        assert rig.recorded(AuditEvent.SAFE_STATE) == []

    _run(scenario())


@pytest.mark.parametrize("relay_gated", [True, False])
def test_an_ack_late_from_before_the_arm_cannot_vouch_through_the_arm(
    relay_gated: bool,
) -> None:
    """Two rewrites carry a late ack across the arm, and nothing times out after.

    Every line lags 550 ms. An LED frame written before the arm misses its
    deadline. Its ack, rewritten to the arm's id, lands inside the arm's wait
    and is taken as the arm's. The arm's own ack, rewritten to the first
    ping's id, lands inside that ping's wait, ahead of a press sent before
    the ping was written. No timeout follows the arm, so forgetting timeouts
    at each arm would let that ping make a press 30.1 s old look 29.6 s old.
    The arm's own ack was still owed when the ping was written, so it is not.
    """
    ping_id = _first_ping_id()

    async def scenario() -> None:
        rig = _FifoRig()
        rig.link.send(tick_line(100))
        await rig.drain_rest()
        rig.link.latency_ms = 550
        with pytest.raises(AckTimeout):
            await rig.supervisor.send(LedCommand(id=1, state=LedState.AMBER))
        rig.at(500)
        rig.supervisor.arm(RID, relay_gated=relay_gated)
        rig.link.rewrite_in_flight_ack(1, 2)
        await rig.supervisor.send(ArmCommand(id=2, req=RID))
        rig.supervisor.track_pending(RID)
        rig.at(510)
        press = rig.press_now()
        rig.at(1_000)
        rig.link.rewrite_in_flight_ack(2, ping_id)
        await rig.look()
        assert rig.link.answered == [2, ping_id]
        await rig.run_to(510 + 30_100, drain=False)

        await rig.drain_through(press)

        _refused(rig)
        assert rig.supervisor.healthy is True
        assert rig.released == []

    _run(scenario())


_LEFTOVER_ACK = _ack_line(60_000)
"""An ack from an earlier host process, under the first id the Supervisor uses."""


@pytest.mark.parametrize("rewrite", [True, False])
@pytest.mark.parametrize("extra", ["before_supervisor", "nothing_owed", "ack_owed"])
@pytest.mark.parametrize("relay_gated", [True, False])
def test_an_extra_ack_line_cannot_let_a_rewritten_late_ping_ack_vouch(
    relay_gated: bool, extra: str, rewrite: bool
) -> None:
    """R2: one ack line answers none of this Supervisor's frames.

    It is taken off the port before the Supervisor exists, as the broker's
    boot wait does; or it arrives on the prompt link while nothing is owed;
    or it arrives in the lag while a ping's ack is still on its way. Then the
    D1 timeline: every line lags 550 ms, and the last ping's ack before the
    press is rewritten to the next ping's id. Counting acks against frames
    let the extra line stand in for the late ack still owed, so the next ping
    vouched, and a press judged 30.1 s after the device sent it looked 29.6 s
    old: approved/human and, relay-gated, a close. No line has come back
    under the late ping's own id, so its ack stays owed and nothing vouches.
    """

    async def scenario() -> None:
        stray = _LEFTOVER_ACK if extra == "before_supervisor" else None
        rig = _FifoRig(stray_ack=stray)
        await rig.start(relay_gated=relay_gated)
        if extra == "nothing_owed":
            await rig.run_to(5_000, drain=True)
            rig.link.send(_ack_line(1))
        await rig.run_to(_PRESS_AT_MS - 31_000, drain=True)
        rig.link.latency_ms = 550
        if extra == "ack_owed":
            await rig.run_to(_PRESS_AT_MS - 10_000, drain=True)
            rig.link.send(_ack_line(1))
        await rig.run_to(_PRESS_AT_MS, drain=True)
        press = rig.press_now()
        last = _ping_id(rig.pings()[-1])
        if rewrite:
            rig.link.rewrite_in_flight_ack(last, last + 1)
        await rig.run_to(_PRESS_AT_MS + 30_100, drain=False)

        await rig.drain_through(press)

        assert (last + 1 in rig.link.answered) is rewrite
        _refused(rig)
        assert rig.supervisor.healthy is True
        assert rig.released == []

    _run(scenario())


@pytest.mark.parametrize("relay_gated", [True, False])
@pytest.mark.parametrize("judged_after_ms", [0, 25_000, 28_000])
@pytest.mark.parametrize("stray_ack", [None, _LEFTOVER_ACK], ids=["fresh", "leftover"])
def test_an_ack_left_on_the_port_before_the_supervisor_leaves_pings_vouching(
    stray_ack: bytes | None, judged_after_ms: int, relay_gated: bool
) -> None:
    """The broker's boot wait reads the port before the Supervisor exists.

    An ack taken off then answers none of the Supervisor's frames, and its id
    is the one the Supervisor's first ping takes. Counted against its frames,
    it made every ping on a healthy local link look as if an ack were owed,
    so none vouched, and a press 40 s after the arm was refused whether
    judged at once, 25 s or 28 s after the device sent it. A fresh link with
    no such ack approves all three as well.
    """

    async def scenario() -> None:
        rig = _PacedRig(look_every_ms=50, stray_ack=stray_ack)
        await rig.start()
        await rig.arm(relay_gated=relay_gated)
        await rig.run_to(_PRESS_AT_MS, drain=True)
        press = rig.press_now()
        await rig.run_to(_PRESS_AT_MS + judged_after_ms, drain=False)

        await rig.drain_through(press)

        assert rig.resolves == [(RID, Verdict.APPROVED, DecidedBy.HUMAN)]
        assert len(rig.closes()) == (1 if relay_gated else 0)

    _run(scenario())


@pytest.mark.parametrize(
    ("pressed_at_ms", "judged_after_ms", "honoured"),
    [(10_050, 0, True), (_PRESS_AT_MS, 28_000, True), (_PRESS_AT_MS, 30_000, False)],
)
def test_an_ack_back_under_an_id_nothing_awaits_leaves_its_frame_owed(
    pressed_at_ms: int, judged_after_ms: int, honoured: bool
) -> None:
    """One late ping ack comes back rewritten to an id no frame is owed under.

    That line cannot be told from an extra ack arriving while the ping's own
    is still on its way, so the ping's ack stays owed for good, as a lost one
    does, and every later ping vouches from one frame further back. That is
    no fault: nothing enters the safe state. The arm vouches for a press 10 s
    after it, a ping for a watched press 28.0 s old, 40 s after the arm, and
    one 30.0 s old is refused.
    """

    async def scenario() -> None:
        rig = _FifoRig()
        await rig.start(relay_gated=True)
        await rig.run_to(1_000, drain=True)
        rig.link.latency_ms = 550
        await rig.run_to(1_050, drain=True)
        rig.link.rewrite_in_flight_ack(_ping_id(rig.pings()[-1]), 7)
        rig.link.latency_ms = 0
        await rig.run_to(pressed_at_ms, drain=True)
        press = rig.press_now()
        await rig.run_to(pressed_at_ms + judged_after_ms, drain=False)

        await rig.drain_through(press)

        assert rig.link.late_acks == 1
        if honoured:
            assert rig.resolves == [(RID, Verdict.APPROVED, DecidedBy.HUMAN)]
            assert len(rig.closes()) == 1
        else:
            _refused(rig)
        assert rig.supervisor.healthy is True
        assert rig.recorded(AuditEvent.SAFE_STATE) == []

    _run(scenario())


_LAST_PING_AFTER_MS = 50_000
"""The last ping before the press is the first at or after this, 50 s past the arm."""


async def _lag_link(rig: _FifoRig, latency_ms: int) -> None:
    """From 2 s after the arm, raise every line's lag to `latency_ms`.

    Each step adds at most a second, so ticks still arrive within the 3 s
    Rule 5 allows: the link is slow, not lost. By the time a press after
    `_LAST_PING_AFTER_MS` is judged, every tick sighting the Supervisor still
    keeps is lagged too, so none of them shows the press 30 s old.
    """
    await rig.run_to(2_000, drain=True)
    while rig.link.latency_ms < latency_ms:
        rig.link.latency_ms = min(rig.link.latency_ms + 1_000, latency_ms)
        await rig.run_to(rig.now_ms + 1_000, drain=True)


async def _resume_after_stall(rig: _FifoRig, last_ping_ms: int, stall_s: int) -> int:
    """No look for `stall_s` beyond one ping interval, then one look that pings.

    The look lands 550 ms plus the stall after the last ping, so the next
    ping is due there whatever float host time makes of 500 ms. The device
    keeps ticking throughout and nothing is drained.
    """
    resume_ms = last_ping_ms + 550 + stall_s * 1_000
    await rig.run_to(resume_ms - 1, drain=False, looks=False)
    written = len(rig.pings())
    await rig.run_to(resume_ms, drain=False)
    assert len(rig.pings()) == written + 1
    return resume_ms


@pytest.mark.parametrize("stall_s", [0, 2, 5])
@pytest.mark.parametrize("relay_gated", [True, False])
def test_one_extra_ack_under_the_id_of_the_ping_being_written_dates_nothing_later(
    relay_gated: bool, stall_s: int
) -> None:
    """One line under the next ping's id lands at the host as that ping is written.

    Every device line lags 450 ms plus the host stall, `stall_s`, so each
    ping's own ack misses its deadline, and the last one lands before the
    next ping is written: nothing is owed when that one is. The press is
    sent 200 ms after the last ping and is still in transit when the next
    ping takes the extra line as its ack, inside the deadline. Dated from its
    own write, that ping made a press 30.25 s plus the stall old look 29.9 s
    old: approved/human and, relay-gated, a close. The host can show the
    press younger only than the frame written before that ping, the last
    ping, and by that the press is no younger than it is.
    """

    async def scenario() -> None:
        rig = _FifoRig()
        await rig.start(relay_gated=relay_gated)
        await _lag_link(rig, 450 + stall_s * 1_000)
        last_ping_ms = await rig.run_to_ping(_LAST_PING_AFTER_MS)
        last = _ping_id(rig.pings()[-1])
        await rig.run_to(last_ping_ms + 200, drain=True)
        press = rig.press_now()
        rig.link.extra_ack_on_write.add(last + 1)
        resume_ms = await _resume_after_stall(rig, last_ping_ms, stall_s)
        await rig.run_to(resume_ms + 29_900, drain=False)

        await rig.drain_through(press)

        assert last not in rig.link.answered
        assert last + 1 in rig.link.answered
        _refused(rig)
        assert rig.supervisor.healthy is True
        assert rig.released == []

    _run(scenario())


@pytest.mark.parametrize("stall_s", [0, 2, 5])
@pytest.mark.parametrize("relay_gated", [True, False])
def test_one_extra_ack_under_a_timed_out_ping_id_cannot_date_its_rewritten_ack(
    relay_gated: bool, stall_s: int
) -> None:
    """The last ping times out, and one line under its id lands before the next.

    Every device line lags 600 ms plus the host stall, `stall_s`, so the
    last ping's own ack lands inside the next ping's wait, and the press,
    sent just after that ack, follows it on the wire. The extra line struck
    the last ping off as answered, so nothing was owed when the next ping was
    written, and the late ack, rewritten in transit to the next ping's id,
    was taken as that ping's own. Dated from its own write, the next ping
    made a press 30.45 s plus the stall old look 29.9 s old. Dated from the
    frame written before it, the last ping, the press looks as old as it is.
    """

    async def scenario() -> None:
        rig = _FifoRig()
        await rig.start(relay_gated=relay_gated)
        await _lag_link(rig, 600 + stall_s * 1_000)
        last_ping_ms = await rig.run_to_ping(_LAST_PING_AFTER_MS)
        last = _ping_id(rig.pings()[-1])
        press = rig.press_now()
        rig.link.rewrite_in_flight_ack(last, last + 1)
        rig.link.inject_ack(last, at_ms=last_ping_ms + 200)
        resume_ms = await _resume_after_stall(rig, last_ping_ms, stall_s)
        await rig.run_to(resume_ms + 29_900, drain=False)

        await rig.drain_through(press)

        assert last not in rig.link.answered
        assert last + 1 in rig.link.answered
        _refused(rig)
        assert rig.supervisor.healthy is True
        assert rig.released == []

    _run(scenario())


@pytest.mark.parametrize("relay_gated", [True, False])
def test_a_watched_press_28_s_old_just_before_the_next_ping_is_still_honoured(
    relay_gated: bool,
) -> None:
    """The worst case the production loop leaves a watched press on a prompt link.

    The host looks every 50 ms and pings every 500 ms. The press is sent
    490 ms after a ping, just before the next, and judged 28.0 s later, 40 s
    after the arm. The ping it follows vouches only from the frame written
    before it, the ping a full interval earlier: 28.99 s, still under 30.
    """

    async def scenario() -> None:
        rig = _PacedRig(look_every_ms=50)
        await rig.start()
        await rig.arm(relay_gated=relay_gated)
        pressed_at = _PRESS_AT_MS + 490
        await rig.run_to(pressed_at, drain=True)
        press = rig.press_now()
        await rig.run_to(pressed_at + 28_000, drain=False)

        await rig.drain_through(press)

        assert rig.resolves == [(RID, Verdict.APPROVED, DecidedBy.HUMAN)]
        assert len(rig.closes()) == (1 if relay_gated else 0)

    _run(scenario())


def test_a_ping_after_a_stall_vouches_from_any_frame_written_just_before_it() -> None:
    """The loop resumes after a 31 s stall, writes an LED frame, then pings.

    The frame before the ping need not be a ping. It was written 10 ms
    before the ping and answered before it, so the press that follows the
    ping's ack is shown younger than that, though the arm and every earlier
    ping are 31 s old.
    """

    async def scenario() -> None:
        rig = _FifoRig()
        await _stall_after_watching_to_10_s(rig, 41_000)
        await rig.supervisor.send(LedCommand(id=5, state=LedState.AMBER))
        rig.at(41_010)
        await rig.look()
        ack = rig.link.last_ping_ack()
        rig.at(41_020)
        press = rig.press_now()
        rig.at(41_100)

        await rig.drain_through(press)

        assert rig.link.sent.index(ack) < rig.link.sent.index(press)
        assert rig.resolves == [(RID, Verdict.APPROVED, DecidedBy.HUMAN)]
        assert len(rig.closes()) == 1

    _run(scenario())


class _LinePort:
    """The host end of a FIFO device line, shaped like a pyserial port.

    It runs under the real SerialTransport. Every line the device sends
    reaches the port `latency_ms` after it was sent and never ahead of one
    sent before it, acks included. The device acks a frame the instant it is
    written, unless it is deaf after a reset. While a write waits for its ack
    the host clock runs, as it does on hardware: each look at the port moves
    it on to the next arrival inside the 100 ms deadline, or to the deadline.
    The ack of each next ping can be lost, sent twice, or arrive under
    another id, any frame's ack can be lost, and a line the device never sent
    can land ahead of lines still in transit, or the instant a given frame
    is written. Everything in transit can be released at once, in order, as
    an adapter that stalled delivers its buffer. Each write the port saw
    answered inside its deadline, by whatever line, is listed in `answered`.
    """

    def __init__(self, clock: Clock) -> None:
        self.clock = clock
        self.is_open = True
        self.latency_ms = 0
        self.writes: list[tuple[int, dict[str, object]]] = []
        self.ping_acks: deque[tuple[int, ...]] = deque()
        self.lost: set[int] = set()
        self.extra_on_write: dict[int, int] = {}
        self.answered: list[int] = []
        self.events_arrived = 0
        self._in_flight: deque[tuple[int, bytes]] = deque()
        self._buffer = bytearray()
        self._awaiting: tuple[int, int] | None = None
        self._last_arrival_ms = 0
        self._deaf_until_ms = -1

    @property
    def now_ms(self) -> int:
        return round(self.clock.t * 1000)

    def send(self, line: bytes, *, at_ms: int | None = None) -> bytes:
        sent_ms = self.now_ms if at_ms is None else at_ms
        arrival_ms = max(sent_ms + self.latency_ms, self._last_arrival_ms)
        self._last_arrival_ms = arrival_ms
        self._in_flight.append((arrival_ms, line))
        return line

    def inject(self, line: bytes, *, at_ms: int) -> None:
        """Land a line the device never sent, ahead of lines still in transit."""
        index = sum(1 for arrival_ms, _ in self._in_flight if arrival_ms <= at_ms)
        self._in_flight.insert(index, (at_ms, line))

    def flush(self) -> int:
        """Land every line in transit now, in order; return how many are acks."""
        self._in_flight = deque(
            (min(arrival_ms, self.now_ms), line) for arrival_ms, line in self._in_flight
        )
        self._last_arrival_ms = min(self._last_arrival_ms, self.now_ms)
        return sum(1 for _, line in self._in_flight if isinstance(decode(line), Ack))

    def reset(self, *, deaf_ms: int) -> int:
        """The device restarts now, hears nothing for `deaf_ms`, then boots."""
        boot_ms = self.now_ms + deaf_ms
        self._deaf_until_ms = boot_ms
        self.send(_BOOT_LINE, at_ms=boot_ms)
        return boot_ms

    def write(self, data: bytes) -> int:
        payload = json.loads(data.decode("ascii"))
        command_id = int(payload["id"])
        self.writes.append((self.now_ms, payload))
        self._awaiting = (command_id, self.now_ms + _ACK_DEADLINE_MS)
        if command_id in self.extra_on_write:
            extra_id = self.extra_on_write.pop(command_id)
            self.inject(_ack_line(extra_id), at_ms=self.now_ms)
        if self.now_ms < self._deaf_until_ms:
            return len(data)
        if command_id in self.lost:
            self.lost.discard(command_id)
            return len(data)
        offsets: tuple[int, ...] = (0,)
        if payload["cmd"] == "ping" and self.ping_acks:
            offsets = self.ping_acks.popleft()
        for offset in offsets:
            self.send(_ack_line(command_id + offset))
        return len(data)

    @property
    def in_waiting(self) -> int:
        if self._awaiting is not None and self._holds_awaited_ack():
            self.answered.append(self._awaiting[0])
            self._awaiting = None
        timed_out = False
        if self._awaiting is not None:
            deadline_ms = self._awaiting[1]
            next_ms = self._in_flight[0][0] if self._in_flight else deadline_ms
            if next_ms >= deadline_ms:
                next_ms = deadline_ms
                timed_out = True
            self.clock.t = max(self.clock.t, next_ms / 1000)
        while self._in_flight and self._in_flight[0][0] <= self.now_ms:
            _, line = self._in_flight.popleft()
            if not isinstance(decode(line), Ack):
                self.events_arrived += 1
            self._buffer += line
        if self._awaiting is not None and self._holds_awaited_ack():
            self.answered.append(self._awaiting[0])
            self._awaiting = None
        elif timed_out:
            self._awaiting = None
        return len(self._buffer)

    def read(self, size: int = 1) -> bytes:
        chunk = bytes(self._buffer[:size])
        del self._buffer[:size]
        return chunk

    def close(self) -> None:
        self.is_open = False

    def _holds_awaited_ack(self) -> bool:
        assert self._awaiting is not None
        for line in bytes(self._buffer).splitlines(keepends=True):
            decoded = decode(line)
            if isinstance(decoded, Ack) and decoded.id == self._awaiting[0]:
                return True
        return False


class _LineRig:
    """A host loop and a device on a `_LinePort`, under the real SerialTransport.

    Host time is in whole milliseconds and the host looks every 50 ms, as the
    production loop does; a look on a tick's millisecond goes first. The
    device ticks each second with `t = 100 + ms`. After a reset it is silent
    until it boots and ticks a second later, on a clock that starts there. A
    write may move the host clock on by up to its deadline, so a step never
    takes it back. A boot line read off the wire is answered as the broker
    answers one: the armed request is disarmed. Lines wait on the host
    unless a step drains them. `audit_hook` sees each audit event as it is
    recorded, so a test can make writing one take host time.
    """

    def __init__(self) -> None:
        self.clock = Clock()
        self.port = _LinePort(self.clock)
        self.transport = SerialTransport(
            "COM_TEST", serial_factory=lambda **_: self.port
        )
        self.resolves: list[tuple[str, str, str]] = []
        self.released: list[tuple[str, str]] = []
        self.audits: list[tuple[str, str | None, object]] = []
        self.supervisor = Supervisor(
            self.transport,
            clock=self.clock,
            on_resolve=lambda request_id, verdict, decided_by: self.resolves.append(
                (request_id, verdict, decided_by)
            ),
            on_resolve_pending=lambda request_id, verdict: self.released.append(
                (request_id, verdict)
            ),
            on_audit=self._audited,
        )
        self.audit_hook: Callable[[str], None] | None = None
        self.now_ms = 0
        self.request = RID
        self.boots = 0
        self._ids = IdAllocator()
        self._lines = self.transport.read_lines()
        self._fed = 0
        self._boot_ms: int | None = None
        self._ticks_from_ms = 1000

    async def start(self, *, relay_gated: bool) -> None:
        self.port.send(tick_line(100))
        await self.drain_rest()
        await self.arm(RID, relay_gated=relay_gated)

    async def arm(self, request: str, *, relay_gated: bool) -> None:
        self.request = request
        self.supervisor.arm(request, relay_gated=relay_gated)
        await self.supervisor.send(ArmCommand(id=self._ids.next(), req=request))
        self.supervisor.track_pending(request)

    async def send_led(self, *, lost: bool = False) -> None:
        led = LedCommand(id=self._ids.next(), state=LedState.AMBER)
        if lost:
            self.port.lost.add(led.id)
        await self.supervisor.send(led)

    def reset(self, *, deaf_ms: int) -> None:
        self._boot_ms = self.port.reset(deaf_ms=deaf_ms)
        self._ticks_from_ms = self._boot_ms + 1000

    async def run_to(self, until_ms: int, *, drain: bool, looks: bool = True) -> None:
        while True:
            look = (self.now_ms // 50 + 1) * 50 if looks else until_ms + 1
            tick = self._next_tick_after(self.now_ms)
            step = min(look, tick)
            if step > until_ms:
                break
            self.at(step)
            if step == look:
                await self.supervisor.check_watchdog()
            if step == tick:
                line = tick_line(self._device_t(step), armed=True)
                self.port.send(line, at_ms=step)
            if drain:
                await self.drain_rest()
        self.at(until_ms)

    async def run_to_ping(self, after_ms: int) -> int:
        """Drain look by look until a ping is written at or after `after_ms`."""
        await self.run_to(after_ms - 1, drain=True)
        written = len(self.pings())
        while len(self.pings()) == written:
            await self.run_to((self.now_ms // 50 + 1) * 50, drain=True)
        return self.ping_times()[-1]

    def at(self, ms: int) -> None:
        self.now_ms = ms
        self.clock.t = max(self.clock.t, ms / 1000)

    def press_now(self, *, stamped_ahead_ms: int = 0) -> bytes:
        """The press goes out at the host clock, which a write may have moved on.

        Its `t` can be stamped ahead of the device clock, as a corrupted frame's.
        """
        self.now_ms = max(self.now_ms, self.port.now_ms)
        t = self._device_t(self.now_ms) + stamped_ahead_ms
        return self.port.send(_press_line(t, req=self.request))

    async def drain_rest(self) -> None:
        self.transport.poll_ticks()
        while self._fed < self.port.events_arrived:
            await self._feed(await anext(self._lines))

    async def drain_through(self, wanted: bytes) -> None:
        self.transport.poll_ticks()
        while True:
            assert self._fed < self.port.events_arrived, "the line has not arrived"
            line = await anext(self._lines)
            await self._feed(line)
            if line == wanted:
                return

    def pings(self) -> list[int]:
        return [int(str(p["id"])) for _, p in self.port.writes if p["cmd"] == "ping"]

    def ping_times(self) -> list[int]:
        return [ms for ms, p in self.port.writes if p["cmd"] == "ping"]

    def closes(self) -> list[dict[str, object]]:
        return [
            payload
            for _, payload in self.port.writes
            if payload["cmd"] == "relay" and payload["closed"] is True
        ]

    def recorded(self, event: AuditEvent) -> list[object]:
        return [payload for name, _, payload in self.audits if name == event]

    def _audited(self, event: str, request_id: str | None, payload: object) -> None:
        self.audits.append((event, request_id, payload))
        if self.audit_hook is not None:
            self.audit_hook(event)

    async def _feed(self, line: bytes) -> None:
        self._fed += 1
        await self.supervisor.feed_line(line)
        if isinstance(decode(line), BootEvent):
            self.boots += 1
            self.supervisor.disarm()
            with suppress(SupervisorRejection):
                await self.supervisor.send(DisarmCommand(id=self._ids.next()))

    def _device_t(self, ms: int) -> int:
        return 100 + ms if self._boot_ms is None else 12 + ms - self._boot_ms

    def _next_tick_after(self, ms: int) -> int:
        start = self._ticks_from_ms
        if ms < start:
            return start
        return start + ((ms - start) // 1000 + 1) * 1000


@pytest.fixture
def _ack_deadline_in_host_time(monkeypatch: pytest.MonkeyPatch) -> None:
    """`_LinePort` keeps the 100 ms deadline in host time; real waits stay short."""
    monkeypatch.setattr("airgap.transport._ACK_TIMEOUT_SECONDS", 0.02)


def _assert_outcome(
    rig: _LineRig, request: str, *, honoured: bool, relay_gated: bool
) -> None:
    if honoured:
        assert rig.resolves == [(request, Verdict.APPROVED, DecidedBy.HUMAN)]
        assert len(rig.closes()) == (1 if relay_gated else 0)
    else:
        _refused(rig)
    assert rig.supervisor.healthy is True
    assert rig.recorded(AuditEvent.SAFE_STATE) == []


async def _one_ack_fault(rig: _LineRig, fault: str) -> None:
    """One fault a second after the arm, on an otherwise prompt local link."""
    await rig.run_to(1_000, drain=True)
    if fault == "lost_ping_ack":
        rig.port.ping_acks.append(())
    elif fault == "ping_ack_under_an_unowed_id":
        rig.port.ping_acks.append((-60,))
    elif fault == "ping_ack_rewritten_to_later_ping":
        rig.port.latency_ms = 150
        rig.port.ping_acks.append((1,))
        await rig.run_to_ping(1_050)
        rig.port.latency_ms = 0
    elif fault == "ping_ack_twice":
        rig.port.ping_acks.append((0, 0))
    elif fault == "extra_ack_as_a_ping_is_written":
        next_ping = rig.pings()[-1] + 1
        rig.port.extra_on_write[next_ping] = next_ping
    elif fault == "lost_led_ack":
        with pytest.raises(AckTimeout):
            await rig.send_led(lost=True)
    else:
        raise AssertionError(f"unknown fault: {fault}")
    await rig.run_to(2_000, drain=True)


@pytest.mark.usefixtures("_ack_deadline_in_host_time")
@pytest.mark.parametrize("relay_gated", [True, False])
@pytest.mark.parametrize("after_ping_ms", [50, 490])
@pytest.mark.parametrize(
    ("judged_after_ms", "honoured"), [(28_000, True), (30_000, False)]
)
@pytest.mark.parametrize(
    "fault",
    [
        "lost_ping_ack",
        "ping_ack_under_an_unowed_id",
        "ping_ack_rewritten_to_later_ping",
        "ping_ack_twice",
        "extra_ack_as_a_ping_is_written",
        "lost_led_ack",
    ],
)
def test_after_one_ack_fault_pings_vouch_again_without_a_restart(
    fault: str,
    judged_after_ms: int,
    honoured: bool,
    after_ping_ms: int,
    relay_gated: bool,
) -> None:
    """One ack line goes wrong a second after the arm; then the link is healthy.

    A lost ack, or one rewritten to an id nothing is owed under or to a
    later ping's id, left its frame owed for good, and while anything was owed
    no ping vouched. Every press more than 30 s after this or any later arm
    was then refused until the broker restarted. The arm is 40 s old, so only
    a ping can vouch: a watched press 28.0 s old, sent 50 or 490 ms after a
    ping, approves, and one 30.0 s old is refused.
    """

    async def scenario() -> None:
        rig = _LineRig()
        await rig.start(relay_gated=relay_gated)
        await _one_ack_fault(rig, fault)
        ping_ms = await rig.run_to_ping(_PRESS_AT_MS)
        await rig.run_to(ping_ms + after_ping_ms, drain=True)
        press = rig.press_now()
        await rig.run_to(rig.now_ms + judged_after_ms, drain=False)

        await rig.drain_through(press)

        _assert_outcome(rig, RID, honoured=honoured, relay_gated=relay_gated)
        assert rig.released == []

    _run(scenario())


@pytest.mark.usefixtures("_ack_deadline_in_host_time")
@pytest.mark.parametrize("relay_gated", [True, False])
@pytest.mark.parametrize(
    ("judged_after_ms", "honoured"), [(28_000, True), (30_000, False)]
)
@pytest.mark.parametrize(
    "fault", ["lost_ping_ack", "ping_ack_under_an_unowed_id", "lost_led_ack"]
)
def test_after_one_ack_fault_a_later_request_also_recovers_without_a_restart(
    fault: str,
    judged_after_ms: int,
    honoured: bool,
    relay_gated: bool,
) -> None:
    """An ack fault during the first request must not break later requests."""

    async def scenario() -> None:
        rig = _LineRig()
        await rig.start(relay_gated=relay_gated)
        await _one_ack_fault(rig, fault)
        press1 = rig.press_now()
        await rig.drain_through(press1)
        assert rig.resolves == [(RID, Verdict.APPROVED, DecidedBy.HUMAN)]
        rig.resolves.clear()
        rig.audits.clear()
        closes_before = len(rig.closes())
        rig.supervisor.disarm()
        await rig.run_to(rig.now_ms + 3_000, drain=True)

        await rig.arm(OTHER, relay_gated=relay_gated)
        ping_ms = await rig.run_to_ping(rig.now_ms + _PRESS_AT_MS)
        await rig.run_to(ping_ms + 490, drain=True)
        press2 = rig.press_now()
        await rig.run_to(rig.now_ms + judged_after_ms, drain=False)

        await rig.drain_through(press2)

        if honoured:
            assert rig.resolves == [(OTHER, Verdict.APPROVED, DecidedBy.HUMAN)]
            assert len(rig.closes()) == closes_before + (1 if relay_gated else 0)
        else:
            assert rig.resolves == []
            assert len(rig.closes()) == closes_before
            assert rig.recorded(AuditEvent.BUTTON) == []
            assert rig.recorded(AuditEvent.RESOLVED) == []
        assert rig.supervisor.healthy is True

    _run(scenario())


@pytest.mark.usefixtures("_ack_deadline_in_host_time")
@pytest.mark.parametrize("relay_gated", [True, False])
@pytest.mark.parametrize("after_ping_ms", [50, 490])
@pytest.mark.parametrize(
    ("judged_after_ms", "honoured"), [(28_000, True), (30_000, False)]
)
@pytest.mark.parametrize("deaf_ms", [100, 1_100, 1_900])
def test_after_a_device_reset_the_next_request_s_pings_still_vouch(
    deaf_ms: int,
    judged_after_ms: int,
    honoured: bool,
    after_ping_ms: int,
    relay_gated: bool,
) -> None:
    """The device restarts mid-request and is deaf a while.

    No frame written while it was deaf is ever answered (up to 4 pings timed
    out at 1900 ms without tripping the 3 s tick-starvation watchdog). Its
    boot line disarms the request, as the broker does, and the next request
    arms on a healthy link. That arm is 40 s old when the press comes, so
    only a ping can vouch: a watched press 28.0 s old approves and one
    30.0 s old is refused, without a restart.
    """

    async def scenario() -> None:
        rig = _LineRig()
        await rig.start(relay_gated=relay_gated)
        if deaf_ms < 1_500:
            ping_ms = await rig.run_to_ping(5_000)
            await rig.run_to(ping_ms + 480, drain=True)
        else:
            await rig.run_to(5_010, drain=True)
        rig.reset(deaf_ms=deaf_ms)
        await rig.run_to(rig.now_ms + deaf_ms + 3_000, drain=True)
        assert rig.boots == 1
        assert len(rig.port.answered) < len(rig.port.writes)
        await rig.arm(OTHER, relay_gated=relay_gated)
        ping_ms = await rig.run_to_ping(rig.now_ms + _PRESS_AT_MS)
        await rig.run_to(ping_ms + after_ping_ms, drain=True)
        press = rig.press_now()
        await rig.run_to(rig.now_ms + judged_after_ms, drain=False)

        await rig.drain_through(press)

        _assert_outcome(rig, OTHER, honoured=honoured, relay_gated=relay_gated)

    _run(scenario())


async def _look_at(rig: _LineRig, ms: int) -> None:
    """Tick through to `ms` with no look on the way, then look once."""
    await rig.run_to(ms - 1, drain=False, looks=False)
    rig.at(ms)
    await rig.supervisor.check_watchdog()


@pytest.mark.usefixtures("_ack_deadline_in_host_time")
@pytest.mark.parametrize("relay_gated", [True, False])
def test_no_later_ack_excuses_an_owed_frame_so_a_rewrite_and_an_extra_date_nothing(
    relay_gated: bool,
) -> None:
    """One rewrite and one extra line, on a line that starts to lag at ping P1.

    P1's ack lags 1,050 ms and is rewritten in transit to P3's id; the press,
    sent 200 ms after P1, and every line after it lag 1,400 ms. So P1's ack
    lands inside P3's wait and is taken as P3's, while the press and P2's ack
    are still in transit. One extra line under the id of the next ping
    written after P3 lands the instant that ping is written. A later ack
    taken as proof that P1 and P2 were lost, and so excusing them, left
    nothing owed, and that ping vouched from P3, written 840 ms after the
    press: a press judged 30.0 s after it was sent looked 29.2 s old. P3
    itself, had owed frames been ignored, vouched from P2, 320 ms after the
    press. P1 and P2 stay owed, so neither ping vouches from later than P1.
    """

    async def scenario() -> None:
        rig = _LineRig()
        await rig.start(relay_gated=relay_gated)
        p0_ms = await rig.run_to_ping(_PRESS_AT_MS - 2_000)
        p1 = rig.pings()[-1] + 1
        rig.port.latency_ms = 1_050
        rig.port.ping_acks.append((2,))
        p1_ms = p0_ms + 520
        await _look_at(rig, p1_ms)
        assert rig.pings()[-1] == p1
        rig.port.latency_ms = 1_400
        await rig.run_to(p1_ms + 200, drain=False, looks=False)
        press = rig.press_now()
        sent_ms = rig.now_ms
        await _look_at(rig, p1_ms + 520)
        await _look_at(rig, p1_ms + 1_040)
        assert p1 + 2 in rig.port.answered
        extra = rig.pings()[-1] + 1
        rig.port.extra_on_write[extra] = extra
        await _look_at(rig, p1_ms + 1_560)
        assert extra in rig.port.answered
        rig.port.latency_ms = 0
        await rig.run_to(sent_ms + 30_000, drain=False)

        await rig.drain_through(press)

        assert p1 not in rig.port.answered
        assert p1 + 1 not in rig.port.answered
        _refused(rig)
        assert rig.supervisor.healthy is True
        assert rig.released == []

    _run(scenario())


async def _lag_line_port(rig: _LineRig, latency_ms: int) -> None:
    """Ramp `_LinePort.latency_ms` in <=1 s steps so ticks never starve."""
    await rig.run_to(2_000, drain=True)
    while rig.port.latency_ms < latency_ms:
        rig.port.latency_ms = min(rig.port.latency_ms + 1_000, latency_ms)
        await rig.run_to(rig.now_ms + 1_000, drain=True)


@pytest.mark.usefixtures("_ack_deadline_in_host_time")
@pytest.mark.parametrize("relay_gated", [True, False])
@pytest.mark.parametrize("fault", ["lost", "rewritten", "extra"])
def test_lagging_70_s_fifo_line_with_single_fault_refuses_stale_and_recovers(
    fault: str, relay_gated: bool
) -> None:
    """A 70 s lagging FIFO line combined with a single fault stays closed, then heals.

    A press sent at the start of the 70 s lag is held in flight for 70 s while
    up to ~140 pings time out and their real acks slowly drain. Even with a
    lost, rewritten, or extra ack line, the 70 s old press is refused. Once
    lag returns to 0 and the link settles, a fresh request approves at 28.0 s.
    """

    async def scenario() -> None:
        rig = _LineRig()
        await rig.start(relay_gated=relay_gated)
        if fault == "lost":
            rig.port.ping_acks.append(())
        elif fault == "rewritten":
            rig.port.ping_acks.append((1,))
        elif fault == "extra":
            next_ping = 60000
            rig.port.extra_on_write[next_ping] = next_ping
        await _lag_line_port(rig, 70_000)
        stale_press = rig.press_now()
        await rig.run_to(rig.now_ms + 71_000, drain=False)

        await rig.drain_through(stale_press)

        _refused(rig)
        assert rig.supervisor.healthy is True

        rig.supervisor.disarm()
        rig.port.latency_ms = 0
        await rig.run_to(rig.now_ms + 72_000, drain=True)
        await rig.arm(OTHER, relay_gated=relay_gated)
        ping_ms = await rig.run_to_ping(rig.now_ms + _PRESS_AT_MS)
        await rig.run_to(ping_ms + 490, drain=True)
        fresh_press = rig.press_now()
        await rig.run_to(rig.now_ms + 28_000, drain=False)

        await rig.drain_through(fresh_press)

        _assert_outcome(rig, OTHER, honoured=True, relay_gated=relay_gated)

    _run(scenario())


_FAULT_PAIRS = [
    ("lost", "rewritten"),
    ("lost", "extra"),
    ("lost", "duplicated"),
    ("lost", "reset"),
    ("rewritten", "extra"),
    ("rewritten", "duplicated"),
    ("rewritten", "reset"),
    ("extra", "duplicated"),
    ("extra", "reset"),
    ("duplicated", "reset"),
]


async def _apply_pair_fault(
    rig: _LineRig,
    fault: str,
    *,
    relay_gated: bool,
    lag_for_attack: bool,
) -> None:
    if fault == "lost":
        if lag_for_attack:
            rig.port.ping_acks.append(())
        else:
            with pytest.raises(AckTimeout):
                await rig.send_led(lost=True)
        return
    if fault == "rewritten":
        if lag_for_attack:
            rig.port.latency_ms = 1_050
            rig.port.ping_acks.append((2,))
        else:
            rig.port.ping_acks.append((-60,))
        return
    if fault == "extra":
        target = rig.pings()[-1] + 1 if rig.pings() else 60000
        rig.port.extra_on_write[target] = target
        return
    if fault == "duplicated":
        rig.port.ping_acks.append((0, 0))
        return
    if fault == "reset":
        rig.reset(deaf_ms=500)
        await rig.run_to(rig.now_ms + 1_600, drain=True)
        assert rig.boots >= 1
        await rig.arm(OTHER, relay_gated=relay_gated)
        return
    raise AssertionError(f"unknown fault: {fault}")


@pytest.mark.usefixtures("_ack_deadline_in_host_time")
@pytest.mark.parametrize("relay_gated", [True, False])
@pytest.mark.parametrize(("first", "second"), _FAULT_PAIRS)
def test_pairs_of_different_single_faults_refuse_at_30_s_and_recover(
    first: str, second: str, relay_gated: bool
) -> None:
    """Every pair of different single faults refuses >=30.0 s and recovers at 28.0 s.

    None of the 10 pairs across {lost, rewritten, extra, duplicated, reset}
    produces two or more extra ack lines under owed ids (a duplicated ack's
    first copy satisfies the owed id so its duplicate sees 0 owed). Therefore
    every pair stays outside the accepted gap: a 30.0 s press under lag is
    refused, and after both faults on a healthy link a watched 28.0 s press
    approves without a restart.
    """

    async def attack_scenario() -> None:
        rig = _LineRig()
        await rig.start(relay_gated=relay_gated)
        ordered = (
            ("reset", first if second == "reset" else second)
            if "reset" in (first, second)
            else (first, second)
        )
        if ordered[0] == "reset":
            await rig.run_to(1_000, drain=True)
            await _apply_pair_fault(
                rig, "reset", relay_gated=relay_gated, lag_for_attack=False
            )
            p0_ms = await rig.run_to_ping(rig.now_ms + _PRESS_AT_MS - 3_000)
            rig.port.latency_ms = 1_050
            await _apply_pair_fault(
                rig, ordered[1], relay_gated=relay_gated, lag_for_attack=True
            )
            await _look_at(rig, p0_ms + 520)
        else:
            p0_ms = await rig.run_to_ping(_PRESS_AT_MS - 3_000)
            rig.port.latency_ms = 1_050
            await _apply_pair_fault(
                rig, ordered[0], relay_gated=relay_gated, lag_for_attack=True
            )
            await _look_at(rig, p0_ms + 520)
        rig.port.latency_ms = 1_400
        press = rig.press_now()
        sent_ms = rig.now_ms
        if ordered[0] != "reset":
            await _apply_pair_fault(
                rig, ordered[1], relay_gated=relay_gated, lag_for_attack=True
            )
        await _look_at(rig, rig.now_ms + 550)
        await _look_at(rig, rig.now_ms + 550)
        await _look_at(rig, rig.now_ms + 550)
        assert not rig.port.ping_acks
        assert not rig.port.extra_on_write
        rig.port.latency_ms = 0
        await rig.run_to(sent_ms + 30_000, drain=False)

        await rig.drain_through(press)

        _refused(rig)
        assert rig.supervisor.healthy is True
        assert rig.released == []

    async def recovery_scenario() -> None:
        rig = _LineRig()
        await rig.start(relay_gated=relay_gated)
        await rig.run_to(1_000, drain=True)
        await _apply_pair_fault(
            rig, first, relay_gated=relay_gated, lag_for_attack=False
        )
        await rig.run_to(rig.now_ms + 1_000, drain=True)
        await _apply_pair_fault(
            rig, second, relay_gated=relay_gated, lag_for_attack=False
        )
        expected_req = rig.request
        await rig.run_to(rig.now_ms + 2_000, drain=True)
        assert not rig.port.ping_acks
        assert not rig.port.extra_on_write
        ping_ms = await rig.run_to_ping(rig.now_ms + _PRESS_AT_MS)
        await rig.run_to(ping_ms + 490, drain=True)
        press = rig.press_now()
        await rig.run_to(rig.now_ms + 28_000, drain=False)

        await rig.drain_through(press)

        _assert_outcome(rig, expected_req, honoured=True, relay_gated=relay_gated)

    _run(attack_scenario())
    _run(recovery_scenario())


_ACK_FATES = st.sampled_from(
    [(0,), (0,), (), (0, 0), (1,), (2,), (3,), (-1,), (-2,), (-60,)],
)
"""Per ping: prompt, lost, duplicated, or under a later, earlier, or unowed id."""


@pytest.mark.usefixtures("_ack_deadline_in_host_time")
@settings(
    max_examples=60,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
@given(
    lead_ms=st.integers(0, 6_000),
    latency_ms=st.one_of(
        st.sampled_from([450, 550, 600, 1_050, 1_100, 1_400]),
        st.integers(0, 1_500),
    ),
    fates=st.lists(_ACK_FATES, max_size=14),
    extra=st.one_of(st.none(), st.tuples(st.integers(0, 13), st.integers(0, 3))),
    press_at_ms=st.integers(8_000, 12_000),
    late_latency_ms=st.integers(0, 1_500),
    age_ms=st.integers(30_000, 30_900),
    stamped_ahead_ms=st.integers(1_000, 5_000),
    relay_gated=st.booleans(),
)
@example(
    lead_ms=451,
    latency_ms=1_050,
    fates=[(2,)],
    extra=None,
    press_at_ms=8_000,
    late_latency_ms=1_400,
    age_ms=30_000,
    stamped_ahead_ms=1_000,
    relay_gated=True,
)
@example(
    lead_ms=451,
    latency_ms=1_050,
    fates=[(2,)],
    extra=None,
    press_at_ms=8_000,
    late_latency_ms=1_400,
    age_ms=30_000,
    stamped_ahead_ms=1_000,
    relay_gated=False,
)
@example(
    lead_ms=1,
    latency_ms=1_050,
    fates=[(2,)],
    extra=None,
    press_at_ms=10_050,
    late_latency_ms=51,
    age_ms=30_000,
    stamped_ahead_ms=1_000,
    relay_gated=True,
)
@example(
    lead_ms=1,
    latency_ms=1_050,
    fates=[(2,)],
    extra=None,
    press_at_ms=10_050,
    late_latency_ms=51,
    age_ms=30_000,
    stamped_ahead_ms=1_000,
    relay_gated=False,
)
def test_no_fault_schedule_with_one_extra_line_approves_a_press_30_s_old(
    lead_ms: int,
    latency_ms: int,
    fates: list[tuple[int, ...]],
    extra: tuple[int, int] | None,
    press_at_ms: int,
    late_latency_ms: int,
    age_ms: int,
    stamped_ahead_ms: int,
    relay_gated: bool,
) -> None:
    """Any losses, duplicates and rewrites, plus at most one extra ack line.

    From `lead_ms` before the press the line lags `latency_ms`, and again
    `late_latency_ms` from the press, never letting a line overtake another.
    The pings written from then on have their acks lost, sent twice, or
    rewritten in transit to the id of a ping one to three later or one to two
    earlier, or to one nothing is owed under, as `fates` says. At most one
    line the device never sent lands the instant one of those pings is
    written, under its id or that of one of the three before it. The press is
    judged 30.0 to 30.9 s after it was sent, so the arm, older still, cannot
    vouch, and no ping may: the press is refused on both the relay-gated and
    consent paths.

    The press's `t` is stamped 1 to 5 s ahead, as a corrupted frame's may be.
    Every tick then puts it under 30 s old, so only the bound host time and
    the pings give can refuse it. With a true `t`, the ticks seen right after
    the press refused it first and the ping bound was never reached. The
    explicit examples are schedules on which a ping that ignored the frames
    owed when it was written, or vouched from its own write, approved a
    press 30.0 s old.
    """

    async def scenario() -> None:
        rig = _LineRig()
        await rig.start(relay_gated=relay_gated)
        await rig.run_to(max(press_at_ms - lead_ms, 1_000), drain=True)
        base = rig.pings()[-1] + 1
        rig.port.latency_ms = latency_ms
        rig.port.ping_acks.extend(fates)
        if extra is not None:
            written, back = extra
            rig.port.extra_on_write[base + written] = base + written - back
        await rig.run_to(press_at_ms, drain=True)
        rig.port.latency_ms = late_latency_ms
        press = rig.press_now(stamped_ahead_ms=stamped_ahead_ms)
        sent_ms = rig.now_ms
        await rig.run_to(sent_ms + 3_000, drain=False)
        rig.port.latency_ms = 0
        rig.port.ping_acks.clear()
        rig.port.extra_on_write.clear()
        await rig.run_to(sent_ms + age_ms, drain=False)

        await rig.drain_through(press)

        _refused(rig)

    _run(scenario())


@pytest.mark.usefixtures("_ack_deadline_in_host_time")
@pytest.mark.parametrize("relay_gated", [True, False])
@pytest.mark.parametrize(
    ("judged_after_ms", "honoured"), [(28_000, True), (30_000, False)]
)
@pytest.mark.parametrize("lost", [1, 2, 3, 4, 5])
def test_recovery_bound_after_lost_acks_when_arm_is_over_30_s_old(
    lost: int, judged_after_ms: int, honoured: bool, relay_gated: bool
) -> None:
    """Only pings written after the loss can date the press, and they do.

    The acks of `lost` LED frames written back to back 40 s after the arm
    are lost, so those frames stay owed for the life of the Supervisor. The
    press goes out at least 2.1 s after the last of them, 10 ms before the
    next ping is due, so no ping from before the loss can date it under
    30 s: only one written after the loss can. Recovery bound: pings then
    come 1.5 s / (lost + 2) apart, at least 250 ms, so a press sent at any
    moment is at most 1.5 s younger than the write that dates it for up to
    four frames owed, and 1.75 s for five. A watched press 28.0 s old
    approves and one 30.0 s old is refused.
    """

    async def scenario() -> None:
        rig = _LineRig()
        await rig.start(relay_gated=relay_gated)
        await rig.run_to(_PRESS_AT_MS, drain=True)
        fault_ms = await _lose_led_acks(rig, lost)
        ping_ms = await rig.run_to_ping(fault_ms + 2_100)
        gap_ms = ping_ms - rig.ping_times()[-2]
        await rig.run_to(ping_ms + gap_ms - 10, drain=True)
        press = rig.press_now()
        await rig.run_to(rig.now_ms + judged_after_ms, drain=False)

        await rig.drain_through(press)

        _assert_outcome(rig, RID, honoured=honoured, relay_gated=relay_gated)
        assert rig.released == []

    _run(scenario())


_SHY_MS = 38_350
"""(_SHY_MS + 30_000) / 1000 - _SHY_MS / 1000 is 29.999999999999993 in floats."""


async def _arm_other_at(rig: _LineRig, ms: int, *, relay_gated: bool) -> None:
    """Disarm the first request at once, then arm a second at exactly `ms`."""
    rig.supervisor.disarm()
    await rig.run_to(ms - 1, drain=True)
    rig.at(ms)
    await rig.arm(OTHER, relay_gated=relay_gated)


@pytest.mark.usefixtures("_ack_deadline_in_host_time")
@pytest.mark.parametrize("relay_gated", [True, False])
@pytest.mark.parametrize(
    ("judged_after_ms", "honoured"),
    [(28_000, True), (29_900, True), (30_000, False)],
)
def test_a_press_exactly_30_000_s_after_the_arm_that_dates_it_is_refused(
    judged_after_ms: int, honoured: bool, relay_gated: bool
) -> None:
    """The arm is written at 38.35 s and the press goes out in that millisecond.

    No ping is acked ahead of the press, so the arm alone dates it. Judged at
    68.35 s it is 30.000 s old, but 68.35 - 38.35 is 29.999999999999993 in
    floating point, which passed a `< 30.0` test. Ages of 28.0 and 29.9 s
    still approve.
    """

    async def scenario() -> None:
        rig = _LineRig()
        await rig.start(relay_gated=relay_gated)
        await _arm_other_at(rig, _SHY_MS, relay_gated=relay_gated)
        press = rig.press_now()
        await rig.run_to(_SHY_MS + judged_after_ms, drain=False)

        await rig.drain_through(press)

        _assert_outcome(rig, OTHER, honoured=honoured, relay_gated=relay_gated)

    _run(scenario())


@pytest.mark.usefixtures("_ack_deadline_in_host_time")
@pytest.mark.parametrize("relay_gated", [True, False])
@pytest.mark.parametrize(
    ("judged_after_ms", "honoured"),
    [(28_000, True), (29_900, True), (30_000, False)],
)
def test_a_press_exactly_30_000_s_after_the_write_a_ping_dates_it_from_is_refused(
    judged_after_ms: int, honoured: bool, relay_gated: bool
) -> None:
    """An LED, then a ping, then the press, all in the millisecond at 38.35 s.

    The arm is 38 s old, so only the ping can vouch, from the LED written
    just before it. Judged at 68.35 s the press is 30.000 s old, but the
    floating-point difference is 29.999999999999993. Ages of 28.0 and 29.9 s
    still approve.
    """

    async def scenario() -> None:
        rig = _LineRig()
        await rig.start(relay_gated=relay_gated)
        await rig.run_to(_SHY_MS - 600, drain=True)
        await rig.run_to(_SHY_MS - 1, drain=False, looks=False)
        rig.at(_SHY_MS)
        await rig.send_led()
        await rig.supervisor.check_watchdog()
        assert rig.ping_times()[-1] == _SHY_MS
        press = rig.press_now()
        await rig.run_to(_SHY_MS + judged_after_ms, drain=False)

        await rig.drain_through(press)

        _assert_outcome(rig, RID, honoured=honoured, relay_gated=relay_gated)

    _run(scenario())


@pytest.mark.usefixtures("_ack_deadline_in_host_time")
@pytest.mark.parametrize(
    ("handled_for_ms", "closed"), [(29_900, True), (30_000, False)]
)
def test_a_close_exactly_30_000_s_after_its_press_was_handled_is_refused(
    handled_for_ms: int, closed: bool
) -> None:
    """Writing the button audit row takes host time before the close goes out.

    The press is handled at 38.35 s, in the arm's millisecond, and Rule 4a
    resolves it. The close is checked again when it is sent: at 68.35 s
    the press was handled 30.000 s before, 29.999999999999993 in floating
    point. That close is refused, and loudly; one 29.9 s later still goes out.
    A consent-channel press has no such second check: its verdict is minted
    in the instant it is handled.
    """

    async def scenario() -> None:
        rig = _LineRig()
        await rig.start(relay_gated=True)
        await _arm_other_at(rig, _SHY_MS, relay_gated=True)
        press = rig.press_now()

        def slow_button_audit(event: str) -> None:
            if event == AuditEvent.BUTTON:
                rig.at(rig.now_ms + handled_for_ms)

        rig.audit_hook = slow_button_audit

        await rig.drain_through(press)

        assert rig.resolves == [(OTHER, Verdict.APPROVED, DecidedBy.HUMAN)]
        if closed:
            assert len(rig.closes()) == 1
            assert rig.recorded(AuditEvent.RELAY_OPENED) == []
        else:
            assert rig.closes() == []
            assert rig.recorded(AuditEvent.RELAY_OPENED) == [
                {"fault": "close_failed", "reason": "interlock condition 5 failed"}
            ]

    _run(scenario())


@pytest.mark.usefixtures("_ack_deadline_in_host_time")
@pytest.mark.parametrize("relay_gated", [True, False])
@pytest.mark.parametrize(
    ("judged_at_ms", "honoured"), [(68_250, True), (68_350, False)]
)
def test_a_press_its_device_clock_puts_exactly_30_000_s_back_is_refused(
    judged_at_ms: int, honoured: bool, relay_gated: bool
) -> None:
    """The device clock alone refuses, at exactly 30.000 s.

    Every earlier tick is first seen 300 ms after it was sent; the tick sent
    at 38.0 s is seen at 38.05 s. The press, sent after the arm at 38.4 s,
    says it was stamped 300 ms after that tick, so at 68.35 s it is at least
    30.000 s old by the device's own account: 29.999999999999996 in floating
    point. The arm, 29.95 s old, would vouch. Judged 100 ms sooner the press
    is 29.9 s old by that account and approves.
    """

    async def scenario() -> None:
        rig = _LineRig()
        await rig.start(relay_gated=relay_gated)
        rig.supervisor.disarm()
        for second in range(1, 38):
            await rig.run_to(second * 1000 + 299, drain=True, looks=False)
            rig.at(second * 1000 + 300)
            await rig.supervisor.check_watchdog()
        await rig.run_to(38_049, drain=True, looks=False)
        rig.at(38_050)
        await rig.supervisor.check_watchdog()
        rig.at(38_400)
        await rig.arm(OTHER, relay_gated=relay_gated)
        press = rig.port.send(_press_line(38_400, req=OTHER))
        await rig.run_to(judged_at_ms, drain=False, looks=False)

        await rig.drain_through(press)

        _assert_outcome(rig, OTHER, honoured=honoured, relay_gated=relay_gated)

    _run(scenario())


@pytest.mark.usefixtures("_ack_deadline_in_host_time")
@pytest.mark.parametrize("relay_gated", [True, False])
@pytest.mark.parametrize(("ahead_ms", "honoured"), [(101, True), (102, False)])
def test_a_press_t_exactly_past_what_drift_allows_after_a_ping_is_refused(
    ahead_ms: int, honoured: bool, relay_gated: bool
) -> None:
    """A ping at 17.0 s, then the tick, then a press read 100 ms later.

    Between the ping's write and the press the host had 100 ms, so with 1%
    drift and a millisecond for `millis()` the device may have counted 102 ms
    from the tick, not more: a press stamped 102 ms after it is a `t` the
    tick rules out. (17.1 - 17.0) * 1000 * 1.01 is 101.00000000000144 in
    floating point, which let it through. One stamped 101 ms after approves.
    """
    ping_ms = 17_000

    async def scenario() -> None:
        rig = _LineRig()
        await rig.start(relay_gated=relay_gated)
        await rig.run_to(ping_ms - 600, drain=True)
        await rig.run_to(ping_ms - 1, drain=False, looks=False)
        await rig.run_to(ping_ms, drain=True)
        assert rig.ping_times()[-1] == ping_ms
        rig.at(ping_ms + 100)
        rig.port.send(_press_line(100 + ping_ms + ahead_ms))

        await rig.drain_rest()

        _assert_outcome(rig, RID, honoured=honoured, relay_gated=relay_gated)

    _run(scenario())


@pytest.mark.usefixtures("_ack_deadline_in_host_time")
@pytest.mark.parametrize("relay_gated", [True, False])
@pytest.mark.parametrize(
    ("judged_after_ms", "honoured"), [(28_000, True), (30_000, False)]
)
def test_a_burst_of_140_late_acks_in_one_read_leaves_no_frame_owed(
    judged_after_ms: int, honoured: bool, relay_gated: bool
) -> None:
    """The line lags 70 s, then the adapter delivers its whole buffer at once.

    Every ping of the lag missed its deadline and stays owed until its own
    ack lands. Then at least 140 of those acks arrive in one read, before the
    Supervisor next settles. Keeping only the newest 64 ack ids dropped the
    rest, so their pings stayed owed for good and a watched press 28.0 s old
    on the healthy link that followed was refused until a restart. Every ack
    is settled: the next request's ping vouches for a press 28.0 s old, and
    one 30.0 s old is refused.
    """

    async def scenario() -> None:
        rig = _LineRig()
        await rig.start(relay_gated=relay_gated)
        await _lag_line_port(rig, 70_000)
        await rig.run_to(rig.now_ms + 70_000, drain=True)

        assert rig.port.flush() >= 140
        rig.port.latency_ms = 0
        await rig.run_to(rig.now_ms + 50, drain=True)
        rig.supervisor.disarm()
        await rig.run_to(rig.now_ms + 3_000, drain=True)
        await rig.arm(OTHER, relay_gated=relay_gated)
        ping_ms = await rig.run_to_ping(rig.now_ms + _PRESS_AT_MS)
        await rig.run_to(ping_ms + 490, drain=True)
        press = rig.press_now()
        await rig.run_to(rig.now_ms + judged_after_ms, drain=False)

        await rig.drain_through(press)

        _assert_outcome(rig, OTHER, honoured=honoured, relay_gated=relay_gated)
        assert rig.released == []

    _run(scenario())


async def _lose_led_acks(rig: _LineRig, lost: int) -> int:
    """Lose `lost` LED acks back to back; return when the last timed out."""
    for _ in range(lost):
        with pytest.raises(AckTimeout):
            await rig.send_led(lost=True)
    return max(rig.now_ms, rig.port.now_ms)


@pytest.mark.usefixtures("_ack_deadline_in_host_time")
@pytest.mark.parametrize("lost", [2, 4, 6])
def test_pings_with_frames_owed_take_at_most_half_the_command_rate(lost: int) -> None:
    """Frames owed for good bring pings closer together, never past half the rate.

    Lost acks a second after the arm leave `lost` frames owed for good. Pings
    then come at least 250 ms apart, so no more than four go out in any
    second, and one is only written while it leaves at least five of the ten
    per-second slots free. Rounds of up to four pings every 500 ms took eight.
    """

    async def scenario() -> None:
        rig = _LineRig()
        await rig.start(relay_gated=True)
        await rig.run_to(1_000, drain=True)
        fault_ms = await _lose_led_acks(rig, lost)
        await rig.run_to(fault_ms + 10_000, drain=True)

        pings = [ms for ms in rig.ping_times() if ms >= fault_ms + 1_000]
        writes = [ms for ms, _ in rig.port.writes]
        assert len(pings) >= 20
        assert min(later - ms for ms, later in pairwise(pings)) >= 250
        for ms in pings:
            assert sum(1 for at in writes if ms - 1_000 < at <= ms) <= 5

    _run(scenario())


@pytest.mark.usefixtures("_ack_deadline_in_host_time")
def test_each_turn_of_the_loop_writes_at_most_one_ping() -> None:
    """A ping can hold its caller for a whole ack deadline, so one per turn.

    Four frames owed for good used to make every turn a round of four pings
    written one after another, holding the watchdog or the line reader for
    up to four deadlines.
    """

    async def scenario() -> None:
        rig = _LineRig()
        await rig.start(relay_gated=True)
        await rig.run_to(1_000, drain=True)
        fault_ms = await _lose_led_acks(rig, 4)
        per_turn: list[int] = []
        check_watchdog = rig.supervisor.check_watchdog
        feed_line = rig.supervisor.feed_line

        async def counted_check() -> None:
            before = len(rig.pings())
            await check_watchdog()
            per_turn.append(len(rig.pings()) - before)

        async def counted_feed(line: bytes) -> None:
            before = len(rig.pings())
            await feed_line(line)
            per_turn.append(len(rig.pings()) - before)

        rig.supervisor.check_watchdog = counted_check  # type: ignore[method-assign]
        rig.supervisor.feed_line = counted_feed  # type: ignore[method-assign]
        await rig.run_to(fault_ms + 5_000, drain=True)

        assert max(per_turn) == 1
        assert sum(per_turn) >= 10

    _run(scenario())


@pytest.mark.usefixtures("_ack_deadline_in_host_time")
@pytest.mark.parametrize("lost", [3, 6])
def test_a_drive_arm_s_five_frames_never_wait_behind_pings(lost: int) -> None:
    """A re-drive sends LCD, LED, flag, tone and arm while pings run fast.

    With frames owed for good, pings come faster, but every one leaves five
    per-second slots free, so the re-drive's frames all go out in the
    millisecond they are sent. Eight pings a second left room for two.
    """

    async def scenario() -> None:
        rig = _LineRig()
        await rig.start(relay_gated=True)
        await rig.run_to(1_000, drain=True)
        fault_ms = await _lose_led_acks(rig, lost)
        ping_ms = await rig.run_to_ping(fault_ms + 3_000)
        written = len(rig.port.writes)
        ids = IdAllocator(start=30_000)

        await rig.supervisor.send(LcdCommand(id=ids.next(), l1="ls", l2="again"))
        await rig.supervisor.send(LedCommand(id=ids.next(), state=LedState.AMBER))
        await rig.supervisor.send(FlagCommand(id=ids.next(), up=True))
        await rig.supervisor.send(
            ToneCommand(id=ids.next(), pattern=TonePattern.ALERT, n=1)
        )
        await rig.supervisor.send(ArmCommand(id=ids.next(), req=RID))

        sent = rig.port.writes[written:]
        assert [payload["cmd"] for _, payload in sent] == [
            "lcd",
            "led",
            "flag",
            "tone",
            "arm",
        ]
        assert {ms for ms, _ in sent} == {ping_ms}

    _run(scenario())


@pytest.mark.usefixtures("_ack_deadline_in_host_time")
def test_pings_that_miss_their_deadline_come_no_faster_than_every_500_ms() -> None:
    """On a lagging line every ping times out and stays owed until its ack lands.

    A ping whose ack is late cannot vouch, so pinging faster could not help,
    and each one holds its caller for a whole deadline. Pings stay 500 ms
    apart however many are owed.
    """

    async def scenario() -> None:
        rig = _LineRig()
        await rig.start(relay_gated=True)
        await _lag_line_port(rig, 2_000)
        lag_ms = rig.now_ms
        await rig.run_to(lag_ms + 10_000, drain=True)

        pings = [ms for ms in rig.ping_times() if ms >= lag_ms]
        assert len(pings) >= 15
        assert min(later - ms for ms, later in pairwise(pings)) >= 500
        assert not any(ping in rig.port.answered for ping in rig.pings()[-15:])

    _run(scenario())
