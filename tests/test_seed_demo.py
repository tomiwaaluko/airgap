"""Seed demo data without hardware; refuse SQLite when Postgres is absent."""

from __future__ import annotations

import asyncio
import io
import os
import random
import sys
import threading
from collections import deque
from collections.abc import AsyncIterator, Iterator, Sequence
from datetime import UTC, datetime
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, text
from sqlalchemy.dialects import postgresql
from sqlalchemy.dialects.postgresql import Insert
from sqlalchemy.engine import Engine
from sqlalchemy.exc import DBAPIError
from sqlalchemy.sql.elements import TextClause
from test_supervisor import AutoAckTransport, Clock

from airgap.audit import verify_chain
from airgap.broker import (
    MAX_TOOL_PATTERN_BYTES,
    ApprovalIn,
    Broker,
    RequestStore,
    create_app,
)
from airgap.models import AuditLog, Policy, Request, database_url, session_factory
from airgap.models import engine as application_engine
from airgap.policy import PolicyRule, literal_pattern, resolve, strictest_rule
from airgap.protocol import ButtonEvent, TickEvent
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

_UI_ORIGIN = "http://127.0.0.1:5173"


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
            rule = strictest_rule(tool_name, order)
            for dial in range(11):
                assert resolve(PolicyAction.AUTO_APPROVE, rule, dial) is (
                    PolicyAction.BLOCK
                ), (tool_name, dial)
        assert (
            resolve(PolicyAction.AUTO_APPROVE, strictest_rule("db.read", order), 0)
            is PolicyAction.AUTO_APPROVE
        )


class _RecordingSession:
    def __init__(self, executed: list[object]) -> None:
        self._executed = executed

    def __enter__(self) -> _RecordingSession:
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def begin(self) -> _RecordingSession:
        return self

    def execute(self, statement: object) -> None:
        self._executed.append(statement)


