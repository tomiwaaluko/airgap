"""Serial transports keep the wire boundary testable without an Arduino."""

import asyncio
import json
from collections import deque
from collections.abc import AsyncIterator, Callable, Iterable
from typing import Protocol, cast, runtime_checkable

import serial  # type: ignore[import-untyped]

from airgap.protocol import Ack, TickEvent, decode

_MAX_FRAME_LENGTH = 200
_ACK_TIMEOUT_SECONDS = 0.1
_ACKS_PLACED = 64


class AckTimeout(TimeoutError):
    """Raised when the device does not acknowledge a command in time."""


@runtime_checkable
class Transport(Protocol):
    """Lets the Supervisor use hardware and scripted devices identically."""

    @property
    def connected(self) -> bool: ...

    async def write(self, frame: bytes) -> Ack: ...

    async def read_lines(self) -> AsyncIterator[bytes]: ...

    def poll_ticks(self) -> int: ...

    def newest_tick_t(self) -> int | None: ...

    def lines_before_ack(self, command_id: int) -> int | None: ...

    def acks_arrived(self) -> int: ...

    def ack_ids_after(self, arrived: int) -> list[int]: ...

    def close(self) -> None: ...


class _AckPlaces:
    """Where each recent ack fell among the device's other lines.

    The device's line is FIFO, so the non-ack lines that arrived ahead of an
    ack are exactly the ones the device sent ahead of it. Anyone counting the
    same lines as they are read can then tell whether an event came before or
    after an ack without trusting either clock. Only recent acks are kept: a
    caller asks right after its own write returns, so an old one is never
    wanted, and one evicted reads as unknown, which proves nothing. Every ack
    is counted, though, whatever its id and whether or not a write took it,
    so the ids of the recent ones can be listed by how many came before.
    """

    def __init__(self) -> None:
        self.lines = 0
        self.acks = 0
        self._acks: deque[tuple[int, int]] = deque(maxlen=_ACKS_PLACED)

    def line(self) -> None:
        self.lines += 1

    def ack(self, command_id: int) -> None:
        self.acks += 1
        self._acks.append((command_id, self.lines))

    def lines_before(self, command_id: int) -> int | None:
        for acked, lines in reversed(self._acks):
            if acked == command_id:
                return lines
        return None

    def ids_after(self, arrived: int) -> list[int]:
        newer = self.acks - arrived
        if newer <= 0:
            return []
        return [command_id for command_id, _ in list(self._acks)[-newer:]]


class _SerialPort(Protocol):
    @property
    def in_waiting(self) -> int: ...

    @property
    def is_open(self) -> bool: ...

    def read(self, size: int = 1) -> bytes: ...

    def write(self, data: bytes) -> int: ...

    def close(self) -> None: ...


class _LineAssembler:
    def __init__(self) -> None:
        self._buffer = bytearray()
        self._discarding = False
        self.overflow_count = 0

    def feed(self, chunk: bytes) -> list[bytes]:
        lines: list[bytes] = []
        for byte in chunk:
            if self._discarding:
                if byte == ord("\n"):
                    self._discarding = False
                    self.overflow_count += 1
                continue
            self._buffer.append(byte)
            if byte == ord("\n"):
                lines.append(bytes(self._buffer))
                self._buffer.clear()
            elif len(self._buffer) == _MAX_FRAME_LENGTH:
                self._buffer.clear()
                self._discarding = True
        return lines


