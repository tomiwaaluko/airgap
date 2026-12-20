"""Validated device command path: allowlist, clamps, rate limits, fail-closed."""

from __future__ import annotations

import logging
import re
import time
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import NamedTuple, cast

from airgap.protocol import (
    Ack,
    ArmCommand,
    BootEvent,
    ButtonEvent,
    Command,
    DisarmCommand,
    Event,
    FlagCommand,
    IdAllocator,
    LcdCommand,
    LeaseExpiredEvent,
    LedCommand,
    PingCommand,
    RelayCommand,
    RelayRenewCommand,
    TickEvent,
    ToneCommand,
    decode,
    encode,
)
from airgap.transport import AckTimeout, Transport
from airgap.vocab import AuditEvent, CommandName, DecidedBy, LedState, Verdict

_ARM_REQ = re.compile(r"^[0-9a-f]{8}$")
_COMMAND_TYPES = (
    PingCommand,
    LedCommand,
    ToneCommand,
    FlagCommand,
    RelayCommand,
    RelayRenewCommand,
    LcdCommand,
    ArmCommand,
    DisarmCommand,
)
_TICK_TIMEOUT_S = 3.0
_GLOBAL_RATE = 10
_GLOBAL_WINDOW_S = 1.0
_GLOBAL_QUEUE_MAX = _GLOBAL_RATE
_TONE_WINDOW_S = 2.0
_LCD_RATE = 2
_LCD_WINDOW_S = 1.0
_RELAY_WINDOW_S = 1.0
_LCD_WIDTH = 16
_INTERLOCK_WINDOW_S = 30.0
_INTERLOCK_WINDOW_MS = 30_000
_TICK_ARRIVALS_KEPT = 64
_LINE_TRANSIT_S = 0.1
_DEVICE_CLOCK_DRIFT = 0.01
_RENEW_INTERVAL_S = 3.0
_DEFAULT_DWELL_S = 60
_ARM_DEAD_TIME_S = 2.0
_SAFE_ACTUATORS = (CommandName.RELAY, CommandName.LED, CommandName.FLAG)

_log = logging.getLogger(__name__)


class SupervisorRejection(ValueError):
    """Raised when a caller asks the Supervisor to send a forbidden command."""


class _Sighting(NamedTuple):
    """A tick first seen at `seen_at` that had not arrived at `looked_at`.

    `position` is its place among the ticks off the wire, so whether it came
    before or after a press is known from wire order, not the device clock.
    """

    tick_t: int
    position: int
    seen_at: float
    looked_at: float | None


