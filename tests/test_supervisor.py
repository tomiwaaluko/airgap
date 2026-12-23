"""Supervisor core: allowlist, clamps, rate limits, and fail-closed safe state."""

from __future__ import annotations

import asyncio
import json
from collections import Counter
from collections.abc import AsyncIterator, Awaitable
from typing import cast

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from airgap.protocol import (
    Ack,
    ArmCommand,
    ButtonEvent,
    Command,
    DisarmCommand,
    LcdCommand,
    LedCommand,
    PingCommand,
    RelayCommand,
    TickEvent,
    ToneCommand,
    encode,
)
from airgap.supervisor import Supervisor, SupervisorRejection
from airgap.transport import AckTimeout, SerialTransport
from airgap.vocab import AuditEvent, LedState, TonePattern, Verdict


class Clock:
    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += seconds


class AutoAckTransport:
    """Records writes and acks immediately so rate-limit tests stay readable."""

    def __init__(self) -> None:
        self.writes: list[bytes] = []
        self._closed = False
        self.timeout_on_relay = False
        self.ticks_arrived = 0
        self.newest_t: int | None = None
        self.acked: list[int] = []
        self._acks_taken = 0

    @property
    def connected(self) -> bool:
        return not self._closed

    async def write(self, frame: bytes) -> Ack:
        payload = json.loads(frame.decode("ascii"))
        self.writes.append(frame)
        if self.timeout_on_relay and payload.get("cmd") == "relay":
            raise AckTimeout(f"command {payload['id']} was not acknowledged")
        self.acked.append(int(payload["id"]))
        return Ack(int(payload["id"]), True)

    async def read_lines(self) -> AsyncIterator[bytes]:
        if False:
            yield b""

    def poll_ticks(self) -> int:
        return self.ticks_arrived

    def newest_tick_t(self) -> int | None:
        return self.newest_t

    def lines_before_ack(self, command_id: int) -> int | None:
        """No device line is modelled, so no ack can be placed among them."""
        return None

    def take_acks(self) -> dict[int, int]:
        """Hands over the acks this class returns; an override's own are not.

        Undercounting only leaves an ack looking owed, which keeps pings from
        vouching and never lets one vouch.
        """
        taken = Counter(self.acked[self._acks_taken :])
        self._acks_taken = len(self.acked)
        return dict(taken)

    def close(self) -> None:
        self._closed = True


class StallingTransport(AutoAckTransport):
    """Holds one chosen command open so a test can act inside its ack wait.

    `after_frame` decides whether the frame has already reached the device when
    the stall begins, or is still waiting to be written. The ack it returns
    is counted like any other.
    """

    def __init__(self) -> None:
        super().__init__()
        self.stall_cmd: str | None = None
        self.after_frame = False
        self.stalled = asyncio.Event()
        self.release = asyncio.Event()

    async def write(self, frame: bytes) -> Ack:
        payload = json.loads(frame.decode("ascii"))
        if self.stall_cmd is None or payload.get("cmd") != self.stall_cmd:
            return await super().write(frame)
        self.stall_cmd = None
        if self.after_frame:
            self.writes.append(frame)
        self.stalled.set()
        await self.release.wait()
        if not self.after_frame:
            self.writes.append(frame)
        self.acked.append(int(payload["id"]))
        return Ack(int(payload["id"]), True)


class WirePort:
    """A pyserial-shaped port the device writes into; it acks every frame.

    Nothing reads it unless something asks, which is how a request flood left
    ticks the device had already sent sitting unread on the host.
    """

    def __init__(self) -> None:
        self.is_open = True
        self.written: list[bytes] = []
        self.error: OSError | None = None
        self._buffer = bytearray()

    def send(self, line: bytes) -> None:
        self._buffer += line

    @property
    def in_waiting(self) -> int:
        if self.error is not None:
            raise self.error
        return len(self._buffer)

    def read(self, size: int = 1) -> bytes:
        chunk = bytes(self._buffer[:size])
        del self._buffer[:size]
        return chunk

    def write(self, data: bytes) -> int:
        self.written.append(data)
        command_id = json.loads(data.decode("ascii"))["id"]
        self._buffer += json.dumps({"id": command_id, "ok": True}).encode("ascii")
        self._buffer += b"\n"
        return len(data)

    def close(self) -> None:
        self.is_open = False


