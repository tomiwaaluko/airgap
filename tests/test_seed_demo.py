"""Seed demo data without hardware; refuse SQLite when Postgres is absent."""

from __future__ import annotations

import asyncio
import io
import os
import sys
from collections import deque
from collections.abc import AsyncIterator, Iterator
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import select, text
from sqlalchemy.engine import Engine

from airgap.broker import Broker, RequestStore
from airgap.models import AuditLog, Policy, Request, database_url, session_factory
from airgap.models import engine as application_engine
from airgap.policy import PolicyRule, governing_rule, resolve
from airgap.supervisor import Supervisor
from airgap.transport import MockTransport
from airgap.vocab import AuditEvent, DecidedBy, PolicyAction, Verdict
from airgap.warden import TriageRequest, Warden

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import run_broker  # noqa: E402
import seed_demo  # noqa: E402


class _NoModel:
    def create(self, **kwargs: object) -> object:
        raise RuntimeError("loader test must not call the model")


class _StubClient:
    messages = _NoModel()


class _StubSession:
    def add(self, instance: object) -> None:
        del instance


def test_seed_exits_nonzero_without_database_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("DATABASE_URL", raising=False)
    buf = io.StringIO()
    assert seed_demo.run_seed(stdout=buf) != 0
    text_out = buf.getvalue()
    assert "DATABASE_URL" in text_out
    assert "SQLite" in text_out
    assert text_out.startswith("RED")


