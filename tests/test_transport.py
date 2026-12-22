"""Behavioural tests for serial and scripted device transports."""

import asyncio
from collections.abc import AsyncIterator

import pytest

from airgap.protocol import Ack, BootEvent, TickEvent
from airgap.transport import AckTimeout, MockTransport, SerialTransport


async def _collect(lines: AsyncIterator[bytes]) -> list[bytes]:
    return [line async for line in lines]


def test_mock_records_writes_and_replays_normal_tick_stream() -> None:
    transport = MockTransport(
        [
            b'{"ev":"tick","dial":7,"relay":false,"armed":false,"lease_ms":0,"btns":0,"t":1000}\n',
            b'{"id":1,"ok":true}\n',
        ]
    )

    ack = asyncio.run(transport.write(b'{"id":1,"cmd":"ping"}\n'))

    assert ack == Ack(1, True)
    assert transport.writes == [b'{"id":1,"cmd":"ping"}\n']
    assert _collect_lines(asyncio.run(_collect(transport.read_lines()))) == [
        TickEvent(7, False, False, 0, 0, 1000)
    ]


def test_mock_can_model_starvation_garbage_boot_and_disconnect() -> None:
    transport = MockTransport(
        [
            b"garbage\n",
            b'{"ev":"boot","fw":"1.0.0","t":12}\n',
            None,
        ]
    )

    lines = asyncio.run(_collect(transport.read_lines()))

    assert lines == [b"garbage\n", b'{"ev":"boot","fw":"1.0.0","t":12}\n']
    assert not transport.connected
    assert [BootEvent("1.0.0", 12)] == [
        event for event in _collect_lines(lines) if isinstance(event, BootEvent)
    ]


def test_write_times_out_when_no_matching_ack_arrives() -> None:
    transport = MockTransport([b'{"id":2,"ok":true}\n'])

    with pytest.raises(AckTimeout, match="1"):
        asyncio.run(transport.write(b'{"id":1,"cmd":"ping"}\n'))


def test_serial_preserves_events_received_before_the_matching_ack() -> None:
    serial = _FakeSerial(
        [
            b'{"ev":"boot","fw":"1.0.0","t":12}\n{"id":1,"ok":true}\n',
        ]
    )
    transport = SerialTransport("COM_TEST", serial_factory=lambda **_: serial)

    assert asyncio.run(transport.write(b'{"id":1,"cmd":"ping"}\n')) == Ack(1, True)
    assert asyncio.run(_collect(transport.read_lines())) == [
        b'{"ev":"boot","fw":"1.0.0","t":12}\n'
    ]


def test_serial_preserves_events_received_after_the_matching_ack() -> None:
    serial = _FakeSerial(
        [
            b'{"id":1,"ok":true}\n{"ev":"boot","fw":"1.0.0","t":12}\n',
        ]
    )
    transport = SerialTransport("COM_TEST", serial_factory=lambda **_: serial)

    assert asyncio.run(transport.write(b'{"id":1,"cmd":"ping"}\n')) == Ack(1, True)
    assert asyncio.run(_collect(transport.read_lines())) == [
        b'{"ev":"boot","fw":"1.0.0","t":12}\n'
    ]


def test_serial_assembles_three_chunks_into_one_frame() -> None:
    serial = _FakeSerial(
        [
            b'{"ev":"tick","dial":7,',
            b'"relay":false,"armed":false,',
            b'"lease_ms":0,"btns":0,"t":1000}\n',
        ]
    )
    transport = SerialTransport("COM_TEST", serial_factory=lambda **_: serial)

    lines = asyncio.run(_collect(transport.read_lines()))

    assert lines == [
        b'{"ev":"tick","dial":7,"relay":false,"armed":false,"lease_ms":0,"btns":0,"t":1000}\n'
    ]
    assert _collect_lines(lines) == [TickEvent(7, False, False, 0, 0, 1000)]


def test_serial_discards_only_an_overflowed_line_and_recovers() -> None:
    serial = _FakeSerial([b"x" * 200 + b"\nvalid\n"])
    transport = SerialTransport("COM_TEST", serial_factory=lambda **_: serial)

    assert asyncio.run(_collect(transport.read_lines())) == [b"valid\n"]
    assert transport.overflow_count == 1


