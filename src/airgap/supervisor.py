"""Validated device command path: allowlist, clamps, rate limits, fail-closed."""

from __future__ import annotations

import logging
import math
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
_INTERLOCK_WINDOW_US = 30_000_000
_TICK_ARRIVALS_KEPT = 64
_WRITES_KEPT = 512
_DEVICE_CLOCK_DRIFT = 0.01
_MILLIS_RESOLUTION_MS = 1
_PING_INTERVAL_S = 0.5
_PING_INTERVAL_MIN_S = 0.25
_PING_SPREAD_S = 1.5
_PING_RATE_HEADROOM = 5
_RENEW_INTERVAL_S = 3.0
_DEFAULT_DWELL_S = 60
_ARM_DEAD_TIME_S = 2.0
_SAFE_ACTUATORS = (CommandName.RELAY, CommandName.LED, CommandName.FLAG)

_log = logging.getLogger(__name__)


class SupervisorRejection(ValueError):
    """Raised when a caller asks the Supervisor to send a forbidden command."""


class _Sighting(NamedTuple):
    """A tick first seen arriving at `seen_at`, so sent no later than that.

    `position` is its place among the ticks off the wire, so whether it came
    before or after a restart is known from wire order, not the device clock.
    """

    tick_t: int
    position: int
    seen_at: float


class _AckedWrite(NamedTuple):
    """A frame written at host time `written_at` whose ack followed `lines_before`.

    The device cannot ack a frame before it is written, and its line is FIFO,
    so if the line taken as the frame's ack was its own, every device line
    read after the first `lines_before` was sent after `written_at`. No bound
    on how long a line takes to cross is needed. Acks match on id alone, so
    the line may not have been its own; `_VouchingPing` is what survives that.
    """

    written_at: float
    lines_before: int