def test_live_broker_wires_the_policy_write_through(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    executed: list[object] = []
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
        run_broker, "session_factory", lambda: lambda: _RecordingSession(executed)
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
    assert len(executed) == 2
    timeouts, statement = executed
    assert isinstance(timeouts, TextClause)
    compiled_timeouts = timeouts.compile(dialect=postgresql.dialect())
    sql = " ".join(str(compiled_timeouts).split())
    assert "set_config('lock_timeout', %(lock_timeout)s, true)" in sql
    assert "set_config('statement_timeout', %(statement_timeout)s, true)" in sql
    assert compiled_timeouts.params == {
        "lock_timeout": f"{run_broker.POLICY_WRITE_LOCK_TIMEOUT_MS}ms",
        "statement_timeout": f"{run_broker.POLICY_WRITE_STATEMENT_TIMEOUT_MS}ms",
    }
    assert 0 < run_broker.POLICY_WRITE_LOCK_TIMEOUT_MS
    assert run_broker.POLICY_WRITE_LOCK_TIMEOUT_MS < (
        run_broker.POLICY_WRITE_STATEMENT_TIMEOUT_MS
    )
    assert run_broker.POLICY_WRITE_STATEMENT_TIMEOUT_MS <= 500
    assert isinstance(statement, Insert)
    compiled = statement.compile(dialect=postgresql.dialect())
    params = compiled.params
    assert (params["tool_pattern"], params["action"], params["updated_by"]) == (
        "db.drop_table",
        PolicyAction.BLOCK.value,
        "system",
    )
    assert str(compiled).endswith(
        "ON CONFLICT (tool_pattern) DO UPDATE SET action = excluded.action, "
        "updated_at = excluded.updated_at, updated_by = excluded.updated_by"
    )


def test_rerunning_the_seed_keeps_a_persisted_never_block(
    empty_demo_tables: None,
) -> None:
    """A re-seed merged its rows over the table and turned a NEVER back to escalate.

    DESIGN §12 Q1 makes NEVER persist; a demo script is not a way around it.
    A seed row that is missing is still put back.
    """
    assert seed_demo.run_seed(stdout=io.StringIO()) == 0
    write = run_broker.policy_writer(session_factory())
    write(_policy("db.drop_*", PolicyAction.BLOCK), "system")
    write(_policy("pump.start", PolicyAction.BLOCK, relay_gated=True), "system")
    with session_factory()() as session, session.begin():
        shell = session.get(Policy, "shell.exec")
        assert shell is not None
        session.delete(shell)

    buf = io.StringIO()
    assert seed_demo.run_seed(stdout=buf) == 0
    assert "already present" in buf.getvalue()

    with session_factory()() as session:
        rows = {row.tool_pattern: row for row in session.scalars(select(Policy))}
    assert {pattern: (row.action, row.updated_by) for pattern, row in rows.items()} == {
        "db.drop_*": (PolicyAction.BLOCK.value, "system"),
        "pump.start": (PolicyAction.BLOCK.value, "system"),
        "shell.exec": (PolicyAction.BLOCK.value, seed_demo.UPDATED_BY),
    }
    assert rows["pump.start"].relay_gated is True


def _stored_policy(pattern: str, **fields: object) -> None:
    with session_factory()() as session, session.begin():
        session.add(
            Policy(
                tool_pattern=pattern,
                updated_at=datetime.now(UTC),
                updated_by="ui",
                **fields,
            )
        )


def _db_broker(
    policies: Sequence[PolicyRule], *, store_edits: bool = False
) -> tuple[Broker, object]:
    clock = Clock()
    app = create_app(
        supervisor=Supervisor(AutoAckTransport(), clock=clock),
        warden=Warden(_StubClient(), _StubSession()),
        on_audit=lambda *_a: None,
        clock=clock,
        policies=policies,
        origin_allowlist=(_UI_ORIGIN,),
        csrf_secret="csrf-test",
        on_policy_write=run_broker.policy_writer(session_factory()),
        on_policy_edit=(
            run_broker.policy_editor(session_factory()) if store_edits else None
        ),
    )
    return app.state.broker, app


async def _press_never_on(broker: Broker, tool_name: str) -> None:
    """Escalate one request for `tool_name` and answer it NEVER at the device."""
    await broker.on_event(
        TickEvent(dial=0, relay=False, armed=False, lease_ms=0, btns=0, t=100)
    )
    await broker.pump()
    task = asyncio.create_task(
        broker.request_approval(
            ApprovalIn(
                actor="claude-code/session-4f2a",
                tool_name=tool_name,
                tool_args={},
                justification="persistence test",
            )
        )
    )
    for _ in range(200):
        if broker.armed_id is not None:
            break
        await asyncio.sleep(0)
    request_id = broker.armed_id
    assert request_id is not None
    await broker.on_event(
        TickEvent(dial=0, relay=False, armed=True, lease_ms=0, btns=0, t=10_100)
    )
    await broker.on_event(ButtonEvent(which="never", req=request_id, t=10_150))
    out = await asyncio.wait_for(task, timeout=5)
    assert (out.verdict, out.decided_by) == (Verdict.DENIED, DecidedBy.HUMAN)


@pytest.mark.parametrize(
    "in_memory",
    [
        (),
        (_policy("pump.start", PolicyAction.ESCALATE),),
    ],
    ids=("row_missing", "row_stale"),
)
def test_never_from_a_broker_with_a_stale_table_keeps_the_stored_settings(
    empty_demo_tables: None,
    in_memory: tuple[PolicyRule, ...],
) -> None:
    """The write-through stored the broker's whole row, read at its startup.

    A row added or changed in the table since then lost its `relay_gated`,
    `dwell_s` and `min_dial` to the broker's stale copy or to the defaults.
    NEVER decides only the action.
    """
    _stored_policy(
        "pump.start",
        min_dial=5,
        action=PolicyAction.ESCALATE.value,
        relay_gated=True,
        dwell_s=120,
    )
    broker, _ = _db_broker(in_memory)

    async def scenario() -> None:
        await broker.startup()
        await _press_never_on(broker, "pump.start")

    try:
        asyncio.run(scenario())
    finally:
        broker.close()

    with session_factory()() as session:
        stored = session.get(Policy, "pump.start")
        assert stored is not None
        assert (
            stored.action,
            stored.updated_by,
            stored.relay_gated,
            stored.dwell_s,
            stored.min_dial,
        ) == (PolicyAction.BLOCK.value, "system", True, 120, 5)


def test_an_out_of_range_edit_cannot_stop_never_surviving_a_restart(
    empty_demo_tables: None,
) -> None:
    """An unbounded `min_dial` reached the NEVER write-through and Postgres refused it.

    After the restart the tool was back on its stored auto_approve row.
    """
    _stored_policy(
        "db.drop_table",
        min_dial=10,
        action=PolicyAction.AUTO_APPROVE.value,
        relay_gated=False,
        dwell_s=60,
    )
    with session_factory()() as session:
        rules, _ = run_broker.load_demo_state(session)
    broker, app = _db_broker(rules)

    async def scenario() -> None:
        await broker.startup()
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://127.0.0.1"
        ) as client:
            put = await client.put(
                "/policies/db.drop_table",
                json={
                    "action": "auto_approve",
                    "min_dial": 100_000,
                    "relay_gated": False,
                    "dwell_s": 100_000,
                },
                headers={
                    "Authorization": f"Bearer {broker.tokens_by_scope['ui']}",
                    "Origin": _UI_ORIGIN,
                    "X-CSRF-Token": "csrf-test",
                },
            )
        assert put.status_code == 422
        await _press_never_on(broker, "db.drop_table")

    try:
        asyncio.run(scenario())
    finally:
        broker.close()

    with session_factory()() as session:
        reloaded, _ = run_broker.load_demo_state(session)
    rule = strictest_rule("db.drop_table", reloaded)
    for dial in range(11):
        assert resolve(PolicyAction.AUTO_APPROVE, rule, dial) is PolicyAction.BLOCK