def wired(port: WirePort) -> SerialTransport:
    return SerialTransport("COM_TEST", serial_factory=lambda **_: port)


def tick_line(t: int, *, armed: bool = False) -> bytes:
    frame = {
        "ev": "tick",
        "dial": 5,
        "relay": False,
        "armed": armed,
        "lease_ms": 0,
        "btns": 0,
        "t": t,
    }
    return json.dumps(frame, separators=(",", ":")).encode("ascii") + b"\n"


def _run(coro: Awaitable[None]) -> None:
    asyncio.run(coro)


async def _take(lines: AsyncIterator[bytes], count: int) -> list[bytes]:
    return [await anext(lines) for _ in range(count)]


def _frames(transport: AutoAckTransport) -> list[dict[str, object]]:
    return [json.loads(frame.decode("ascii")) for frame in transport.writes]


def _supervisor(
    *,
    clock: Clock | None = None,
    transport: AutoAckTransport | None = None,
    resolved: list[tuple[str, str]] | None = None,
) -> tuple[Supervisor, AutoAckTransport, Clock, list[tuple[str, str]]]:
    clock = clock or Clock()
    transport = transport or AutoAckTransport()
    resolved = resolved if resolved is not None else []
    supervisor = Supervisor(
        transport,
        clock=clock,
        on_resolve_pending=lambda request_id, verdict: resolved.append(
            (request_id, verdict)
        ),
    )
    return supervisor, transport, clock, resolved


def test_rejects_dict_string_and_raw_passthrough() -> None:
    supervisor, _, _, _ = _supervisor()

    with pytest.raises(SupervisorRejection):
        _run(supervisor.send(cast(Command, {"cmd": "ping"})))
    with pytest.raises(SupervisorRejection):
        _run(supervisor.send(cast(Command, "ping")))
    with pytest.raises(SupervisorRejection):
        _run(supervisor.send(cast(Command, encode(PingCommand(id=1)))))


def test_tone_clamp_boundaries() -> None:
    supervisor, transport, _, _ = _supervisor()

    _run(supervisor.send(ToneCommand(id=1, pattern=TonePattern.ALERT, n=0)))
    frames = _frames(transport)
    assert frames[0]["n"] == 1

    supervisor_n1, transport_n1, _, _ = _supervisor()
    _run(supervisor_n1.send(ToneCommand(id=2, pattern=TonePattern.ALERT, n=1)))
    assert _frames(transport_n1)[0]["n"] == 1

    supervisor2, transport2, clock, _ = _supervisor()
    _run(supervisor2.send(ToneCommand(id=1, pattern=TonePattern.ALERT, n=5)))
    clock.advance(2.0)
    _run(supervisor2.send(ToneCommand(id=2, pattern=TonePattern.ALERT, n=6)))
    frames2 = _frames(transport2)
    assert frames2[0]["n"] == 5
    assert frames2[1]["n"] == 5


def test_led_state_outside_enum_is_rejected_not_coerced() -> None:
    supervisor, transport, _, _ = _supervisor()

    with pytest.raises(SupervisorRejection):
        _run(supervisor.send(LedCommand(id=1, state=cast(LedState, "blue"))))
    assert transport.writes == []


def test_lcd_truncation_and_non_ascii_stripping() -> None:
    supervisor, transport, _, _ = _supervisor()

    _run(
        supervisor.send(
            LcdCommand(
                id=1,
                l1="DROP users_production",
                l2="hello™café",
            )
        )
    )
    frame = _frames(transport)[0]
    assert frame["l1"] == "DROP users_produ"
    assert frame["l2"] == "hellocaf"
    assert len(cast(str, frame["l1"])) == 16


def test_lcd_control_characters_are_stripped_so_the_frame_fits() -> None:
    """Each C0 control escapes to six wire bytes; 32 of them overflowed 200."""
    supervisor, transport, _, _ = _supervisor()

    _run(supervisor.send(LcdCommand(id=1, l1="\x01" * 16, l2="\x00\x1b[2J" * 4 + "ok")))

    frame = _frames(transport)[0]
    assert frame["l1"] == ""
    assert frame["l2"] == "[2J[2J[2J[2Jok"
    assert len(transport.writes[0]) <= 200