class Supervisor:
    """The only module allowed to hand a frame to the transport."""

    def __init__(
        self,
        transport: Transport,
        *,
        clock: Callable[[], float] | None = None,
        on_resolve_pending: Callable[[str, str], None] | None = None,
        on_resolve: Callable[[str, str, str], None] | None = None,
        on_audit: Callable[[str, str | None, object], None] | None = None,
    ) -> None:
        self._transport = transport
        self._clock = clock or time.monotonic
        self._on_resolve_pending = on_resolve_pending
        self._on_resolve = on_resolve
        self._on_audit = on_audit
        self._last_tick = self._clock()
        self._ticks_arrived = 0
        self._ticks_read = 0
        self._last_look: float | None = None
        self._tick_arrivals: deque[_Sighting] = deque(maxlen=_TICK_ARRIVALS_KEPT)
        self._last_tick_device_t: int | None = None
        self._unparseable = 0
        self._pending: list[str] = []
        self._armed: str | None = None
        self._relay_gated = False
        self._dwell_s = _DEFAULT_DWELL_S
        self._seq = 0
        self._arm_acked = False
        self._arm_ack_seq = 0
        self._arm_acked_device_t: int | None = None
        self._arm_sent_at: float | None = None
        self._approve: ButtonEvent | None = None
        self._approve_seq = 0
        self._approve_host_at: float | None = None
        self._approve_ticks_read = 0
        self._approve_prev_tick_t: int | None = None
        self._approve_consumed = False
        self._human_resolved = False
        self._renewing = False
        self._last_renew_at: float | None = None
        self._dwell_deadline: float | None = None
        self._cycle_incomplete = False
        self._dead_until: float | None = None
        self._buttons_released = True
        self._holding = False
        self._arm_generation = 0
        self._healthy = True
        self._in_safe_state = False
        self._entering_safe = False
        self._safe_owed: set[CommandName] = set()
        self._internal_ids = IdAllocator(start=60000)
        self._global_queue: deque[tuple[Command, int]] = deque()
        self._sent_global: deque[float] = deque()
        self._sent_tone: deque[float] = deque()
        self._sent_lcd: deque[float] = deque()
        self._sent_relay: deque[float] = deque()

    @property
    def healthy(self) -> bool:
        return self._healthy

    def arm(
        self,
        request_id: str,
        *,
        relay_gated: bool = False,
        dwell_s: int = _DEFAULT_DWELL_S,
    ) -> None:
        """ARMED is Supervisor state so Rule 4 still holds after resolve (C1).

        The safe state is checked first: arming after it would audit a request
        as armed while nothing can reach the device, and it would sit there
        until it expired instead of being refused as `link_lost` now.
        """
        if not self._healthy:
            raise SupervisorRejection("safe state: link lost")
        if self._armed is not None:
            raise SupervisorRejection("already armed")
        if self._dead_until is not None and self._clock() < self._dead_until:
            raise SupervisorRejection("arming dead time")
        if not self._buttons_released:
            raise SupervisorRejection("buttons not released")
        self._armed = request_id
        self._arm_generation += 1
        self._relay_gated = relay_gated
        self._dwell_s = dwell_s
        self._holding = False
        self._arm_acked = False
        self._arm_ack_seq = 0
        self._arm_acked_device_t = None
        self._arm_sent_at = None
        self._approve = None
        self._approve_seq = 0
        self._approve_host_at = None
        self._approve_ticks_read = 0
        self._approve_prev_tick_t = None
        self._approve_consumed = False
        self._human_resolved = False
        self._renewing = False
        self._last_renew_at = None
        self._dwell_deadline = None
        self._cycle_incomplete = False

    def disarm(self) -> None:
        """Stop holding; ARMED is released only after the contact reopens."""
        self._stop_renewing()
        self._clear_arm_state()

    def track_pending(self, request_id: str) -> None:
        """Seam for AIR-9: pending ids resolved `link_lost` on safe state."""
        self._pending.append(request_id)

    async def on_event(self, ev: Event) -> None:
        if isinstance(ev, TickEvent):
            self._forget_arrivals_on_reset(ev.t)
            self._last_tick = self._clock()
            self._last_tick_device_t = ev.t
            if ev.btns == 0:
                self._buttons_released = True
            await self.tick_cycle()
            return
        if isinstance(ev, ButtonEvent):
            await self._on_button(ev)
            return
        if isinstance(ev, LeaseExpiredEvent):
            await self._on_lease_expired()

    async def send(self, cmd: Command) -> None:
        if not isinstance(cmd, _COMMAND_TYPES):
            raise SupervisorRejection("only typed Command objects are accepted")
        prepared = self._prepare(cmd)
        await self._dispatch(prepared, force=False)

    async def ingest_line(self, line: bytes) -> Event | Ack | None:
        """Every line off the wire passes here so any valid one resets the count.

        Rule 5 counts *consecutive* unparseable lines. A caller that decoded
        valid lines itself would leave the counter climbing across good ticks.
        Ticks are counted here too, in wire order, which is what places each
        sighting before or after a press.
        """
        decoded = decode(line)
        if decoded is None:
            self._unparseable += 1
            if self._unparseable >= 3:
                await self.enter_safe_state("unparseable")
            return None
        self._unparseable = 0
        if isinstance(decoded, TickEvent):
            self._ticks_read += 1
        return decoded

    async def feed_line(self, line: bytes) -> None:
        decoded = await self.ingest_line(line)
        if isinstance(decoded, (ButtonEvent, BootEvent, LeaseExpiredEvent, TickEvent)):
            await self.on_event(decoded)

    async def serve_link(
        self,
        feed: Callable[[bytes], Awaitable[None]] | None = None,
    ) -> None:
        """Broker cannot import transport; this is the only drain off the wire."""
        handler = self.feed_line if feed is None else feed
        lines = cast(AsyncIterator[bytes], self._transport.read_lines())
        async for line in lines:
            await handler(line)

    async def check_watchdog(self) -> None:
        """Rule 5 asks whether the device is ticking, not whether we kept up.

        A tick that has arrived but is still waiting behind request handlers is
        not an absent tick. Counting only handled ticks let a request flood
        hold one past 3000 ms and release the armed request as `link_lost`
        while the device was still ticking (F-1). Reading the port can itself
        fail, which is a serial error and fails closed like any other.
        """
        if self._in_safe_state:
            return
        if not self._transport.connected:
            await self.enter_safe_state("disconnect")
            return
        try:
            self._note_arrived_ticks()
        except OSError:
            await self.enter_safe_state("serial_error")
            return
        if self._clock() - self._last_tick >= _TICK_TIMEOUT_S:
            await self.enter_safe_state("tick_starvation")
            return
        await self.tick_cycle()

    def _note_arrived_ticks(self) -> None:
        """Credit a tick when the Supervisor first sees that it arrived.

        The transport's count is cumulative, so a tick first seen here arrived
        after the previous check: it is credited at most one watchdog period
        after it arrived, never before. Only an increase counts, so a count
        that stalls or goes backwards is never mistaken for a tick. The tick
        itself is still handled in wire order by `serve_link`; nothing is
        consumed here.

        The newest tick is also kept with the moment it was seen and the
        moment of the look before, when it had not yet arrived, so it was sent
        after that look, give or take one line's transit. A look's moment is
        read before the port is: a tick it missed arrived after the port was
        read, not merely after the look returned. A press is judged only after
        a look here, and an acked arm looks too, so the first tick after
        arming is bracketed before the watchdog's next turn.
        """
        looked = self._clock()
        arrived = self._transport.poll_ticks()
        now = self._clock()
        if arrived > self._ticks_arrived:
            self._last_tick = now
            newest = self._transport.newest_tick_t()
            if newest is not None:
                self._tick_arrivals.append(
                    _Sighting(newest, arrived, now, self._last_look)
                )
        self._ticks_arrived = arrived
        self._last_look = looked

    def _forget_arrivals_on_reset(self, device_t: int) -> None:
        """A tick read with an older t than the one before it means a restart.

        Sightings of ticks read before it are on the old clock and would make
        every later press look ancient, so they go. Sightings of ticks read
        since are on the new clock and stay, so a press after the restart is
        still dated by them. Ticks are read in wire order, so every press sent
        before the restart has already been judged.
        """
        if self._last_tick_device_t is None or device_t >= self._last_tick_device_t:
            return
        while (
            self._tick_arrivals and self._tick_arrivals[0].position < self._ticks_read
        ):
            self._tick_arrivals.popleft()

    async def tick_cycle(self) -> None:
        """Drive queued frames, renewals and dwell from the injected clock."""
        await self._drain_global_queue()
        if self._in_safe_state or not self._renewing:
            return
        now = self._clock()
        if self._dwell_deadline is not None and now >= self._dwell_deadline:
            await self._end_dwell()
            return
        if (
            self._last_renew_at is not None
            and now - self._last_renew_at >= _RENEW_INTERVAL_S
        ):
            await self._renew()

    async def enter_safe_state(self, reason: str) -> None:
        """Audit, release, then actuate, and let no callback failure stop it.

        A raising audit or resolve callback must not leave the relay
        uncommanded or the entry guard set, or every later trigger would be
        silently ignored. Failures are logged rather than re-raised because the
        callers are themselves fail-safe paths that must finish.
        """
        if self._entering_safe:
            return
        already = self._in_safe_state
        self._entering_safe = True
        self._in_safe_state = True
        self._healthy = False
        try:
            armed = self._armed
            self._stop_renewing()
            self._global_queue.clear()
            pending = list(self._pending)
            self._pending.clear()
            try:
                if not already or pending:
                    self._guarded(
                        "safe state audit",
                        self._audit,
                        AuditEvent.SAFE_STATE,
                        None,
                        {"reason": reason, "armed": armed},
                    )
                if self._on_resolve_pending is not None:
                    for request_id in pending:
                        self._guarded(
                            "safe state link_lost release",
                            self._on_resolve_pending,
                            request_id,
                            Verdict.LINK_LOST,
                        )
            finally:
                try:
                    if not already:
                        self._safe_owed = set(_SAFE_ACTUATORS)
                    if self._safe_owed:
                        await self._best_effort_safe_actuators()
                finally:
                    self._clear_arm_state()
        finally:
            self._entering_safe = False

    def _guarded(self, what: str, callback: Callable[..., None], *args: object) -> None:
        try:
            callback(*args)
        except Exception:
            _log.exception("%s failed; continuing", what)

    def _prepare(self, cmd: Command) -> Command:
        if isinstance(cmd, LedCommand):
            if cmd.state not in LedState:
                raise SupervisorRejection("led.state is not a valid LED state")
            return cmd
        if isinstance(cmd, ToneCommand):
            return ToneCommand(
                id=cmd.id,
                pattern=cmd.pattern,
                n=min(max(cmd.n, 1), 5),
            )
        if isinstance(cmd, LcdCommand):
            return LcdCommand(
                id=cmd.id,
                l1=_lcd_field(cmd.l1),
                l2=_lcd_field(cmd.l2),
            )
        if isinstance(cmd, ArmCommand):
            if _ARM_REQ.fullmatch(cmd.req) is None:
                raise SupervisorRejection("arm.req must be 8 lowercase hex chars")
            return cmd
        return cmd

    async def _dispatch(self, cmd: Command, *, force: bool) -> Ack | None:
        if self._in_safe_state and not force:
            if not (isinstance(cmd, RelayCommand) and cmd.closed is False):
                raise SupervisorRejection("device is in the safe state")
        if force:
            return await self._write(cmd, self._arm_generation)
        if self._drop_tone(cmd) or self._drop_lcd(cmd):
            return None
        if not isinstance(cmd, RelayCommand):
            return await self._send_rate_limited(cmd)
        if self._reject_relay(cmd):
            raise SupervisorRejection("relay rate limit")
        if cmd.closed is True:
            failed = self._interlock_failure()
            if failed is not None:
                _log.warning(
                    "interlock rejected relay close: condition %s failed",
                    failed,
                )
                raise SupervisorRejection(f"interlock condition {failed} failed")
            self._ensure_human_resolved()
        return await self._write(cmd, self._arm_generation)

    async def _send_rate_limited(self, cmd: Command) -> Ack | None:
        """Rule 3: over the global rate, queue; on overflow drop the oldest.

        Relay commands never reach this queue, so it never drops one and a
        relay frame is never delayed behind queued display traffic. Frames
        already waiting go first so the device sees commands in order.
        """
        await self._drain_global_queue()
        if not self._global_queue and self._global_has_room():
            return await self._write(cmd, self._arm_generation)
        self._global_queue.append((cmd, self._arm_generation))
        while len(self._global_queue) > _GLOBAL_QUEUE_MAX:
            dropped, _ = self._global_queue.popleft()
            _log.warning("global rate limit: dropped oldest queued %s", dropped.cmd)
        return None

    async def _drain_global_queue(self) -> None:
        if self._in_safe_state:
            self._global_queue.clear()
            return
        while self._global_queue and self._global_has_room():
            cmd, generation = self._global_queue.popleft()
            if isinstance(cmd, ArmCommand) and generation != self._arm_generation:
                continue
            if self._drop_tone(cmd) or self._drop_lcd(cmd):
                continue
            await self._write(cmd, generation)

    def _drop_tone(self, cmd: Command) -> bool:
        if not isinstance(cmd, ToneCommand):
            return False
        self._prune(self._sent_tone, _TONE_WINDOW_S)
        return len(self._sent_tone) >= 1

    def _drop_lcd(self, cmd: Command) -> bool:
        if not isinstance(cmd, LcdCommand):
            return False
        self._prune(self._sent_lcd, _LCD_WINDOW_S)
        return len(self._sent_lcd) >= _LCD_RATE

    def _global_has_room(self) -> bool:
        self._prune(self._sent_global, _GLOBAL_WINDOW_S)
        return len(self._sent_global) < _GLOBAL_RATE

    def _reject_relay(self, cmd: Command) -> bool:
        if not isinstance(cmd, RelayCommand) or cmd.closed is False:
            return False
        self._prune(self._sent_relay, _RELAY_WINDOW_S)
        return len(self._sent_relay) >= 1

    async def _write(self, cmd: Command, generation: int) -> Ack:
        if isinstance(cmd, ArmCommand) and cmd.req == self._armed:
            self._note_arm_sent()
        try:
            ack = await self._transport.write(encode(cmd))
        except AckTimeout:
            if isinstance(cmd, RelayCommand) and not self._entering_safe:
                await self.enter_safe_state("ack_timeout")
            raise
        except OSError:
            if not self._entering_safe:
                await self.enter_safe_state("serial_error")
            raise
        now = self._clock()
        self._sent_global.append(now)
        if isinstance(cmd, ToneCommand):
            self._sent_tone.append(now)
        elif isinstance(cmd, LcdCommand):
            self._sent_lcd.append(now)
        elif isinstance(cmd, RelayCommand) and cmd.closed is True:
            self._sent_relay.append(now)
        await self._after_write(cmd, ack, generation)
        return ack

    def _note_arm_sent(self) -> None:
        """Keep the first write of `arm` R, acked or not, for condition 5.

        A frame whose ack timed out may still have armed the device, so a
        press can carry R from the first write on. A later resend's time
        would make such a press look younger than it is.
        """
        if self._arm_sent_at is None:
            self._arm_sent_at = self._clock()

    async def _after_write(self, cmd: Command, ack: Ack, generation: int) -> None:
        if isinstance(cmd, ArmCommand) and ack.ok and cmd.req == self._armed:
            self._seq += 1
            self._arm_ack_seq = self._seq
            self._arm_acked = True
            self._arm_acked_device_t = self._last_tick_device_t
            try:
                self._note_arrived_ticks()
            except OSError:
                await self.enter_safe_state("serial_error")
                raise
            return
        if isinstance(cmd, RelayCommand) and cmd.closed is True:
            if not ack.ok:
                await self._close_failed(f"close ack {ack.err or 'not ok'}")
                return
            self._approve_consumed = True
            self._holding = self._armed is not None
            if self._relay_gated:
                self._start_cycle()
            self._audit(AuditEvent.RELAY_CLOSED, self._armed, {})
            return
        if isinstance(cmd, RelayCommand) and cmd.closed is False:
            await self._after_relay_open()
            return
        if isinstance(cmd, RelayRenewCommand):
            return
        if isinstance(cmd, DisarmCommand) and generation == self._arm_generation:
            self._stop_renewing()
            self._clear_arm_state()

    async def _best_effort_safe_actuators(self) -> None:
        """Owe each actuator until the device acks it; a later entry retries.

        The lease opens the contact within 10 s regardless, but nothing else
        would ever turn the LED red or raise the flag after a failed first try.
        """
        for name in _SAFE_ACTUATORS:
            if name not in self._safe_owed:
                continue
            command = self._safe_actuator(name)
            try:
                ack = await self._dispatch(command, force=True)
            except Exception:
                _log.exception("safe state: %s actuator failed", command.cmd)
                continue
            if ack is not None and ack.ok:
                self._safe_owed.discard(name)

    def _safe_actuator(self, name: CommandName) -> Command:
        if name is CommandName.RELAY:
            return RelayCommand(id=self._internal_ids.next(), closed=False)
        if name is CommandName.LED:
            return LedCommand(id=self._internal_ids.next(), state=LedState.RED)
        return FlagCommand(id=self._internal_ids.next(), up=True)

    def _prune(self, times: deque[float], window: float) -> None:
        now = self._clock()
        while times and now - times[0] >= window:
            times.popleft()

    async def _on_button(self, ev: ButtonEvent) -> None:
        """The safe state has already answered every request as link_lost.

        It stays ARMED while its actuator writes are in flight, so a press
        landing then would otherwise mint a second, human verdict.
        """
        if self._in_safe_state:
            return
        if ev.which in {"deny", "never"}:
            await self._on_deny_or_never(ev)
            return
        if ev.which != "approve":
            return
        try:
            self._note_arrived_ticks()
        except OSError:
            await self.enter_safe_state("serial_error")
            return
        self._seq += 1
        self._approve = ev
        self._approve_seq = self._seq
        self._approve_host_at = self._clock()
        self._approve_ticks_read = self._ticks_read
        self._approve_prev_tick_t = self._last_tick_device_t
        failed = self._interlock_failure()
        if failed is not None:
            _log.warning("interlock rejected button: condition %s failed", failed)
            return
        await self._rule_4a()

    async def _on_deny_or_never(self, ev: ButtonEvent) -> None:
        """Deny is not Rule-4-gated; matching armed id after arm ack is enough."""
        self._seq += 1
        if (
            self._armed is None
            or ev.req != self._armed
            or not self._arm_acked
            or self._seq <= self._arm_ack_seq
            or self._human_resolved
        ):
            return
        request_id = self._armed
        self._audit(AuditEvent.BUTTON, request_id, {"which": ev.which})
        self._audit(
            AuditEvent.RESOLVED,
            request_id,
            {"verdict": Verdict.DENIED, "decided_by": DecidedBy.HUMAN},
        )
        if self._on_resolve is not None:
            self._on_resolve(request_id, Verdict.DENIED, DecidedBy.HUMAN)
        self._human_resolved = True
        if request_id in self._pending:
            self._pending.remove(request_id)
        await self._send_disarm()

    async def _rule_4a(self) -> None:
        self._ensure_human_resolved()
        if self._relay_gated:
            close = RelayCommand(id=self._internal_ids.next(), closed=True)
            try:
                await self._dispatch(close, force=False)
            except SupervisorRejection as exc:
                await self._close_failed(str(exc))
            return
        self._approve_consumed = True
        await self._finish_without_relay()

    async def _close_failed(self, reason: str) -> None:
        """Rule 4a resolved before the close, so a failed close must be loud.

        The verdict already says approved and stays that way; the record has to
        show the contact never held. `relay_opened` carries the fault because
        spec/05 has no close-failure event, and it is written before the open.
        A failing audit is logged and must not stop the open or the disarm.
        """
        request_id = self._armed
        self._approve_consumed = True
        self._holding = False
        self._stop_renewing()
        _log.error("relay close failed for %s: %s", request_id, reason)
        self._guarded(
            "close_failed audit",
            self._audit,
            AuditEvent.RELAY_OPENED,
            request_id,
            {"fault": "close_failed", "reason": reason},
        )
        try:
            await self._dispatch(
                RelayCommand(id=self._internal_ids.next(), closed=False),
                force=False,
            )
        finally:
            await self._send_disarm()

    def _interlock_failure(self) -> int | None:
        if self._armed is None:
            return 1
        if self._approve is None or self._approve_consumed:
            return 2
        if self._approve.which != "approve":
            return 2
        if self._approve.req != self._armed:
            return 3
        if not self._arm_acked or self._approve_seq <= self._arm_ack_seq:
            return 4
        if self._arm_acked_device_t is None:
            return 4
        if self._approve.t <= self._arm_acked_device_t:
            return 4
        if (
            self._approve_host_at is not None
            and self._clock() - self._approve_host_at >= _INTERLOCK_WINDOW_S
        ):
            return 5
        if (
            self._last_tick_device_t is not None
            and self._last_tick_device_t - self._approve.t >= _INTERLOCK_WINDOW_MS
        ):
            return 5
        if not self._press_fresh(self._approve.t):
            return 5
        return None

    def _press_fresh(self, press_t: int) -> bool:
        """Condition 5 passes only when host time shows the press under 30 s.

        When a press is handled says nothing about when it was sent: it may
        have waited in the queue, or in the port while the loop stalled, with
        newer ticks behind it (R-1). Wire order and host time do. A tick read
        before the press was sent before it, and after the look before that
        tick's sighting, less one line's transit, which a healthy link keeps
        inside the 100 ms the device has to ack a command (spec/01). A press
        carrying R was sent after `arm` R was first written. Either makes the
        press younger than the time since, so the least of those must be under
        30 s. Evicted, missing or stall-wide evidence leaves no such bound,
        and the press is refused.

        Device time stays out of that bound; DESIGN F11 makes it diagnostic.
        Subtracting it let a device clock faster than the drift allowed for,
        or a frame that decodes with an inflated `t`, make a press a minute
        old look seconds old, and the old tick period of slack let one 30.9 s
        old through. Device time may still refuse: each sighting gives an age
        the press has at least, and a `t` the ticks before it rule out is not
        evidence about this press at all.
        """
        now = self._clock()
        if any(
            self._least_age_s(sighting, press_t, now) >= _INTERLOCK_WINDOW_S
            for sighting in self._tick_arrivals
        ):
            return False
        before = [
            (sighting.tick_t, sighting.looked_at)
            for sighting in self._tick_arrivals
            if sighting.looked_at is not None
            and sighting.position <= self._approve_ticks_read
        ]
        if not self._press_t_consistent(press_t, now, before[-1] if before else None):
            return False
        bounds = [now - looked_at + _LINE_TRANSIT_S for _, looked_at in before]
        if self._arm_sent_at is not None:
            bounds.append(now - self._arm_sent_at)
        return bool(bounds) and min(bounds) < _INTERLOCK_WINDOW_S

    def _press_t_consistent(
        self, press_t: int, now: float, newest: tuple[int, float] | None
    ) -> bool:
        """A `t` the ticks before the press rule out is a corrupted frame (F4).

        The firmware stamps a loop's frames from one `millis()` and reads the
        buttons before it ticks, so a press is never stamped before the tick
        read ahead of it on the same boot, and a press carrying R cannot
        follow a restart without a new arm. Nor can the device have counted
        more time since the newest tick sighted before the press than the host
        has since the look before that sighting, drift and transit allowed.
        """
        if (
            self._approve_prev_tick_t is not None
            and press_t < self._approve_prev_tick_t
        ):
            return False
        if newest is None:
            return True
        tick_t, looked_at = newest
        elapsed_s = now - looked_at + _LINE_TRANSIT_S
        return press_t - tick_t < elapsed_s * 1000 * (1 + _DEVICE_CLOCK_DRIFT)

    @staticmethod
    def _least_age_s(sighting: _Sighting, press_t: int, now: float) -> float:
        before_ms = press_t - sighting.tick_t
        drift_ms = 0.0
        if before_ms > _INTERLOCK_WINDOW_MS:
            drift_ms = before_ms * _DEVICE_CLOCK_DRIFT
        return (now - sighting.seen_at) - (before_ms + drift_ms) / 1000

    def _ensure_human_resolved(self) -> None:
        if self._human_resolved or self._armed is None:
            return
        request_id = self._armed
        self._audit(AuditEvent.BUTTON, request_id, {"which": "approve"})
        self._audit(
            AuditEvent.RESOLVED,
            request_id,
            {"verdict": Verdict.APPROVED, "decided_by": DecidedBy.HUMAN},
        )
        if self._on_resolve is not None:
            self._on_resolve(request_id, Verdict.APPROVED, DecidedBy.HUMAN)
        self._human_resolved = True
        if request_id in self._pending:
            self._pending.remove(request_id)

    async def _finish_without_relay(self) -> None:
        await self._send_disarm()

    def _start_cycle(self) -> None:
        now = self._clock()
        self._renewing = True
        self._last_renew_at = now
        self._dwell_deadline = now + float(self._dwell_s)
        self._cycle_incomplete = False

    def _stop_renewing(self) -> None:
        self._renewing = False
        self._last_renew_at = None
        self._dwell_deadline = None

    async def _renew(self) -> None:
        await self.send(RelayRenewCommand(id=self._internal_ids.next()))
        self._last_renew_at = self._clock()

    async def _end_dwell(self) -> None:
        self._stop_renewing()
        await self.send(RelayCommand(id=self._internal_ids.next(), closed=False))

    async def _after_relay_open(self) -> None:
        was_holding = self._armed is not None and self._holding
        self._holding = False
        self._stop_renewing()
        if was_holding:
            self._audit(AuditEvent.RELAY_OPENED, self._armed, {})
            await self._send_disarm()

    async def _on_lease_expired(self) -> None:
        mid_dwell = (
            self._armed is not None
            and self._renewing
            and self._dwell_deadline is not None
            and self._clock() < self._dwell_deadline
        )
        if mid_dwell:
            request_id = self._armed
            self._cycle_incomplete = True
            self._stop_renewing()
            self._audit(
                AuditEvent.LEASE_EXPIRED,
                request_id,
                {"cycle_incomplete": True},
            )
            await self._send_disarm()
            return
        self._audit(AuditEvent.LEASE_EXPIRED, None, {})
        await self.send(RelayCommand(id=self._internal_ids.next(), closed=False))

    async def _send_disarm(self) -> None:
        """Clear ARMED before the frame, not after its ack.

        Every caller has already resolved the request or reopened the contact.
        Staying ARMED through the ack wait let a press in that window pass the
        interlock again, and a frame that fails must not leave ARMED stuck. The
        dead time starts first so nothing can arm during the wait, and restarts
        after it so the 2 s still run from the ack.
        """
        send = self._armed is not None and not self._in_safe_state
        self._begin_dead_time()
        self.disarm()
        if not send:
            return
        try:
            await self._dispatch(
                DisarmCommand(id=self._internal_ids.next()),
                force=False,
            )
        except SupervisorRejection:
            pass
        finally:
            self._dead_until = self._clock() + _ARM_DEAD_TIME_S

    def _begin_dead_time(self) -> None:
        self._dead_until = self._clock() + _ARM_DEAD_TIME_S
        self._buttons_released = False

    def _clear_arm_state(self) -> None:
        self._armed = None
        self._holding = False
        self._arm_acked = False
        self._arm_ack_seq = 0
        self._arm_acked_device_t = None
        self._arm_sent_at = None
        self._relay_gated = False

    def _audit(
        self, event: AuditEvent, request_id: str | None, payload: object
    ) -> None:
        if self._on_audit is not None:
            self._on_audit(event, request_id, payload)


def _lcd_field(value: str) -> str:
    """Rule 2 strips non-ASCII; C0 controls go too, as each costs six wire bytes.

    JSON escapes every control as a six-byte sequence, so two 16-character
    fields of them overran the 200-byte frame and raised FrameTooLong mid-arm.
    """
    stripped = "".join(char for char in value if 0x20 <= ord(char) < 0x80)
    return stripped[:_LCD_WIDTH]