def _sqlstate(exc: BaseException | None) -> object:
    args = getattr(getattr(exc, "orig", None), "args", ())
    if args and isinstance(args[0], dict):
        return args[0].get("C")
    return None


def _write_behind_a_held_row_lock(
    write: object, *extra: object
) -> tuple[bool, BaseException | None]:
    """Run one policy write while another transaction holds the row it updates.

    Returns whether the write was still waiting after 5 s, and what it raised.
    The lock is released either way, so a write that waited still finishes.
    `extra` follows the rule and `updated_by`, as a dashboard edit's row does.
    """
    assert callable(write)
    outcome: list[BaseException | None] = []

    def attempt() -> None:
        try:
            write(_policy("db.drop_table", PolicyAction.BLOCK), "system", *extra)
        except Exception as exc:
            outcome.append(exc)
        else:
            outcome.append(None)

    holder = session_factory()()
    thread = threading.Thread(target=attempt, daemon=True)
    try:
        holder.execute(
            select(Policy)
            .where(Policy.tool_pattern == "db.drop_table")
            .with_for_update()
        )
        thread.start()
        thread.join(timeout=5)
        waited = thread.is_alive()
    finally:
        holder.rollback()
        holder.close()
    thread.join(timeout=30)
    assert not thread.is_alive()
    return waited, outcome[0]


def _stored_action(pattern: str) -> object:
    with session_factory()() as session:
        stored = session.get(Policy, pattern)
        return None if stored is None else stored.action


def test_a_never_write_behind_a_held_row_lock_fails_fast_and_a_retry_stores_it(
    empty_demo_tables: None,
) -> None:
    """The write runs on the event loop, inside the press, before the disarm.

    With no lock timeout, a row lock held by any other session stopped the
    whole loop there: no disarm, no ticks handled, no lease renewal. The
    write must fail instead, and be stored by a later retry.
    """
    _stored_policy(
        "db.drop_table",
        min_dial=0,
        action=PolicyAction.ESCALATE.value,
        relay_gated=False,
        dwell_s=60,
    )
    write = run_broker.policy_writer(session_factory())

    waited, raised = _write_behind_a_held_row_lock(write)

    assert not waited, "the NEVER write waited on a held row lock"
    assert isinstance(raised, DBAPIError), raised
    assert _sqlstate(raised) == "55P03", raised
    assert _stored_action("db.drop_table") == PolicyAction.ESCALATE.value
    write(_policy("db.drop_table", PolicyAction.BLOCK), "system")
    assert _stored_action("db.drop_table") == PolicyAction.BLOCK.value