@settings(max_examples=200, deadline=None)
@given(st.text(), st.text())
def test_any_lcd_text_clamps_to_a_frame_that_encodes(l1: str, l2: str) -> None:
    supervisor, transport, _, _ = _supervisor()

    _run(supervisor.send(LcdCommand(id=65535, l1=l1, l2=l2)))

    assert len(transport.writes) == 1
    assert len(transport.writes[0]) <= 200


def test_arm_req_must_be_eight_lowercase_hex() -> None:
    supervisor, transport, _, _ = _supervisor()

    with pytest.raises(SupervisorRejection):
        _run(supervisor.send(ArmCommand(id=1, req="ABCDEF01")))
    with pytest.raises(SupervisorRejection):
        _run(supervisor.send(ArmCommand(id=2, req="abc")))
    with pytest.raises(SupervisorRejection):
        _run(supervisor.send(ArmCommand(id=3, req="zzzzzzzz")))
    _run(supervisor.send(ArmCommand(id=4, req="a91f3c2e")))
    assert _frames(transport)[0]["req"] == "a91f3c2e"


def _ids(transport: AutoAckTransport) -> list[int]:
    return [int(cast(int, frame["id"])) for frame in _frames(transport)]


def test_global_rate_limit_queues_eleventh_and_sends_it_when_window_frees() -> None:
    """Rule 3 says queue on a global breach. Dropping the newest frame was wrong."""
    supervisor, transport, clock, _ = _supervisor()

    for index in range(10):
        _run(supervisor.send(PingCommand(id=index + 1)))
    _run(supervisor.send(PingCommand(id=11)))
    assert len(transport.writes) == 10

    clock.advance(1.0)
    _run(supervisor.send(PingCommand(id=12)))
    assert _ids(transport) == list(range(1, 13))


def test_global_queue_overflow_drops_oldest_non_relay_never_a_relay() -> None:
    supervisor, transport, clock, _ = _supervisor()

    for index in range(10):
        _run(supervisor.send(PingCommand(id=index + 1)))
    for index in range(11, 22):
        _run(supervisor.send(PingCommand(id=index)))
    assert _ids(transport) == list(range(1, 11))

    _run(supervisor.send(RelayCommand(id=99, closed=False)))
    assert _ids(transport)[-1] == 99

    clock.advance(1.0)
    _run(supervisor.tick_cycle())
    sent = _ids(transport)
    assert 11 not in sent
    assert sent[11:] == list(range(12, 22))


def test_can_write_now_only_when_nothing_is_queued_and_the_global_rate_has_room() -> (
    None
):
    """A frame that must not be written late asks first: a queued one would be."""
    supervisor, transport, clock, _ = _supervisor()
    assert supervisor.can_write_now() is True

    for index in range(10):
        _run(supervisor.send(PingCommand(id=index + 1)))
    assert supervisor.can_write_now() is False
    _run(supervisor.send(PingCommand(id=11)))

    clock.advance(1.0)
    assert supervisor.can_write_now() is False
    _run(supervisor.tick_cycle())
    assert _ids(transport)[-1] == 11
    assert supervisor.can_write_now() is True

    _run(supervisor.enter_safe_state("test"))
    assert supervisor.can_write_now() is False


def test_tone_rate_limit_drops_second_tone_inside_two_seconds() -> None:
    supervisor, transport, clock, _ = _supervisor()

    _run(supervisor.send(ToneCommand(id=1, pattern=TonePattern.ALERT, n=1)))
    _run(supervisor.send(ToneCommand(id=2, pattern=TonePattern.OK, n=1)))
    assert len(transport.writes) == 1
    clock.advance(2.0)
    _run(supervisor.send(ToneCommand(id=3, pattern=TonePattern.OK, n=1)))
    assert len(transport.writes) == 2


def test_lcd_rate_limit_drops_third_lcd_in_one_second() -> None:
    supervisor, transport, clock, _ = _supervisor()

    _run(supervisor.send(LcdCommand(id=1, l1="a", l2="b")))
    _run(supervisor.send(LcdCommand(id=2, l1="c", l2="d")))
    _run(supervisor.send(LcdCommand(id=3, l1="e", l2="f")))
    assert len(transport.writes) == 2
    clock.advance(1.0)
    _run(supervisor.send(LcdCommand(id=4, l1="g", l2="h")))
    assert len(transport.writes) == 3