_TICK_1000, _TICK_2000 = (
    b'{"ev":"tick","dial":7,"relay":false,"armed":false,"lease_ms":0,"btns":0,"t":1000}\n',
    b'{"ev":"tick","dial":7,"relay":false,"armed":false,"lease_ms":0,"btns":0,"t":2000}\n',
)
_BOOT = b'{"ev":"boot","fw":"1.0.0","t":12}\n'


def test_serial_poll_counts_ticks_and_leaves_every_line_for_the_reader() -> None:
    serial = _FakeSerial(
        [_TICK_1000 + b"garbage\n" + _BOOT, b'{"id":1,"ok":true}\n' + _TICK_2000]
    )
    transport = SerialTransport("COM_TEST", serial_factory=lambda **_: serial)

    assert transport.poll_ticks() == 1
    assert asyncio.run(transport.write(b'{"id":1,"cmd":"ping"}\n')) == Ack(1, True)
    assert asyncio.run(_collect(transport.read_lines())) == [
        _TICK_1000,
        b"garbage\n",
        _BOOT,
        _TICK_2000,
    ]
    assert transport.poll_ticks() == 2


def test_mock_counts_a_scripted_tick_when_it_arrives_not_when_it_is_read() -> None:
    transport = MockTransport([_TICK_1000, b'{"id":1,"ok":true}\n', _TICK_2000])

    assert transport.poll_ticks() == 0
    assert asyncio.run(transport.write(b'{"id":1,"cmd":"ping"}\n')) == Ack(1, True)
    assert transport.poll_ticks() == 1
    assert asyncio.run(_collect(transport.read_lines())) == [_TICK_1000, _TICK_2000]
    assert transport.poll_ticks() == 2


_PRESS_1500 = b'{"ev":"btn","which":"approve","req":"a91f3c2e","t":1500}\n'


def test_serial_dates_the_newest_arrived_tick_without_reading_a_line() -> None:
    """R-1: a press can be dated against ticks still waiting behind it."""
    serial = _FakeSerial([_TICK_1000 + _PRESS_1500, _TICK_2000 + b"garbage\n"])
    transport = SerialTransport("COM_TEST", serial_factory=lambda **_: serial)

    assert transport.newest_tick_t() is None
    transport.poll_ticks()
    assert transport.newest_tick_t() == 1000
    transport.poll_ticks()
    assert transport.newest_tick_t() == 2000
    assert asyncio.run(_collect(transport.read_lines())) == [
        _TICK_1000,
        _PRESS_1500,
        _TICK_2000,
        b"garbage\n",
    ]
    assert transport.newest_tick_t() == 2000


def test_mock_dates_a_scripted_tick_when_it_arrives_not_when_it_is_read() -> None:
    transport = MockTransport([_TICK_1000, b'{"id":1,"ok":true}\n', _TICK_2000])

    assert transport.newest_tick_t() is None
    assert asyncio.run(transport.write(b'{"id":1,"cmd":"ping"}\n')) == Ack(1, True)
    assert transport.newest_tick_t() == 1000
    assert asyncio.run(_collect(transport.read_lines())) == [_TICK_1000, _TICK_2000]
    assert transport.newest_tick_t() == 2000


def test_serial_places_each_ack_among_the_lines_that_came_before_it() -> None:
    """The reader counts the same lines, so it can tell what preceded the ack."""
    serial = _FakeSerial(
        [_TICK_1000 + b"garbage\n", b'{"id":1,"ok":true}\n' + _PRESS_1500]
    )
    transport = SerialTransport("COM_TEST", serial_factory=lambda **_: serial)

    transport.poll_ticks()
    assert asyncio.run(transport.write(b'{"id":1,"cmd":"ping"}\n')) == Ack(1, True)

    assert transport.lines_before_ack(1) == 2
    assert transport.lines_before_ack(2) is None
    assert asyncio.run(_collect(transport.read_lines())) == [
        _TICK_1000,
        b"garbage\n",
        _PRESS_1500,
    ]


def test_serial_never_takes_an_ack_that_arrived_before_its_frame_was_written() -> None:
    """A late ack under a reused id answered an earlier frame, not this one."""
    serial = _FakeSerial([b'{"id":1,"ok":true}\n' + _TICK_1000, _TICK_2000])
    transport = SerialTransport("COM_TEST", serial_factory=lambda **_: serial)

    transport.poll_ticks()

    with pytest.raises(AckTimeout):
        asyncio.run(transport.write(b'{"id":1,"cmd":"ping"}\n'))