def test_the_statement_timeout_bounds_a_never_write_on_its_own(
    empty_demo_tables: None,
) -> None:
    """The statement timeout still fires when the lock timeout would not."""
    _stored_policy(
        "db.drop_table",
        min_dial=0,
        action=PolicyAction.ESCALATE.value,
        relay_gated=False,
        dwell_s=60,
    )
    write = run_broker.policy_writer(
        session_factory(), lock_timeout_ms=60_000, statement_timeout_ms=200
    )

    waited, raised = _write_behind_a_held_row_lock(write)

    assert not waited, "the NEVER write outlived its statement timeout"
    assert isinstance(raised, DBAPIError), raised
    assert _sqlstate(raised) == "57014", raised
    assert _stored_action("db.drop_table") == PolicyAction.ESCALATE.value


def _incompressible_tool_name(pattern_bytes: int, *, seed: int) -> str:
    """Random text, glob metacharacters included, whose NEVER pattern fills
    exactly `pattern_bytes` bytes of UTF-8."""
    rng = random.Random(seed)
    alphabet = [chr(code) for code in range(0x21, 0x7F)] + [
        "\u00e9",
        "\u4e2d",
        "\U0001f600",
    ]
    name = ""
    size = 0
    while True:
        char = rng.choice(alphabet)
        width = len(literal_pattern(char).encode("utf-8"))
        if size + width > pattern_bytes - 4:
            break
        name += char
        size += width
    name += "a" * (pattern_bytes - size)
    assert len(literal_pattern(name).encode("utf-8")) == pattern_bytes
    return name


def test_the_longest_accepted_tool_name_has_a_storable_never_row(
    empty_demo_tables: None,
) -> None:
    """A few KB of incompressible `tool_name` made the NEVER row unstorable.

    PostgreSQL refused its primary-key entry ("index row size ... exceeds
    btree version 4 maximum 2704"), so the block held only until a restart.
    The request bound keeps every accepted name's NEVER row storable.
    """
    oversized = _incompressible_tool_name(4000, seed=7)
    write = run_broker.policy_writer(session_factory())
    with pytest.raises(DBAPIError, match="index row size"):
        write(_policy(literal_pattern(oversized), PolicyAction.BLOCK), "system")
    with pytest.raises(ValueError, match="too large to record"):
        ApprovalIn(
            actor="claude-code/session-4f2a",
            tool_name=oversized,
            tool_args={},
            justification="persistence test",
        )

    longest = _incompressible_tool_name(MAX_TOOL_PATTERN_BYTES, seed=11)
    broker, _ = _db_broker(())

    async def scenario() -> None:
        await broker.startup()
        await _press_never_on(broker, longest)
        await broker.pump()

    try:
        asyncio.run(scenario())
    finally:
        broker.close()

    assert _stored_action(literal_pattern(longest)) == PolicyAction.BLOCK.value
    with session_factory()() as session:
        reloaded, _ = run_broker.load_demo_state(session)
    rule = strictest_rule(longest, reloaded)
    for dial in range(11):
        assert resolve(PolicyAction.AUTO_APPROVE, rule, dial) is PolicyAction.BLOCK