def test_relay_rate_limit_rejects_never_drops() -> None:
    supervisor, transport, clock, _ = _supervisor()

    _run(
        supervisor.on_event(
            TickEvent(dial=5, relay=False, armed=False, lease_ms=0, btns=0, t=0)
        )
    )
    supervisor.arm("a91f3c2e", relay_gated=True)
    _run(supervisor.send(ArmCommand(id=10, req="a91f3c2e")))
    _run(supervisor.on_event(ButtonEvent(which="approve", req="a91f3c2e", t=1)))
    closes = [
        frame
        for frame in _frames(transport)
        if frame.get("cmd") == "relay" and frame.get("closed") is True
    ]
    assert len(closes) == 1
    with pytest.raises(SupervisorRejection):
        _run(supervisor.send(RelayCommand(id=2, closed=True)))
    closes = [
        frame
        for frame in _frames(transport)
        if frame.get("cmd") == "relay" and frame.get("closed") is True
    ]
    assert len(closes) == 1
    clock.advance(1.0)
    _run(supervisor.send(RelayCommand(id=3, closed=False)))
    assert any(
        frame.get("cmd") == "relay" and frame.get("closed") is False
        for frame in _frames(transport)
    )


def test_tick_starvation_enters_safe_state() -> None:
    supervisor, transport, clock, resolved = _supervisor()
    supervisor.track_pending("a91f3c2e")

    _run(supervisor.check_watchdog())
    assert supervisor.healthy is True

    clock.advance(3.001)
    _run(supervisor.check_watchdog())

    assert supervisor.healthy is False
    assert resolved == [("a91f3c2e", Verdict.LINK_LOST)]
    commands = [frame["cmd"] for frame in _frames(transport)]
    assert "relay" in commands
    assert "led" in commands
    assert "flag" in commands
    assert {"cmd": "relay", "closed": False}.items() <= _frames(transport)[
        0
    ].items() or any(
        frame.get("cmd") == "relay" and frame.get("closed") is False
        for frame in _frames(transport)
    )
    assert any(
        frame.get("cmd") == "led" and frame.get("state") == "red"
        for frame in _frames(transport)
    )
    assert any(
        frame.get("cmd") == "flag" and frame.get("up") is True
        for frame in _frames(transport)
    )


def _on_the_wire(
    port: WirePort,
) -> tuple[Supervisor, SerialTransport, Clock, RecordingCallbacks]:
    clock = Clock()
    transport = wired(port)
    callbacks = RecordingCallbacks()
    supervisor = Supervisor(
        transport,
        clock=clock,
        on_resolve_pending=callbacks.on_resolve_pending,
        on_audit=callbacks.on_audit,
    )
    supervisor.track_pending("a91f3c2e")
    return supervisor, transport, clock, callbacks


def test_ticks_waiting_unread_on_the_port_are_not_starvation() -> None:
    """F-1: a busy host is not a silent device.

    Nothing drains the port, the way a request flood kept the event loop from
    reading it, and the watchdog itself runs late. The device kept ticking,
    so no request may be released as link_lost; the ticks stay queued for the
    drain in the order they arrived.
    """
    port = WirePort()
    supervisor, transport, clock, callbacks = _on_the_wire(port)

    clock.advance(1.0)
    port.send(tick_line(1000))
    clock.advance(1.0)
    port.send(tick_line(2000))
    clock.advance(1.5)
    _run(supervisor.check_watchdog())

    assert supervisor.healthy is True
    assert callbacks.released == []
    assert not any(event == AuditEvent.SAFE_STATE for event, _, _ in callbacks.audits)
    assert asyncio.run(_take(transport.read_lines(), 2)) == [
        tick_line(1000),
        tick_line(2000),
    ]


def test_3001_ms_after_the_last_arrived_tick_still_enters_safe_state() -> None:
    """Credit for an arrived tick runs out 3000 ms after the watchdog saw it."""
    port = WirePort()
    supervisor, _, clock, callbacks = _on_the_wire(port)

    clock.advance(1.0)
    port.send(tick_line(1000))
    _run(supervisor.check_watchdog())
    clock.advance(2.999)
    _run(supervisor.check_watchdog())

    assert supervisor.healthy is True
    assert callbacks.released == []

    clock.advance(0.002)
    _run(supervisor.check_watchdog())

    assert supervisor.healthy is False
    assert callbacks.audits[0] == (
        AuditEvent.SAFE_STATE,
        None,
        {"reason": "tick_starvation", "armed": None},
    )
    assert callbacks.order.index(f"audit:{AuditEvent.SAFE_STATE}") < (
        callbacks.order.index("release:a91f3c2e")
    )
    assert callbacks.released == [("a91f3c2e", Verdict.LINK_LOST)]