class SerialTransport:
    """Uses non-blocking reads so a missing device frame cannot stall the host."""

    def __init__(
        self,
        port: str,
        *,
        serial_factory: Callable[..., _SerialPort] | None = None,
    ) -> None:
        factory = serial_factory or cast(Callable[..., _SerialPort], serial.Serial)
        self._serial = factory(
            port=port,
            baudrate=115200,
            bytesize=serial.EIGHTBITS,
            parity=serial.PARITY_NONE,
            stopbits=serial.STOPBITS_ONE,
            timeout=0,
            write_timeout=0,
            xonxoff=False,
            rtscts=False,
            dsrdtr=False,
        )
        self._assembler = _LineAssembler()
        self._event_lines: deque[bytes] = deque()
        self._acks: dict[int, Ack] = {}
        self._ack_places = _AckPlaces()
        self._ticks_received = 0
        self._newest_tick_t: int | None = None
        self._closed = False

    @property
    def connected(self) -> bool:
        return not self._closed and self._serial.is_open

    @property
    def overflow_count(self) -> int:
        return self._assembler.overflow_count

    async def write(self, frame: bytes) -> Ack:
        """An ack already waiting under this id answered some earlier frame.

        The device cannot ack a frame before it is written, so a late ack left
        over from a reused id is dropped rather than taken as this one's.
        """
        command_id = _command_id(frame)
        self._acks.pop(command_id, None)
        self._serial.write(frame)
        try:
            return await asyncio.wait_for(
                self._wait_for_ack(command_id), timeout=_ACK_TIMEOUT_SECONDS
            )
        except TimeoutError as error:
            raise AckTimeout(f"command {command_id} was not acknowledged") from error

    async def read_lines(self) -> AsyncIterator[bytes]:
        while self.connected:
            if self._event_lines:
                yield self._event_lines.popleft()
                continue
            self._ingest_available()
            await asyncio.sleep(0)

    def poll_ticks(self) -> int:
        """Take what the device already sent, so a busy reader is not a dead link.

        Every line stays queued for `read_lines` in arrival order; this only
        moves bytes off the port and reports how many tick frames have arrived
        in total. The caller owns the clock, so it decides when they count.
        """
        self._ingest_available()
        return self._ticks_received

    def newest_tick_t(self) -> int | None:
        """The device clock as of the last tick taken off the port, read or not.

        This reads nothing from the port, so it is current as of the last
        `poll_ticks`. A press that waited in the queue can be dated against
        ticks still waiting behind it.
        """
        return self._newest_tick_t

    def lines_before_ack(self, command_id: int) -> int | None:
        """Non-ack lines taken off the port ahead of the newest ack for this id.

        Every one of them is queued for `read_lines`, in order, so a reader
        counting what it reads can place the ack before or after any event.
        """
        return self._ack_places.lines_before(command_id)

    def acks_arrived(self) -> int:
        """Ack lines taken off the port so far, whether a write took them or not.

        The device acks every frame once, so a caller counting its own writes
        can tell whether any ack is still owed, whatever ids the acks carry.
        Like `newest_tick_t`, this reads nothing from the port.
        """
        return self._ack_places.acks

    def ack_ids_after(self, arrived: int) -> list[int]:
        """Ids of the acks taken off the port after the first `arrived`, in order.

        Acks are matched on id alone, so a count cannot say which frames have
        been answered; a caller that must know reads the ids here. Only
        recent ones are kept, and one evicted is simply missing, which can
        only leave a frame looking unanswered. This reads nothing either.
        """
        return self._ack_places.ids_after(arrived)

    def close(self) -> None:
        self._closed = True
        self._serial.close()

    async def _wait_for_ack(self, command_id: int) -> Ack:
        while self.connected:
            existing = self._acks.pop(command_id, None)
            if existing is not None:
                return existing
            self._ingest_available()
            await asyncio.sleep(0)
        raise AckTimeout(f"command {command_id} lost its serial link")

    def _ingest_available(self) -> None:
        waiting = self._serial.in_waiting
        if waiting == 0:
            return
        lines = self._assembler.feed(self._serial.read(waiting))
        for line in lines:
            decoded = decode(line)
            if isinstance(decoded, Ack):
                self._acks[decoded.id] = decoded
                self._ack_places.ack(decoded.id)
                continue
            if isinstance(decoded, TickEvent):
                self._ticks_received += 1
                self._newest_tick_t = decoded.t
            self._ack_places.line()
            self._event_lines.append(line)


class MockTransport:
    """Replays device lines deterministically, including malformed device output."""

    def __init__(self, script: Iterable[bytes | None] = ()) -> None:
        self._script = deque(script)
        self._queued_lines: deque[bytes] = deque()
        self._ack_places = _AckPlaces()
        self._ticks_received = 0
        self._newest_tick_t: int | None = None
        self._closed = False
        self.writes: list[bytes] = []

    @property
    def connected(self) -> bool:
        return not self._closed

    async def write(self, frame: bytes) -> Ack:
        command_id = _command_id(frame)
        self.writes.append(frame)
        while self.connected:
            line = self._next_script_line()
            if line is None:
                break
            decoded = decode(line)
            if isinstance(decoded, Ack) and decoded.id == command_id:
                return decoded
            self._queued_lines.append(line)
        raise AckTimeout(f"command {command_id} was not acknowledged")

    async def read_lines(self) -> AsyncIterator[bytes]:
        while self.connected:
            if self._queued_lines:
                yield self._queued_lines.popleft()
                continue
            line = self._next_script_line()
            if line is None:
                return
            yield line

    def poll_ticks(self) -> int:
        """A script line arrives when consumed; one queued by `write` is unread."""
        return self._ticks_received

    def newest_tick_t(self) -> int | None:
        return self._newest_tick_t

    def lines_before_ack(self, command_id: int) -> int | None:
        """Script order is wire order: a line arrives when it is consumed."""
        return self._ack_places.lines_before(command_id)

    def acks_arrived(self) -> int:
        """A scripted ack arrives when consumed, matched to a write or not."""
        return self._ack_places.acks

    def ack_ids_after(self, arrived: int) -> list[int]:
        return self._ack_places.ids_after(arrived)

    def close(self) -> None:
        self._closed = True

    def _next_script_line(self) -> bytes | None:
        if not self._script:
            return None
        line = self._script.popleft()
        if line is None:
            self._closed = True
            return None
        decoded = decode(line)
        if isinstance(decoded, Ack):
            self._ack_places.ack(decoded.id)
            return line
        if isinstance(decoded, TickEvent):
            self._ticks_received += 1
            self._newest_tick_t = decoded.t
        self._ack_places.line()
        return line


def _command_id(frame: bytes) -> int:
    try:
        decoded = json.loads(frame.removesuffix(b"\n").decode("ascii"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ValueError("frame must be an ASCII JSON command") from error
    if not isinstance(decoded, dict):
        raise ValueError("frame must contain an integer command id")
    command_id: object = decoded.get("id")
    if not isinstance(command_id, int) or isinstance(command_id, bool):
        raise ValueError("frame must contain an integer command id")
    return command_id