class _VouchingPing(NamedTuple):
    """A ping acked in time, and the earliest write its ack can vouch from.

    `written_at` and `lines_before` are as for `_AckedWrite`. `since` is when
    the frame written just before the ping was, or one frame further back for
    each frame still owed an ack when the ping was written. Whichever line
    the ping took as its ack, every device line read after it was sent after
    `since`, given at most one extra ack line under an owed id (`_note_ping`).
    """

    written_at: float
    lines_before: int
    since: float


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
        self._lines_read = 0
        self._tick_arrivals: deque[_Sighting] = deque(maxlen=_TICK_ARRIVALS_KEPT)
        self._last_tick_device_t: int | None = None
        self._last_tick_line = 0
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
        self._arm_write: _AckedWrite | None = None
        self._pings: list[_VouchingPing] = []
        self._last_ping_at: float | None = None
        self._ping_missed = False
        self._writes_in_flight = 0
        self._written: deque[float] = deque(maxlen=_WRITES_KEPT)
        self._owed: dict[int, int] = {}
        transport.take_acks()
        self._late_ids: set[int] = set()
        self._approve: ButtonEvent | None = None
        self._approve_seq = 0
        self._approve_host_at: float | None = None
        self._approve_lines_read = 0
        self._approve_prev_tick_t: int | None = None
        self._approve_prev_tick_line = 0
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

    def can_write_now(self) -> bool:
        """True when a frame sent now is never queued under Rule 3.

        It goes to the port, or is dropped by its own limit, before `send`
        first awaits. A queued frame is written on some later send or tick,
        after whatever ran in between, so a caller whose frame is right only
        at the moment it decides, such as an auto-approve LCD (I-9), sends
        only when this holds.
        """
        return (
            not self._in_safe_state
            and not self._global_queue
            and self._global_has_room()
        )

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
        self._forget_acked_writes()
        self._approve = None
        self._approve_seq = 0
        self._approve_host_at = None
        self._approve_lines_read = 0
        self._approve_prev_tick_t = None
        self._approve_prev_tick_line = 0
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
            self._last_tick_line = self._lines_read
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
        sighting before or after a restart. So is every line that is not an
        ack, exactly as the transport counts them ahead of each ack, which is
        what places a press before or after a ping's ack.
        """
        decoded = decode(line)
        if not isinstance(decoded, Ack):
            self._lines_read += 1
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
        self._settle_acks()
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

        The newest tick is also kept with the moment it was seen, by which it
        had been sent, so a press near it is at least so old. That can only
        refuse a press, never vouch for one. A press is judged only after a
        look here, so the ticks waiting behind it are counted.
        """
        arrived = self._transport.poll_ticks()
        now = self._clock()
        if arrived > self._ticks_arrived:
            self._last_tick = now
            newest = self._transport.newest_tick_t()
            if newest is not None:
                self._tick_arrivals.append(_Sighting(newest, arrived, now))
        self._ticks_arrived = arrived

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
        """Drive queued frames, armed pings, renewals and dwell from the clock.

        A waiting request is pinged and a closed contact is renewed; the two
        never overlap, because renewal starts only after the verdict that
        ends pinging.
        """
        await self._drain_global_queue()
        if self._in_safe_state:
            return
        if not self._renewing:
            await self._ping_if_due()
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
            self._forget_acked_writes()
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
        """Read the clock before the frame goes out: an ack cannot precede it.

        A ping also notes then how many earlier frames are still owed an ack,
        because each could yet come back under the ping's id, and so how far
        back its ack vouches (`_vouches_from`). Write times are noted in the
        order frames reach the port: nothing awaits between reading the clock
        and the transport's write.
        """
        if isinstance(cmd, ArmCommand) and cmd.req == self._armed:
            self._note_arm_sent()
        frame = encode(cmd)
        written_at = self._clock()
        self._settle_acks()
        since = self._vouches_from() if isinstance(cmd, PingCommand) else None
        self._written.append(written_at)
        self._owed[cmd.id] = self._owed.get(cmd.id, 0) + 1
        self._writes_in_flight += 1
        try:
            ack = await self._transport.write(frame)
        except AckTimeout:
            self._late_ids.add(cmd.id)
            if isinstance(cmd, RelayCommand) and not self._entering_safe:
                await self.enter_safe_state("ack_timeout")
            raise
        except OSError:
            if not self._entering_safe:
                await self.enter_safe_state("serial_error")
            raise
        finally:
            self._writes_in_flight -= 1
        now = self._clock()
        self._sent_global.append(now)
        if isinstance(cmd, ToneCommand):
            self._sent_tone.append(now)
        elif isinstance(cmd, LcdCommand):
            self._sent_lcd.append(now)
        elif isinstance(cmd, RelayCommand) and cmd.closed is True:
            self._sent_relay.append(now)
        await self._after_write(cmd, ack, generation, written_at, since)
        return ack

    def _settle_acks(self) -> None:
        """Strike off one owed frame for each ack come back under its id.

        This runs before every frame is written, so an ack only ever strikes
        off a frame written before it was read, and each strikes off at most
        one. So when n frames are owed, every earlier frame but n was struck
        off by a different line, whatever frames those lines answered (D1),
        which is what `_note_ping` counts on. A count of acks against frames
        could not show that: an ack line answering none of our frames, read
        before the Supervisor existed or arriving mid-session, stood in for
        one still owed (R2). Such a line strikes off nothing here unless its
        id is owed, and acks read before the Supervisor existed were taken
        and dropped when it started, unlooked at. An ack that comes back
        under another frame's id, or never, leaves its frame owed, and
        nothing else ever strikes it off: while the frame's own ack may still
        be on its way, the host cannot tell that line from an extra one
        (`_vouches_from`). The transport keeps every ack under its id until
        it is taken here, so none is lost to settling however many land in
        one read; dropping all but the newest 64 left the rest owed for good.
        An extra line under the very id of a frame still owed does strike it
        off: nothing in the line tells it from that frame's own ack, which may
        then still be on its way. That is why a ping vouches from one frame
        further back than the frames it leaves owed (`_note_ping`): one such
        line cannot make a press look younger than it is.
        """
        for command_id, count in self._transport.take_acks().items():
            owed = self._owed.get(command_id, 0)
            if owed > count:
                self._owed[command_id] = owed - count
            elif owed:
                del self._owed[command_id]

    def _note_arm_sent(self) -> None:
        """Keep the first write of `arm` R, acked or not, for condition 5.

        A frame whose ack timed out may still have armed the device, so a
        press can carry R from the first write on. A later resend's time
        would make such a press look younger than it is.
        """
        if self._arm_sent_at is None:
            self._arm_sent_at = self._clock()

    def _note_ping(
        self,
        cmd: PingCommand,
        ack: Ack,
        generation: int,
        written_at: float,
        since: float | None,
    ) -> None:
        """Keep a ping only if it was this arm's and its ack can be placed.

        Only an ack inside the deadline gets here; a late one raised instead,
        so it never vouches. Acks are matched on id alone (spec/01), so the
        line a ping takes as its ack need not be the device's answer to it:
        an earlier frame's ack rewritten in transit (D1) or a line answering
        none of our frames (R2) passes as well. So ping k, written while n
        earlier frames were owed, vouches only from `since`, when frame
        k-1-n was written (`_vouches_from`), never from its own write. With at
        most one extra ack line under an owed id, and any number of frames or
        acks lost and of ids rewritten, whichever line the ping took:

        Let B be the latest frame whose own ack was read before ping k was
        written. The device acks frames in the order they reach it and its
        line is FIFO, so every line read after that ack was sent after frame
        B was written, and the ack of a frame before B, unless read by then,
        never arrives. The k-1-n earlier frames struck off by then were struck
        off by as many different lines (`_settle_acks`), each the own ack of
        a frame no later than B, whatever id it carried, or the extra line.
        So k-1-n is at most B, plus one if the extra line came before ping k.

        - The ping took the extra line: then none came before, B is at least
          k-1-n, and a press read after the ping's line was read after B's
          ack, so it was sent after frame B was written.
        - It took a real ack: that is the ack of a frame after B, or it would
          have been read before B's, so a press read after it was sent after
          that frame was written, and B+1 is at least k-1-n.

        Either way the press was sent after frame k-1-n was written. A frame
        or ack lost on the way only removes a line, and a rewritten id only
        changes which frame a line strikes off, never how many lines there
        are. A second extra line under an owed id lets B fall one frame
        further back: this rule does not cover two or more.

        Owed frames count across arms: a late ack from before the arm can
        pass for the arm's, leaving the arm's own owed. Once any command's
        ack under an id was late, that id never vouches either. Pings 30 s old
        can never vouch again and go.
        """
        if (
            since is None
            or not ack.ok
            or cmd.id in self._late_ids
            or generation != self._arm_generation
            or self._armed is None
            or self._in_safe_state
        ):
            return
        lines_before = self._transport.lines_before_ack(cmd.id)
        if lines_before is None:
            return
        now = self._clock()
        self._pings = [
            ping for ping in self._pings if now - ping.written_at < _INTERLOCK_WINDOW_S
        ]
        self._pings.append(_VouchingPing(written_at, lines_before, since))

    def _vouches_from(self) -> float | None:
        """The write a ping written now vouches from: one back per frame owed.

        With nothing owed it is the frame written just before the ping, and
        each frame still owed, its ack lost or on its way, moves it one write
        further back. No owed frame is ever excused for want of an ack. The
        host cannot tell a lost ack from one still in transit behind acks
        each rewritten to the next frame's id, so excusing a frame on any
        later ack let one rewrite and one extra line make a press look a
        frame younger than it is. A frame owed for good costs one write of
        slack for the life of the Supervisor, which closer pings absorb
        (`_ping_interval_s`); it never stops pings vouching. With more frames
        owed than writes kept, a ping vouches for nothing.
        """
        owed = sum(self._owed.values())
        if owed >= len(self._written):
            return None
        return self._written[-1 - owed]

    def _forget_acked_writes(self) -> None:
        self._arm_write = None
        self._pings = []
        self._last_ping_at = None

    async def _ping_if_due(self) -> None:
        """Keep wire-order proof of a press's age while a request waits.

        A ping whose ack comes before a press shows the press originated after
        the frame written just before the ping, or one further back for each
        frame then owed (`_note_ping`), and once the arm is 30 s old that is
        the only thing condition 5 can pass on. Pings 0.5 s apart keep that
        frame recent, and closer together while frames are owed for good
        (`_ping_interval_s`). One turn of the loop writes one ping at most,
        because each can hold its caller, the watchdog or the line reader,
        for a whole ack deadline. Each ping waits for any write in flight and
        for room under the global rate with five slots to spare, so it never
        queues, never displaces a command, and a disarm or a drive_arm's five
        frames never wait behind pings. Its own timeout is the only one
        caught here. A late ack proves nothing and is no fault: Rule 5 still
        answers to ticks and relay acks, not pings.
        """
        if not self._may_ping():
            return
        now = self._clock()
        if self._last_ping_at is not None:
            since_last_us = _us_up(now - self._last_ping_at)
            if since_last_us < _us_up(self._ping_interval_s()):
                return
        self._last_ping_at = now
        try:
            await self.send(PingCommand(id=self._internal_ids.next()))
        except AckTimeout:
            self._ping_missed = True
            _log.info("ping ack missed its deadline; it vouches for no press")
            return
        self._ping_missed = False

    def _ping_interval_s(self) -> float:
        """Space pings so frames owed for good cost a press little of its window.

        With n frames owed a ping vouches from the write n+1 before it. With
        pings d apart and nothing else written, a press sent just before the
        next ping is then at most (n+2)d younger than the write that dates
        it. So d keeps (n+2)d within 1.5 s, from 0.5 s down to 0.25 s, which
        it can for up to four frames owed; beyond that each costs a press
        0.25 s more. Nothing owed or one frame owed leaves pings 0.5 s apart.
        After a ping missed its deadline the line is not answering in time,
        and a ping whose ack is late cannot vouch, so pinging faster could
        not help: 0.5 s until one is answered in time again.
        """
        if self._ping_missed:
            return _PING_INTERVAL_S
        owed = sum(self._owed.values())
        spread = _PING_SPREAD_S / (owed + 2)
        return min(_PING_INTERVAL_S, max(_PING_INTERVAL_MIN_S, spread))

    def _may_ping(self) -> bool:
        return not (
            self._armed is None
            or not self._arm_acked
            or self._human_resolved
            or self._approve_consumed
            or self._in_safe_state
            or self._writes_in_flight
            or self._global_queue
            or not self._ping_has_room()
        )

    def _ping_has_room(self) -> bool:
        self._prune(self._sent_global, _GLOBAL_WINDOW_S)
        return len(self._sent_global) < _GLOBAL_RATE - _PING_RATE_HEADROOM

    async def _after_write(
        self,
        cmd: Command,
        ack: Ack,
        generation: int,
        written_at: float,
        since: float | None,
    ) -> None:
        if isinstance(cmd, PingCommand):
            self._note_ping(cmd, ack, generation, written_at, since)
            return
        if isinstance(cmd, ArmCommand) and ack.ok and cmd.req == self._armed:
            self._seq += 1
            self._arm_ack_seq = self._seq
            self._arm_acked = True
            self._arm_acked_device_t = self._last_tick_device_t
            lines_before = self._transport.lines_before_ack(cmd.id)
            if lines_before is not None:
                self._arm_write = _AckedWrite(written_at, lines_before)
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
        self._approve_lines_read = self._lines_read
        self._approve_prev_tick_t = self._last_tick_device_t
        self._approve_prev_tick_line = self._last_tick_line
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
            and _us_up(self._clock() - self._approve_host_at) >= _INTERLOCK_WINDOW_US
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
        """Condition 5 passes only when host time proves the press under 30 s.

        The press originated when the firmware wrote its frame. When it was
        handled says nothing about when that was: it may have waited in the
        queue, in the port, or on a slow line, with newer ticks behind it
        (R-1). The proof is host time and wire order. A press carrying R was
        written after `arm` R was first written. A press that follows a ping's
        ack on the FIFO line was written after the frame before that ping was
        written (`_note_ping`), or one further back for each frame then owed;
        not after the ping itself, because acks match on id alone and one
        stray line can stand in for the ping's own. Each makes the press
        younger than `now` less that write time, and the least of those must
        be under 30 s; with neither, the press is refused. Pings keep that
        proof current while a request waits.

        No bound on how long a line takes to cross is assumed. spec/01's
        100 ms is the device's deadline for acking a command, not a limit on
        how late an event may arrive, so it vouches for no press. A ping acked
        after the press says nothing about it, one whose ack missed that
        deadline is never kept, and one written while acks were owed vouches
        only from further back, so a slow line refuses rather than approves.

        Device time stays out of the bound; DESIGN F11 makes it diagnostic.
        Subtracting it let a device clock faster than the drift allowed for,
        or a frame that decodes with an inflated `t`, make a press a minute
        old look seconds old. Device time may still refuse: each sighting
        gives an age the press has at least, and a `t` the ticks before it
        rule out is not evidence about this press at all.

        Every age is compared in whole microseconds rounded towards refusing
        (`_us_up`), never as a float: 68.35 - 38.35 is 29.999999999999993,
        which passed a `< 30.0` test for a press 30.000 s old.
        """
        now = self._clock()
        if any(
            self._least_age_us(sighting, press_t, now) >= _INTERLOCK_WINDOW_US
            for sighting in self._tick_arrivals
        ):
            return False
        if not self._press_t_consistent(press_t, now):
            return False
        bounds = [
            _us_up(now - ping.since)
            for ping in self._pings
            if ping.lines_before < self._approve_lines_read
        ]
        if self._arm_sent_at is not None:
            bounds.append(_us_up(now - self._arm_sent_at))
        return bool(bounds) and min(bounds) < _INTERLOCK_WINDOW_US

    def _press_t_consistent(self, press_t: int, now: float) -> bool:
        """A `t` the ticks before the press rule out is a corrupted frame (F4).

        The firmware stamps a loop's frames from one `millis()` and reads the
        buttons before it ticks, so a press is never stamped before the tick
        read ahead of it on the same boot, and a press carrying R cannot
        follow a restart without a new arm. Nor can the device have counted
        more time from that tick to the press than the host has had since a
        frame whose ack came before the tick on the wire: the tick was sent
        after that write and the press before now. Drift is allowed, and one
        millisecond because `millis()` counts whole ones.

        A ping counts here from its own write, not from the earlier frame it
        vouches from. This check only refuses, and a later write time refuses
        more. When the line a ping took was its own ack, the tick really was
        sent after the ping was written, so a true `t` still passes; only a
        stray line standing in for that ack can make it refuse a true one,
        which fails closed. The earlier time would let through a `t` inflated
        by as much as the gap between the two writes. The host's elapsed time
        is rounded down to whole microseconds, so float error only refuses.
        """
        tick_t = self._approve_prev_tick_t
        if tick_t is None:
            return True
        if press_t < tick_t:
            return False
        written = [
            acked.written_at
            for acked in (*self._pings, self._arm_write)
            if acked is not None and acked.lines_before < self._approve_prev_tick_line
        ]
        if not written:
            return True
        elapsed_us = math.floor(
            (now - max(written)) * 1_000_000 * (1 + _DEVICE_CLOCK_DRIFT)
        )
        return (press_t - tick_t - _MILLIS_RESOLUTION_MS) * 1_000 < elapsed_us

    @staticmethod
    def _least_age_us(sighting: _Sighting, press_t: int, now: float) -> int:
        before_ms = press_t - sighting.tick_t
        drift_ms = 0.0
        if before_ms > _INTERLOCK_WINDOW_MS:
            drift_ms = before_ms * _DEVICE_CLOCK_DRIFT
        return _us_up((now - sighting.seen_at) - (before_ms + drift_ms) / 1000)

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
        self._forget_acked_writes()
        self._relay_gated = False

    def _audit(
        self, event: AuditEvent, request_id: str | None, payload: object
    ) -> None:
        if self._on_audit is not None:
            self._on_audit(event, request_id, payload)


def _us_up(seconds: float) -> int:
    """Host seconds as whole microseconds, rounded up: an age errs towards old.

    Host time is a float, so a difference of two readings can land a hair
    under the decimal value it stands for. Rounding an age up to the next
    microsecond refuses there instead; a microsecond is far below anything a
    press 28.0 or 29.9 s old depends on. A monotonic reading under 2**32 s
    carries less than half a microsecond of float error, so no difference
    of two readings is off by a whole one.
    """
    return math.ceil(seconds * 1_000_000)


def _lcd_field(value: str) -> str:
    """Rule 2 strips non-ASCII; C0 controls go too, as each costs six wire bytes.

    JSON escapes every control as a six-byte sequence, so two 16-character
    fields of them overran the 200-byte frame and raised FrameTooLong mid-arm.
    """
    stripped = "".join(char for char in value if 0x20 <= ord(char) < 0x80)
    return stripped[:_LCD_WIDTH]