def test_only_a_growing_tick_count_is_a_tick() -> None:
    supervisor, transport, clock, resolved = _supervisor()
    supervisor.track_pending("a91f3c2e")

    transport.ticks_arrived = 5
    clock.advance(1.0)
    _run(supervisor.check_watchdog())
    transport.ticks_arrived = 2
    clock.advance(1.0)
    _run(supervisor.check_watchdog())
    clock.advance(1.999)
    _run(supervisor.check_watchdog())
    assert supervisor.healthy is True

    clock.advance(0.002)
    _run(supervisor.check_watchdog())

    assert supervisor.healthy is False
    assert resolved == [("a91f3c2e", Verdict.LINK_LOST)]


def test_a_port_that_fails_when_polled_enters_safe_state_as_a_serial_error() -> None:
    port = WirePort()
    supervisor, _, _, callbacks = _on_the_wire(port)
    port.error = OSError("serial port vanished")

    _run(supervisor.check_watchdog())

    assert supervisor.healthy is False
    assert callbacks.audits[0] == (
        AuditEvent.SAFE_STATE,
        None,
        {"reason": "serial_error", "armed": None},
    )
    assert callbacks.released == [("a91f3c2e", Verdict.LINK_LOST)]


def test_three_unparseable_lines_enter_safe_state() -> None:
    supervisor, _, _, resolved = _supervisor()
    supervisor.track_pending("deadbeef")

    _run(supervisor.feed_line(b"not-json\n"))
    _run(supervisor.feed_line(b"{}\n"))
    assert supervisor.healthy is True
    _run(supervisor.feed_line(b"\xff\n"))
    assert supervisor.healthy is False
    assert resolved == [("deadbeef", Verdict.LINK_LOST)]


def test_safe_state_uses_link_lost_not_denied() -> None:
    supervisor, _, clock, resolved = _supervisor()
    supervisor.track_pending("aaaaaaaa")
    clock.advance(3.001)
    _run(supervisor.check_watchdog())
    assert resolved[0][1] == Verdict.LINK_LOST
    assert resolved[0][1] != "denied"


def test_relay_open_succeeds_in_safe_state() -> None:
    supervisor, transport, clock, _ = _supervisor()
    clock.advance(3.001)
    _run(supervisor.check_watchdog())
    before = len(transport.writes)
    _run(supervisor.send(RelayCommand(id=99, closed=False)))
    assert len(transport.writes) == before + 1
    assert _frames(transport)[-1]["closed"] is False


def test_relay_ack_timeout_enters_safe_state() -> None:
    transport = AutoAckTransport()
    transport.timeout_on_relay = True
    clock = Clock()
    resolved: list[tuple[str, str]] = []
    supervisor = Supervisor(
        transport,
        clock=clock,
        on_resolve_pending=lambda request_id, verdict: resolved.append(
            (request_id, verdict)
        ),
    )
    supervisor.track_pending("cccccccc")
    _run(
        supervisor.on_event(
            TickEvent(dial=5, relay=False, armed=False, lease_ms=0, btns=0, t=0)
        )
    )
    supervisor.arm("bbbbbbbb", relay_gated=True)
    _run(supervisor.send(ArmCommand(id=10, req="bbbbbbbb")))
    # Closing after a matching approve must not recurse on a second timeout.
    with pytest.raises(AckTimeout):
        _run(supervisor.on_event(ButtonEvent(which="approve", req="bbbbbbbb", t=1)))
    assert supervisor.healthy is False
    assert resolved == [("cccccccc", Verdict.LINK_LOST)]


class RecordingCallbacks:
    def __init__(self) -> None:
        self.order: list[str] = []
        self.audits: list[tuple[str, str | None, object]] = []
        self.released: list[tuple[str, str]] = []
        self.fail_release_for: set[str] = set()
        self.fail_audit = False

    def on_audit(self, event: str, request_id: str | None, payload: object) -> None:
        self.order.append(f"audit:{event}")
        if self.fail_audit:
            raise RuntimeError("audit store unavailable")
        self.audits.append((event, request_id, payload))

    def on_resolve_pending(self, request_id: str, verdict: str) -> None:
        self.order.append(f"release:{request_id}")
        if request_id in self.fail_release_for:
            raise RuntimeError("release callback failed")
        self.released.append((request_id, verdict))