def test_mock_places_each_ack_in_script_order() -> None:
    transport = MockTransport(
        [_TICK_1000, b"garbage\n", b'{"id":1,"ok":true}\n', _TICK_2000]
    )

    assert asyncio.run(transport.write(b'{"id":1,"cmd":"ping"}\n')) == Ack(1, True)

    assert transport.lines_before_ack(1) == 2
    assert transport.lines_before_ack(2) is None


def test_serial_counts_every_ack_taken_off_the_port_matched_or_not() -> None:
    """An ack no write took still came back, whatever id it carries."""
    serial = _FakeSerial(
        [_TICK_1000, b'{"id":7,"ok":true}\n', b'{"id":1,"ok":true}\n' + _TICK_2000]
    )
    transport = SerialTransport("COM_TEST", serial_factory=lambda **_: serial)

    assert transport.acks_arrived() == 0
    assert asyncio.run(transport.write(b'{"id":1,"cmd":"ping"}\n')) == Ack(1, True)

    assert transport.acks_arrived() == 2


def test_mock_counts_a_scripted_ack_when_it_arrives_matched_or_not() -> None:
    transport = MockTransport(
        [
            b'{"id":7,"ok":true}\n',
            _TICK_1000,
            b'{"id":1,"ok":true}\n',
            b'{"id":9,"ok":false,"err":"busy"}\n',
        ]
    )

    assert transport.acks_arrived() == 0
    assert asyncio.run(transport.write(b'{"id":1,"cmd":"ping"}\n')) == Ack(1, True)
    assert transport.acks_arrived() == 2

    asyncio.run(_collect(transport.read_lines()))

    assert transport.acks_arrived() == 3


def test_serial_lists_ack_ids_in_arrival_order_after_a_count() -> None:
    """An ack read before a caller looked is skipped by passing the count then."""
    serial = _FakeSerial(
        [b'{"id":7,"ok":true}\n', _TICK_1000 + b'{"id":1,"ok":true}\n' + _TICK_2000]
    )
    transport = SerialTransport("COM_TEST", serial_factory=lambda **_: serial)

    transport.poll_ticks()
    before = transport.acks_arrived()
    assert asyncio.run(transport.write(b'{"id":1,"cmd":"ping"}\n')) == Ack(1, True)

    assert before == 1
    assert transport.ack_ids_after(0) == [7, 1]
    assert transport.ack_ids_after(before) == [1]
    assert transport.ack_ids_after(transport.acks_arrived()) == []


def test_serial_lists_only_the_ack_ids_it_still_keeps() -> None:
    """An evicted id is missing, never invented, so it can only look unanswered."""
    acks = b"".join(b'{"id":%d,"ok":true}\n' % n for n in range(1, 71))
    serial = _FakeSerial([acks])
    transport = SerialTransport("COM_TEST", serial_factory=lambda **_: serial)

    transport.poll_ticks()

    assert transport.acks_arrived() == 70
    assert transport.ack_ids_after(0) == list(range(7, 71))
    assert transport.ack_ids_after(68) == [69, 70]


def test_mock_lists_ack_ids_when_they_arrive_matched_or_not() -> None:
    transport = MockTransport(
        [
            b'{"id":7,"ok":true}\n',
            _TICK_1000,
            b'{"id":1,"ok":true}\n',
            b'{"id":9,"ok":false,"err":"busy"}\n',
        ]
    )

    assert asyncio.run(transport.write(b'{"id":1,"cmd":"ping"}\n')) == Ack(1, True)
    assert transport.ack_ids_after(0) == [7, 1]

    asyncio.run(_collect(transport.read_lines()))

    assert transport.ack_ids_after(1) == [1, 9]


def _collect_lines(lines: list[bytes]) -> list[Ack | BootEvent | TickEvent | None]:
    from airgap.protocol import decode

    return [decode(line) for line in lines]


class _FakeSerial:
    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = chunks
        self.is_open = True
        self.written: list[bytes] = []

    @property
    def in_waiting(self) -> int:
        if self._chunks:
            return len(self._chunks[0])
        self.is_open = False
        return 0

    def read(self, _: int) -> bytes:
        return self._chunks.pop(0) if self._chunks else b""

    def write(self, frame: bytes) -> int:
        self.written.append(frame)
        return len(frame)

    def close(self) -> None:
        self.is_open = False