def test_the_seed_reports_the_policies_table_it_leaves(
    empty_demo_tables: None,
) -> None:
    """Seeding inserts only missing rows, so it cannot vouch for the table.

    It printed "no auto_approve rows; relay_gated is escalate" whatever the
    table held, including after a NEVER or a hand-added row changed it.
    """
    buf = io.StringIO()
    assert seed_demo.run_seed(stdout=buf) == 0
    first = buf.getvalue()
    assert "the table holds 3 rows" in first
    assert "auto_approve rows: none" in first
    assert "relay_gated rows: pump.start (escalate)" in first

    write = run_broker.policy_writer(session_factory())
    write(_policy("pump.start", PolicyAction.BLOCK, relay_gated=True), "system")
    _stored_policy(
        "db.*",
        min_dial=11,
        action=PolicyAction.AUTO_APPROVE.value,
        relay_gated=False,
        dwell_s=60,
    )
    _stored_policy(
        "lamp.on",
        min_dial=0,
        action=PolicyAction.AUTO_APPROVE.value,
        relay_gated=True,
        dwell_s=60,
    )

    buf = io.StringIO()
    assert seed_demo.run_seed(stdout=buf) == 0
    second = buf.getvalue()
    assert "no auto_approve rows" not in second
    assert "relay_gated is escalate" not in second
    assert "the table holds 5 rows" in second
    assert "auto_approve rows: db.*, lamp.on" in second
    assert "relay_gated rows: lamp.on (auto_approve), pump.start (block)" in second


def test_live_broker_wires_the_policy_edit_store(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """spec/03 E-2: a dashboard edit is stored whole, under the same timeouts.

    Its `policy_changed` row is chained first, in the same transaction, and
    the timeouts are set after it, so they bound the policy write alone.
    """
    executed: list[object] = []
    captured: dict[str, object] = {}
    sessions: list[_RecordingSession] = []

    def recording_session() -> _RecordingSession:
        session = _RecordingSession(executed)
        sessions.append(session)
        return session

    def chained(
        session: object, event: AuditEvent, request_id: str | None, payload: object
    ) -> None:
        executed.append(("append_in", session, event, request_id, payload))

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
    monkeypatch.setattr(run_broker, "session_factory", lambda: recording_session)
    monkeypatch.setattr(run_broker, "append_in", chained)
    monkeypatch.setattr(
        run_broker, "load_demo_state", lambda session: ([], RequestStore())
    )
    monkeypatch.setattr(run_broker, "warden_from_env", lambda *a, **k: object())
    monkeypatch.setattr(run_broker, "Supervisor", lambda transport: object())
    monkeypatch.setattr(run_broker, "create_app", fake_create_app)
    monkeypatch.setattr(run_broker, "run", lambda app, port: None)

    assert run_broker.run_broker(stdout=io.StringIO()) == 0

    edit = captured["on_policy_edit"]
    assert callable(edit)
    assert edit is not captured["on_policy_write"]
    change = {"source": "ui", "tool_pattern": "pump.*"}
    opened = len(sessions)
    edit(
        PolicyRule(
            tool_pattern="pump.*",
            min_dial=3,
            action=PolicyAction.ESCALATE,
            relay_gated=True,
            dwell_s=45,
        ),
        "ui",
        change,
    )
    assert len(sessions) == opened + 1
    assert len(executed) == 3
    chain_row, timeouts, statement = executed
    assert chain_row == (
        "append_in",
        sessions[-1],
        AuditEvent.POLICY_CHANGED,
        None,
        change,
    )
    assert isinstance(timeouts, TextClause)
    compiled_timeouts = timeouts.compile(dialect=postgresql.dialect())
    assert compiled_timeouts.params == {
        "lock_timeout": f"{run_broker.POLICY_WRITE_LOCK_TIMEOUT_MS}ms",
        "statement_timeout": f"{run_broker.POLICY_WRITE_STATEMENT_TIMEOUT_MS}ms",
    }
    assert isinstance(statement, Insert)
    compiled = statement.compile(dialect=postgresql.dialect())
    params = compiled.params
    assert (
        params["tool_pattern"],
        params["min_dial"],
        params["action"],
        params["relay_gated"],
        params["dwell_s"],
        params["updated_by"],
    ) == ("pump.*", 3, PolicyAction.ESCALATE.value, True, 45, "ui")
    assert str(compiled).endswith(
        "ON CONFLICT (tool_pattern) DO UPDATE SET min_dial = excluded.min_dial, "
        "action = excluded.action, relay_gated = excluded.relay_gated, "
        "dwell_s = excluded.dwell_s, updated_at = excluded.updated_at, "
        "updated_by = excluded.updated_by"
    )


def test_a_dashboard_edit_is_stored_whole_and_survives_a_restart(
    empty_demo_tables: None,
) -> None:
    """Kept in memory only, a dashboard block was gone after a restart (E-2).

    Each stored edit has its `policy_changed` row in the chain beside it.
    """
    _stored_policy(
        "pump.start",
        min_dial=5,
        action=PolicyAction.AUTO_APPROVE.value,
        relay_gated=False,
        dwell_s=60,
    )
    with session_factory()() as session:
        rules, _ = run_broker.load_demo_state(session)
    broker, app = _db_broker(rules, store_edits=True)
    edits = {
        "pump.start": {
            "action": "block",
            "min_dial": 3,
            "relay_gated": True,
            "dwell_s": 30,
        },
        "lamp.*": {
            "action": "escalate",
            "min_dial": 7,
            "relay_gated": True,
            "dwell_s": 15,
        },
    }

    async def scenario() -> None:
        await broker.startup()
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://127.0.0.1"
        ) as client:
            for pattern, body in edits.items():
                put = await client.put(
                    f"/policies/{pattern}",
                    json=body,
                    headers={
                        "Authorization": f"Bearer {broker.tokens_by_scope['ui']}",
                        "Origin": _UI_ORIGIN,
                        "X-CSRF-Token": "csrf-test",
                    },
                )
                assert put.status_code == 200

    try:
        asyncio.run(scenario())
    finally:
        broker.close()

    with session_factory()() as session:
        stored = {
            row.tool_pattern: (
                row.action,
                row.min_dial,
                row.relay_gated,
                row.dwell_s,
                row.updated_by,
            )
            for row in session.scalars(select(Policy))
        }
        reloaded, _ = run_broker.load_demo_state(session)
    assert stored == {
        "pump.start": (PolicyAction.BLOCK.value, 3, True, 30, "ui"),
        "lamp.*": (PolicyAction.ESCALATE.value, 7, True, 15, "ui"),
    }
    assert [
        (event, request_id, payload["tool_pattern"], payload["after"]["action"])
        for event, request_id, payload in _chained()
    ] == [
        ("policy_changed", None, "pump.start", "block"),
        ("policy_changed", None, "lamp.*", "escalate"),
    ]
    assert verify_chain() == (True, None)
    rule = strictest_rule("pump.start", reloaded)
    for dial in range(11):
        assert resolve(PolicyAction.AUTO_APPROVE, rule, dial) is PolicyAction.BLOCK