def _recorded(
    callbacks: RecordingCallbacks,
    transport: AutoAckTransport | None = None,
) -> tuple[Supervisor, AutoAckTransport, Clock]:
    clock = Clock()
    transport = transport or AutoAckTransport()
    supervisor = Supervisor(
        transport,
        clock=clock,
        on_resolve_pending=callbacks.on_resolve_pending,
        on_audit=callbacks.on_audit,
    )
    return supervisor, transport, clock


def _safe_actuators_sent(transport: AutoAckTransport) -> bool:
    frames = _frames(transport)
    return (
        any(f.get("cmd") == "relay" and f.get("closed") is False for f in frames)
        and any(f.get("cmd") == "led" and f.get("state") == "red" for f in frames)
        and any(f.get("cmd") == "flag" and f.get("up") is True for f in frames)
    )


def test_safe_state_audits_safe_state_before_releasing_any_caller() -> None:
    callbacks = RecordingCallbacks()
    supervisor, _, clock = _recorded(callbacks)
    supervisor.track_pending("a91f3c2e")

    clock.advance(3.001)
    _run(supervisor.check_watchdog())

    assert callbacks.order[0] == f"audit:{AuditEvent.SAFE_STATE}"
    assert callbacks.order.index(f"audit:{AuditEvent.SAFE_STATE}") < (
        callbacks.order.index("release:a91f3c2e")
    )
    event, request_id, payload = callbacks.audits[0]
    assert event == AuditEvent.SAFE_STATE
    assert request_id is None
    assert payload == {"reason": "tick_starvation", "armed": None}
    assert callbacks.released == [("a91f3c2e", Verdict.LINK_LOST)]


def test_safe_state_still_actuates_and_releases_others_when_a_release_raises() -> None:
    callbacks = RecordingCallbacks()
    callbacks.fail_release_for = {"aaaaaaaa"}
    supervisor, transport, clock = _recorded(callbacks)
    supervisor.track_pending("aaaaaaaa")
    supervisor.track_pending("bbbbbbbb")

    clock.advance(3.001)
    _run(supervisor.check_watchdog())

    assert supervisor.healthy is False
    assert _safe_actuators_sent(transport)
    assert callbacks.released == [("bbbbbbbb", Verdict.LINK_LOST)]

    supervisor.track_pending("cccccccc")
    _run(supervisor.enter_safe_state("again"))
    assert ("cccccccc", Verdict.LINK_LOST) in callbacks.released


def test_safe_state_still_actuates_and_releases_when_the_audit_raises() -> None:
    callbacks = RecordingCallbacks()
    callbacks.fail_audit = True
    supervisor, transport, clock = _recorded(callbacks)
    supervisor.track_pending("a91f3c2e")

    clock.advance(3.001)
    _run(supervisor.check_watchdog())

    assert callbacks.order.index(f"audit:{AuditEvent.SAFE_STATE}") < (
        callbacks.order.index("release:a91f3c2e")
    )
    assert _safe_actuators_sent(transport)
    assert callbacks.released == [("a91f3c2e", Verdict.LINK_LOST)]


def test_arm_is_refused_in_the_safe_state() -> None:
    supervisor, transport, clock, _ = _supervisor()
    clock.advance(3.001)
    _run(supervisor.check_watchdog())
    before = len(transport.writes)

    with pytest.raises(SupervisorRejection, match="safe state"):
        supervisor.arm("a91f3c2e")
    assert len(transport.writes) == before


class FailingWriteTransport(AutoAckTransport):
    """A serial write that raises the way pyserial does when the port vanishes."""

    def __init__(self, fail_cmd: str) -> None:
        super().__init__()
        self.fail_cmd = fail_cmd

    async def write(self, frame: bytes) -> Ack:
        payload = json.loads(frame.decode("ascii"))
        if payload.get("cmd") == self.fail_cmd:
            self.writes.append(frame)
            raise OSError("serial port vanished")
        return await super().write(frame)