def test_seed_exits_nonzero_on_wrong_url_prefix(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DATABASE_URL", "postgresql://airgap@localhost/airgap")
    buf = io.StringIO()
    assert seed_demo.run_seed(stdout=buf) != 0
    assert "postgresql+pg8000://" in buf.getvalue()


def test_policies_keep_auto_approve_envelope_empty() -> None:
    assert all(
        row.action is not PolicyAction.AUTO_APPROVE for row in seed_demo.DEMO_POLICIES
    )
    actions = {row.action for row in seed_demo.DEMO_POLICIES}
    assert PolicyAction.ESCALATE in actions
    assert PolicyAction.BLOCK in actions
    gated = [row for row in seed_demo.DEMO_POLICIES if row.relay_gated]
    assert gated
    assert all(row.action is not PolicyAction.AUTO_APPROVE for row in gated)


def test_history_constants_include_known_tool() -> None:
    matching = [
        row
        for row in seed_demo.DEMO_REQUESTS
        if row.tool_name == seed_demo.HISTORY_TOOL_NAME
    ]
    assert len(matching) >= 2
    assert {row.verdict for row in matching} >= {Verdict.DENIED, Verdict.EXPIRED}


_HOST_ONLY_VERDICTS = {
    (Verdict.DENIED, DecidedBy.POLICY),
    (Verdict.EXPIRED, DecidedBy.SYSTEM),
    (Verdict.LINK_LOST, DecidedBy.SYSTEM),
    (Verdict.DENIED, DecidedBy.SYSTEM),
}


def test_seed_never_forges_a_human_decision_or_a_device_event() -> None:
    """spec/05: only the Supervisor writes `human`, and a seed has no button."""
    for row in seed_demo.DEMO_REQUESTS:
        assert row.decided_by is not DecidedBy.HUMAN, row.id
        assert (row.verdict, row.decided_by) in _HOST_ONLY_VERDICTS, row.id
        assert row.reason.startswith(seed_demo.SYNTHETIC_REASON_PREFIX), row.id
        assert not set(row.audit) & seed_demo.FORBIDDEN_SEED_EVENTS, row.id
        assert AuditEvent.BUTTON not in row.audit


def test_policy_rules_from_rows_keeps_the_stored_dwell_s() -> None:
    rows = [
        seed_demo.PolicySeed(
            tool_pattern="pump.start",
            min_dial=0,
            action=PolicyAction.ESCALATE,
            relay_gated=True,
            dwell_s=15,
        )
    ]
    rules = run_broker.policy_rules_from_rows(rows)
    assert rules[0].dwell_s == 15
    broker = Broker(
        Supervisor(MockTransport()),
        Warden(_StubClient(), _StubSession()),
        on_audit=lambda *_a: None,
        clock=lambda: 0.0,
        policies=rules,
    )
    listed = broker.policies_payload()["policies"]
    assert isinstance(listed, list)
    assert listed[0]["dwell_s"] == 15


def test_demo_dsn_is_not_used_as_test_database() -> None:
    demo = "postgresql+pg8000://airgap:airgap@127.0.0.1:5432/airgap"
    assert _looks_like_demo_dsn(demo)
    assert _looks_like_demo_dsn(demo + "/")
    assert not _looks_like_demo_dsn(
        "postgresql+pg8000://airgap:airgap@127.0.0.1:5432/airgap_test"
    )


def _alembic_config() -> Config:
    config = Config(str(ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(ROOT / "migrations"))
    config.set_main_option("sqlalchemy.url", database_url())
    return config


def _looks_like_demo_dsn(url: str) -> bool:
    """Refuse the DEMO.md operator DSN so pytest cannot wipe seeded history."""
    normalized = url.rstrip("/")
    return "://airgap:airgap@" in normalized and normalized.endswith("/airgap")


def _seed_test_url() -> str | None:
    dedicated = os.environ.get("AIRGAP_TEST_DATABASE_URL", "")
    if dedicated.startswith("postgresql+pg8000://"):
        if _looks_like_demo_dsn(dedicated):
            return None
        return dedicated
    url = os.environ.get("DATABASE_URL", "")
    if url.startswith("postgresql+pg8000://") and not _looks_like_demo_dsn(url):
        return url
    return None


@pytest.fixture(scope="module")
def migrated_engine() -> Iterator[Engine]:
    url = _seed_test_url()
    if url is None:
        reason = (
            "needs AIRGAP_TEST_DATABASE_URL (or a non-demo DATABASE_URL) "
            "postgresql+pg8000://; refuses the DEMO.md DSN"
        )
        if os.environ.get("AIRGAP_REQUIRE_TEST_DATABASE"):
            pytest.fail(reason)
        pytest.skip(reason)
    previous = os.environ.get("DATABASE_URL")
    os.environ["DATABASE_URL"] = url
    application_engine.cache_clear()
    config = _alembic_config()
    command.upgrade(config, "head")
    database = application_engine()
    try:
        yield database
    finally:
        database.dispose()
        application_engine.cache_clear()
        if previous is None:
            os.environ.pop("DATABASE_URL", None)
        else:
            os.environ["DATABASE_URL"] = previous


def test_loader_feeds_broker_history_and_warden_search() -> None:
    rules = run_broker.policy_rules_from_rows(seed_demo.DEMO_POLICIES)
    store = run_broker.request_store_from_rows(seed_demo.DEMO_REQUESTS, policies=rules)
    warden = Warden(_StubClient(), _StubSession())
    broker = Broker(
        Supervisor(MockTransport()),
        warden,
        on_audit=lambda *_a: None,
        clock=lambda: 0.0,
        policies=rules,
        store=store,
    )
    history = broker._history()
    drop = [
        entry
        for entry in history
        if entry.tool_name == seed_demo.HISTORY_TOOL_NAME
    ]
    assert drop
    assert {entry.verdict for entry in drop} >= {
        Verdict.DENIED.value,
        Verdict.EXPIRED.value,
    }
    assert all(entry.decided_by != DecidedBy.HUMAN.value for entry in history)
    pump = store.get("d15a0005")
    assert pump is not None
    assert pump.relay_gated is True
    drop_row = store.get("d15a0001")
    assert drop_row is not None
    assert drop_row.relay_gated is False

    found = warden._run_tool(
        "search_decision_history",
        {"tool_name": seed_demo.HISTORY_TOOL_NAME},
        TriageRequest(
            request_id="d15a0001",
            actor="test",
            tool_name=seed_demo.HISTORY_TOOL_NAME,
            tool_args={},
            justification="loader",
        ),
        policies=rules,
        dial=0,
        history=history,
    )
    assert isinstance(found, list)
    assert any(row["tool_name"] == seed_demo.HISTORY_TOOL_NAME for row in found)


def test_live_broker_refuses_missing_serial_port(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("AIRGAP_SERIAL_PORT", raising=False)
    with pytest.raises(SystemExit, match="AIRGAP_SERIAL_PORT"):
        run_broker.require_serial_port()
    buf = io.StringIO()
    assert run_broker.run_broker(stdout=buf) != 0
    assert "AIRGAP_SERIAL_PORT" in buf.getvalue()


_BOOT = b'{"ev":"boot","fw":"1.0.0","t":12}\n'


class _QueuedBootTransport:
    """Ingests a boot line into `_event_lines` the way SerialTransport does."""

    def __init__(self, pending: list[bytes]) -> None:
        self._pending = deque(pending)
        self._event_lines: deque[bytes] = deque()
        self._closed = False

    @property
    def connected(self) -> bool:
        return not self._closed

    def _ingest_available(self) -> None:
        if self._pending:
            self._event_lines.append(self._pending.popleft())

    async def read_lines(self) -> AsyncIterator[bytes]:
        while self.connected:
            if self._event_lines:
                yield self._event_lines.popleft()
                continue
            return

    def close(self) -> None:
        self._closed = True


class _SilentBootTransport:
    def __init__(self) -> None:
        self._event_lines: deque[bytes] = deque()
        self._closed = False

    @property
    def connected(self) -> bool:
        return not self._closed

    def _ingest_available(self) -> None:
        return


def test_boot_wait_does_not_consume_queued_line() -> None:
    transport = _QueuedBootTransport([_BOOT])
    err = asyncio.run(run_broker.wait_for_boot_queued(transport, timeout_s=0.05))
    assert err is None
    assert run_broker.boot_queued(transport)
    assert _BOOT in transport._event_lines

    async def _first() -> bytes | None:
        async for line in transport.read_lines():
            return line
        return None

    leftover = asyncio.run(_first())
    assert leftover == _BOOT


def test_boot_wait_silent_transport_fails_closed() -> None:
    err = asyncio.run(
        run_broker.wait_for_boot_queued(_SilentBootTransport(), timeout_s=0.05)
    )
    assert err is not None
    assert "boot" in err.lower()


def test_missing_anthropic_key_does_not_raise_from_setup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    buf = io.StringIO()
    warden = run_broker.warden_from_env(_StubSession(), stdout=buf)
    assert "ANTHROPIC_API_KEY" in buf.getvalue()
    assert "RED" in buf.getvalue()
    result = warden.triage(
        TriageRequest(
            request_id="d15a00ff",
            actor="test",
            tool_name="db.drop_table",
            tool_args={},
            justification="loader",
        ),
        dial=0,
    )
    assert result.proposal is PolicyAction.ESCALATE


@pytest.fixture
def empty_demo_tables(migrated_engine: Engine) -> None:
    with migrated_engine.begin() as connection:
        connection.execute(
            text("TRUNCATE TABLE warden_assessments RESTART IDENTITY CASCADE")
        )
        connection.execute(text("TRUNCATE TABLE requests CASCADE"))
        connection.execute(text("TRUNCATE TABLE policies CASCADE"))
        connection.execute(text("TRUNCATE TABLE audit_log RESTART IDENTITY"))


def test_seed_makes_search_decision_history_return_rows(
    empty_demo_tables: None,
) -> None:
    buf = io.StringIO()
    assert seed_demo.run_seed(stdout=buf) == 0
    assert seed_demo.HISTORY_TOOL_NAME in buf.getvalue()

    with session_factory()() as session:
        history = seed_demo.history_for_tool(session, seed_demo.HISTORY_TOOL_NAME)
        assert history
        assert {entry.verdict for entry in history} >= {
            Verdict.DENIED.value,
            Verdict.EXPIRED.value,
        }
        assert not list(
            session.scalars(
                select(Request).where(Request.decided_by == DecidedBy.HUMAN.value)
            )
        )
        audit_rows = list(session.scalars(select(AuditLog)))
        assert audit_rows
        events = {row.event for row in audit_rows}
        assert not events & {event.value for event in seed_demo.FORBIDDEN_SEED_EVENTS}
        assert all(
            isinstance(row.payload, dict) and row.payload.get("synthetic") is True
            for row in audit_rows
        )
        patterns = set(session.scalars(select(Policy.tool_pattern)))
        assert "db.drop_*" in patterns
        assert "pump.start" in patterns
        pump = session.get(Policy, "pump.start")
        assert pump is not None
        assert pump.relay_gated is True
        assert pump.action != PolicyAction.AUTO_APPROVE.value
        assert session.get(Request, "d15a0001") is not None

    buf2 = io.StringIO()
    assert seed_demo.run_seed(stdout=buf2) == 0
    assert "already present" in buf2.getvalue()


def _policy(
    pattern: str, action: PolicyAction, *, min_dial: int = 0, relay_gated: bool = False
) -> PolicyRule:
    return PolicyRule(
        tool_pattern=pattern,
        min_dial=min_dial,
        action=action,
        relay_gated=relay_gated,
    )


def test_a_written_never_block_survives_a_restart_behind_a_broader_row(
    empty_demo_tables: None,
) -> None:
    """DESIGN §12 Q1 and E-3: reloaded in whatever order Postgres returns it."""
    write = run_broker.policy_writer(session_factory())
    write(_policy("db.*", PolicyAction.AUTO_APPROVE, min_dial=11), "ui")
    write(_policy("db.drop_*", PolicyAction.ESCALATE, relay_gated=True), "seed")
    write(_policy("db.drop_table", PolicyAction.BLOCK), "system")
    write(_policy("db.drop_*", PolicyAction.BLOCK, relay_gated=True), "system")

    with session_factory()() as session:
        rules, _ = run_broker.load_demo_state(session)
        stored = session.get(Policy, "db.drop_*")
        assert stored is not None
        assert (stored.action, stored.relay_gated, stored.updated_by) == (
            PolicyAction.BLOCK.value,
            True,
            "system",
        )
        assert stored.updated_at is not None

    assert sorted(rule.tool_pattern for rule in rules) == [
        "db.*",
        "db.drop_*",
        "db.drop_table",
    ]
    for order in (rules, rules[::-1]):
        for tool_name in ("db.drop_table", "db.drop_users"):
            rule = governing_rule(tool_name, order)
            for dial in range(11):
                assert resolve(PolicyAction.AUTO_APPROVE, rule, dial) is (
                    PolicyAction.BLOCK
                ), (tool_name, dial)
        assert (
            resolve(PolicyAction.AUTO_APPROVE, governing_rule("db.read", order), 0)
            is PolicyAction.AUTO_APPROVE
        )


class _RecordingSession:
    def __init__(self, merged: list[object]) -> None:
        self._merged = merged

    def __enter__(self) -> _RecordingSession:
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def begin(self) -> _RecordingSession:
        return self

    def merge(self, instance: object) -> None:
        self._merged.append(instance)


def test_live_broker_wires_the_policy_write_through(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    merged: list[object] = []
    captured: dict[str, object] = {}

    def fake_create_app(**kwargs: object) -> object:
        captured.update(kwargs)
        return object()

    monkeypatch.setattr(run_broker, "require_serial_port", lambda: "COM-TEST")
    monkeypatch.setattr(
        run_broker,
        "tokens_from_env",
        lambda: {"agent": "a", "ui": "u", "ui_ro": "r"},
    )
    monkeypatch.setattr(run_broker, "database_url", lambda: "")
    monkeypatch.setattr(
        run_broker, "SerialTransport", lambda port: _QueuedBootTransport([_BOOT])
    )
    monkeypatch.setattr(
        run_broker, "session_factory", lambda: lambda: _RecordingSession(merged)
    )
    monkeypatch.setattr(
        run_broker, "load_demo_state", lambda session: ([], RequestStore())
    )
    monkeypatch.setattr(run_broker, "warden_from_env", lambda *a, **k: object())
    monkeypatch.setattr(run_broker, "Supervisor", lambda transport: object())
    monkeypatch.setattr(run_broker, "create_app", fake_create_app)
    monkeypatch.setattr(run_broker, "run", lambda app, port: None)

    assert run_broker.run_broker(stdout=io.StringIO()) == 0

    write = captured["on_policy_write"]
    assert callable(write)
    write(_policy("db.drop_table", PolicyAction.BLOCK), "system")
    assert len(merged) == 1
    row = merged[0]
    assert isinstance(row, Policy)
    assert (row.tool_pattern, row.action, row.updated_by) == (
        "db.drop_table",
        PolicyAction.BLOCK.value,
        "system",
    )