@pytest.mark.parametrize(
    ("lock_timeout_ms", "statement_timeout_ms", "sqlstate"),
    [
        (run_broker.POLICY_WRITE_LOCK_TIMEOUT_MS, 60_000, "55P03"),
        (60_000, 200, "57014"),
    ],
    ids=("lock-timeout", "statement-timeout"),
)
def test_a_dashboard_edit_behind_a_held_row_lock_fails_fast_and_stores_nothing(
    empty_demo_tables: None,
    lock_timeout_ms: int,
    statement_timeout_ms: int,
    sqlstate: str,
) -> None:
    """The edit store runs on the event loop inside the PUT, like NEVER's.

    Either timeout cancels the whole transaction, so the `policy_changed`
    row written ahead of the policy row is not kept either (open point 3).
    """
    _stored_policy(
        "db.drop_table",
        min_dial=0,
        action=PolicyAction.ESCALATE.value,
        relay_gated=False,
        dwell_s=60,
    )

    waited, raised = _write_behind_a_held_row_lock(
        run_broker.policy_editor(
            session_factory(),
            lock_timeout_ms=lock_timeout_ms,
            statement_timeout_ms=statement_timeout_ms,
        ),
        _EDIT_CHANGE,
    )

    assert not waited, "the policy edit waited on a held row lock"
    assert isinstance(raised, DBAPIError), raised
    assert _sqlstate(raised) == sqlstate, raised
    assert _stored_action("db.drop_table") == PolicyAction.ESCALATE.value
    assert _chained() == []
    assert verify_chain() == (True, None)