def test_serial_write_error_enters_safe_state_and_releases_link_lost() -> None:
    supervisor, transport, _, resolved = _supervisor(
        transport=FailingWriteTransport("lcd")
    )
    supervisor.track_pending("a91f3c2e")

    with pytest.raises(OSError):
        _run(supervisor.send(LcdCommand(id=1, l1="a", l2="b")))

    assert supervisor.healthy is False
    assert resolved == [("a91f3c2e", Verdict.LINK_LOST)]
    assert _safe_actuators_sent(transport)


def test_stale_queued_arm_and_disarm_never_touch_a_newer_arm() -> None:
    clock = Clock()
    transport = AutoAckTransport()
    resolved_via: list[tuple[str, str, str]] = []
    supervisor = Supervisor(
        transport,
        clock=clock,
        on_resolve=lambda r, v, d: resolved_via.append((r, v, d)),
    )
    _run(
        supervisor.on_event(
            TickEvent(dial=5, relay=False, armed=False, lease_ms=0, btns=0, t=10)
        )
    )
    supervisor.arm("aaaaaaaa")
    for index in range(10):
        _run(supervisor.send(PingCommand(id=index + 1)))
    _run(supervisor.send(ArmCommand(id=19, req="aaaaaaaa")))
    _run(supervisor.send(DisarmCommand(id=20)))
    supervisor.disarm()
    supervisor.arm("bbbbbbbb")
    _run(supervisor.send(ArmCommand(id=21, req="bbbbbbbb")))
    assert _ids(transport) == list(range(1, 11))

    clock.advance(1.0)
    _run(
        supervisor.on_event(
            TickEvent(dial=5, relay=False, armed=False, lease_ms=0, btns=0, t=20)
        )
    )
    after = [frame for frame in _frames(transport)[10:] if frame["cmd"] != "ping"]
    assert [frame["id"] for frame in after] == [20, 21]
    _run(supervisor.on_event(ButtonEvent(which="approve", req="bbbbbbbb", t=30)))
    assert resolved_via == [("bbbbbbbb", Verdict.APPROVED, "human")]


def test_an_armed_ping_waits_for_room_and_for_any_write_in_flight() -> None:
    """A ping never queues behind, crowds out, or overlaps another command."""

    async def scenario() -> None:
        clock = Clock()
        transport = StallingTransport()
        supervisor = Supervisor(transport, clock=clock)
        supervisor.arm("aaaaaaaa")
        await supervisor.send(ArmCommand(id=1, req="aaaaaaaa"))
        for index in range(9):
            await supervisor.send(LedCommand(id=index + 2, state=LedState.RED))

        await supervisor.tick_cycle()
        assert [frame["cmd"] for frame in _frames(transport)].count("ping") == 0

        clock.advance(1.0)
        transport.stall_cmd = "led"
        held = asyncio.create_task(
            supervisor.send(LedCommand(id=20, state=LedState.AMBER))
        )
        await transport.stalled.wait()
        await supervisor.tick_cycle()
        assert [frame["cmd"] for frame in _frames(transport)].count("ping") == 0

        transport.release.set()
        await held
        await supervisor.tick_cycle()
        assert [frame["cmd"] for frame in _frames(transport)][-2:] == ["led", "ping"]

    _run(scenario())


class FlakyActuatorTransport(AutoAckTransport):
    """Writes for the named commands raise until the test heals the port."""

    def __init__(self, failing: set[str]) -> None:
        super().__init__()
        self.failing = failing

    async def write(self, frame: bytes) -> Ack:
        payload = json.loads(frame.decode("ascii"))
        if payload.get("cmd") in self.failing:
            raise OSError("serial port vanished")
        return await super().write(frame)


def test_safe_state_retries_actuators_that_failed_on_an_earlier_entry() -> None:
    """The lease opens the contact; nothing else would show red or raise the flag."""
    transport = FlakyActuatorTransport({"relay", "flag"})
    supervisor, _, clock, _ = _supervisor(transport=transport)

    clock.advance(3.001)
    _run(supervisor.check_watchdog())
    assert supervisor.healthy is False
    assert [frame["cmd"] for frame in _frames(transport)] == ["led"]

    transport.failing.clear()
    _run(supervisor.enter_safe_state("again"))
    retried = _frames(transport)[1:]
    assert [frame["cmd"] for frame in retried] == ["relay", "flag"]
    assert retried[0]["closed"] is False
    assert retried[1]["up"] is True

    before = len(transport.writes)
    _run(supervisor.enter_safe_state("third"))
    assert len(transport.writes) == before