_EDIT_CHANGE: dict[str, object] = {
    "source": "ui",
    "updated_by": "ui",
    "tool_pattern": "db.drop_table",
    "before": None,
    "after": {"action": "block", "min_dial": 0, "relay_gated": False, "dwell_s": 60},
}


def _chained() -> list[tuple[str, str | None, dict[str, object]]]:
    with session_factory()() as session:
        return [
            (row.event, row.request_id, row.payload)
            for row in session.scalars(select(AuditLog).order_by(AuditLog.seq))
        ]


def test_a_dashboard_edit_whose_audit_row_fails_stores_nothing(
    empty_demo_tables: None,
) -> None:
    """spec/05 E-2: an edit whose audit row cannot be written changes nothing."""
    _stored_policy(
        "db.drop_table",
        min_dial=0,
        action=PolicyAction.ESCALATE.value,
        relay_gated=False,
        dwell_s=60,
    )
    edit = run_broker.policy_editor(session_factory())

    with pytest.raises(DBAPIError):
        edit(
            _policy("db.drop_table", PolicyAction.BLOCK),
            "ui",
            {**_EDIT_CHANGE, "updated_by": "u\u0000i"},
        )

    assert _stored_action("db.drop_table") == PolicyAction.ESCALATE.value
    assert _chained() == []


def test_a_put_the_store_refuses_leaves_no_policy_changed_row_in_the_chain(
    empty_demo_tables: None,
) -> None:
    """Open point 3: the chain kept a `policy_changed` row for a refused edit.

    The audit row and the policy row were written in separate transactions,
    so a store that failed after the audit row left the chain recording an
    edit that never took effect. Refused now, the edit leaves the chain, the
    table and the running broker as they were; accepted, it leaves one row.
    """
    _stored_policy(
        "db.drop_table",
        min_dial=0,
        action=PolicyAction.ESCALATE.value,
        relay_gated=False,
        dwell_s=60,
    )
    with session_factory()() as session:
        rules, _ = run_broker.load_demo_state(session)
    broker, app = _db_broker(rules, store_edits=True)
    before = broker.policies_payload()
    widen = {"action": "auto_approve", "min_dial": 11, "relay_gated": False}
    statuses: list[int] = []
    chained_while_refused: list[object] = []

    async def scenario() -> None:
        await broker.startup()
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://127.0.0.1"
        ) as client:

            async def put() -> int:
                response = await client.put(
                    "/policies/db.drop_table",
                    json=widen,
                    headers={
                        "Authorization": f"Bearer {broker.tokens_by_scope['ui']}",
                        "Origin": _UI_ORIGIN,
                        "X-CSRF-Token": "csrf-test",
                    },
                )
                return response.status_code

            holder = session_factory()()
            try:
                holder.execute(
                    select(Policy)
                    .where(Policy.tool_pattern == "db.drop_table")
                    .with_for_update()
                )
                statuses.append(await put())
                chained_while_refused.extend(_chained())
                assert broker.policies_payload() == before
            finally:
                holder.rollback()
                holder.close()
            statuses.append(await put())

    try:
        asyncio.run(scenario())
    finally:
        broker.close()

    assert statuses == [503, 200]
    assert chained_while_refused == []
    assert [(event, payload) for event, _, payload in _chained()] == [
        (
            "policy_changed",
            {
                "source": "ui",
                "updated_by": "ui",
                "tool_pattern": "db.drop_table",
                "before": {
                    "action": "escalate",
                    "min_dial": 0,
                    "relay_gated": False,
                    "dwell_s": 60,
                },
                "after": {
                    "action": "auto_approve",
                    "min_dial": 11,
                    "relay_gated": False,
                    "dwell_s": 60,
                },
            },
        )
    ]
    assert verify_chain() == (True, None)
    assert _stored_action("db.drop_table") == PolicyAction.AUTO_APPROVE.value
