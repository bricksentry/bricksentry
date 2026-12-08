"""0.1.36: an agent always gets an answer.

Found in a Claude Code test: with the SQL warehouse stopped, a preview sent no reply for
34 minutes until the agent gave up. Now a stopped warehouse is started with a bounded
wait, queued and running queries have separate limits, every tool call has an overall
time limit, a killed preview's clone is swept up later, and safe_to_ship words its next
step for a direct write."""

import json
import os
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from bricksentry import agent_tools, mcp_server
from bricksentry.backends.base import no_time_limit, time_left, time_limit
from bricksentry.backends.databricks_backend import BricksentryQueryError, DatabricksBackend

ROOT = Path(__file__).resolve().parents[1]


class Clock:
    """Fake monotonic clock: sleep() moves it forward, so waits cost no real time."""

    def __init__(self):
        self.t = 1000.0

    def monotonic(self):
        return self.t

    def sleep(self, s):
        self.t += s


@pytest.fixture
def clock(monkeypatch):
    c = Clock()
    monkeypatch.setattr("time.monotonic", c.monotonic)
    monkeypatch.setattr("time.sleep", c.sleep)
    return c


class StuckStatements:
    """A statement that never leaves PENDING (or RUNNING), and records cancels."""

    def __init__(self, state="PENDING", after=None):
        self.state, self.after, self.polls, self.cancelled = state, after, 0, []

    def _resp(self, state):
        return NS(statement_id="s1", status=NS(state=NS(value=state)), manifest=None, result=None)

    def execute_statement(self, statement, warehouse_id, **kw):
        return self._resp(self.state)

    def get_statement(self, statement_id):
        self.polls += 1
        if self.after and self.polls >= self.after[0]:
            return self._resp(self.after[1])
        return self._resp(self.state)

    def cancel_execution(self, statement_id):
        self.cancelled.append(statement_id)


class Warehouses:
    def __init__(self, states, missing=False):
        self.states, self.missing, self.started = list(states), missing, 0

    def get(self, wid):
        if self.missing:
            raise RuntimeError("Warehouse abc does not exist.")
        s = self.states.pop(0) if len(self.states) > 1 else self.states[0]
        return NS(state=NS(value=s))

    def start(self, wid):
        self.started += 1


def test_time_limit_nests_and_clears():
    assert time_left() is None
    with time_limit(30):
        assert 0 < time_left() <= 30
        with no_time_limit():
            assert time_left() is None
        assert time_left() is not None
    assert time_left() is None
    with time_limit(None):
        assert time_left() is None


def test_queued_query_gives_up_and_cancels(clock):
    st = StuckStatements("PENDING")
    b = DatabricksBackend(warehouse_id="wh", client=NS(statement_execution=st), queue_timeout_s=120)
    with pytest.raises(BricksentryQueryError, match="waited 120s .*starting or busy"):
        b.query("SELECT 1")
    assert st.cancelled == ["s1"]


def test_running_query_has_its_own_limit(clock):
    st = StuckStatements("RUNNING")
    b = DatabricksBackend(warehouse_id="wh", client=NS(statement_execution=st), timeout_s=50, queue_timeout_s=10)
    with pytest.raises(BricksentryQueryError, match="running for 50s") as e:
        b.query("SELECT 1")  # running, so the 10 s queue limit doesn't apply
    assert st.cancelled == ["s1"]
    # the message says how to get past the limit (an outside 5-billion-row run hit it on a 2X-Small warehouse)
    for hint in ("larger SQL warehouse", "timeout_s", "sample_pct"):
        assert hint in str(e.value)


def test_call_time_limit_beats_per_query_limits(clock):
    st = StuckStatements("RUNNING")
    b = DatabricksBackend(warehouse_id="wh", client=NS(statement_execution=st), timeout_s=10_000)
    with time_limit(30), pytest.raises(BricksentryQueryError, match="time limit"):
        b.query("SELECT 1")
    assert st.cancelled == ["s1"] and st.polls < 40


def test_stopped_warehouse_is_started_and_waited_for(clock):
    st = StuckStatements("PENDING", after=(1, "SUCCEEDED"))
    wh = Warehouses(["STOPPED", "STARTING", "STARTING", "RUNNING"])
    b = DatabricksBackend(warehouse_id="wh", client=NS(statement_execution=st, warehouses=wh))
    assert b.query("SELECT 1") == []
    assert wh.started == 1
    # checked once, not before every query
    b.query("SELECT 2")
    assert wh.started == 1


def test_warehouse_that_never_starts_is_reported(clock):
    st = StuckStatements("PENDING")
    wh = Warehouses(["STOPPED", "STARTING"])
    b = DatabricksBackend(warehouse_id="wh", client=NS(statement_execution=st, warehouses=wh), start_timeout_s=90)
    with pytest.raises(BricksentryQueryError, match="wasn't running after 90s.*Start it in Databricks"):
        b.query("SELECT 1")


def test_missing_warehouse_is_named(clock):
    b = DatabricksBackend(warehouse_id="wh", client=NS(statement_execution=StuckStatements(),
                                                       warehouses=Warehouses(["RUNNING"], missing=True)))
    with pytest.raises(BricksentryQueryError, match="not found.*warehouse_id"):
        b.query("SELECT 1")


def test_unreadable_warehouse_state_does_not_block(clock):
    class NoPermission:
        def get(self, wid):
            raise PermissionError("User does not have CAN_MANAGE")

    st = StuckStatements("PENDING", after=(1, "SUCCEEDED"))
    b = DatabricksBackend(warehouse_id="wh", client=NS(statement_execution=st, warehouses=NoPermission()))
    assert b.query("SELECT 1") == []


def test_tool_timeout_setting(monkeypatch):
    monkeypatch.delenv("BRICKSENTRY_TOOL_TIMEOUT", raising=False)
    assert agent_tools.tool_timeout_s() == agent_tools.DEFAULT_TOOL_TIMEOUT_S
    monkeypatch.setenv("BRICKSENTRY_TOOL_TIMEOUT", "120")
    assert agent_tools.tool_timeout_s() == 120
    monkeypatch.setenv("BRICKSENTRY_TOOL_TIMEOUT", "0")
    assert agent_tools.tool_timeout_s() is None


def test_plugin_gives_codex_enough_time():
    # Codex's defaults are 10 s to start a server and 60 s per tool call: too short for the
    # first uvx download and for a preview on a big table. The plugin raises both, above
    # the server's own limit, so the server's clear message arrives first.
    for name in (".mcp.json", "mcp.json"):
        server = json.loads((ROOT / "plugins" / "bricksentry" / name).read_text())["mcpServers"]["bricksentry"]
        assert server["startup_timeout_sec"] >= 60
        assert server["tool_timeout_sec"] > agent_tools.DEFAULT_TOOL_TIMEOUT_S + 60


def test_direct_write_next_step(sentry):
    agent_tools.set_sentry(sentry)
    try:
        p = agent_tools.preview_write("UPDATE {{target}} SET amount = amount WHERE order_id = 1", "sales.orders")
        gate = agent_tools.safe_to_ship(p["id"])
        assert gate["verdict"] in ("pass", "warn")
        assert "statement you previewed" in gate["next_step"] and "pull request" not in gate["next_step"]
        bad = agent_tools.preview_write("DELETE FROM {{target}} WHERE region = 'APAC'", "sales.orders")
        step = agent_tools.safe_to_ship(bad["id"])["next_step"]
        assert step.startswith("Do not run the write")
    finally:
        agent_tools.set_sentry(None)


def test_mcp_without_config_says_so(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("BRICKSENTRY_CONFIG", raising=False)
    monkeypatch.setenv("BRICKSENTRY_REQUIRE_CONFIG", "1")
    agent_tools.set_sentry(None)
    out = agent_tools.whats_downstream("workspace.sales.orders")
    assert "No bricksentry.yml found" in out["error"] and "BRICKSENTRY_CONFIG" in out["error"]
    assert "no bricksentry.yml" in mcp_server.startup_line()


def test_startup_line_names_config(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("BRICKSENTRY_CONFIG", raising=False)
    (tmp_path / "bricksentry.yml").write_text("backend:\n  type: databricks\n  warehouse_id: abc123\n")
    line = mcp_server.startup_line()
    assert "using" in line and os.fspath(tmp_path) in line and "databricks" in line


def test_old_preview_clones_are_swept_once(sentry):
    class Fake:
        def __init__(self):
            self.dropped = []

        def list_tables(self, schema):
            return [
                {"name": "orders__preview_0123abcd", "created": "2020-01-01T00:00:00Z"},
                {"name": "orders__preview_89abcdef", "created": None},  # age unknown: kept
                {"name": "bs_check_orders_v3_0123abcd", "created": "2020-01-01T00:00:00Z"},  # not a preview
                {"name": "my_own_table", "created": "2020-01-01T00:00:00Z"},
            ]

        def drop(self, t):
            self.dropped.append(t)

    fake = Fake()
    real = sentry.backend
    sentry.backend = fake
    try:
        sentry._sweep("ws.sandbox")
        sentry._sweep("ws.sandbox")
    finally:
        sentry.backend = real
    assert fake.dropped == ["ws.sandbox.orders__preview_0123abcd"]


def test_client_limits_go_through_config_for_old_sdks(monkeypatch):
    # Databricks Runtime ships databricks-sdk 0.122, whose WorkspaceClient takes no retry
    # arguments (found by the pre-release test in a notebook). They go through Config.
    import databricks.sdk.core as core

    from bricksentry.backends.databricks_backend import _workspace_client

    class FakeConfig:  # the real one signs in when built
        def __init__(self, **kw):
            self.__dict__.update(kw)

    monkeypatch.setattr(core, "Config", FakeConfig)

    class OldClient:
        def __init__(self, profile=None, config=None):
            self.profile, self.config = profile, config

    c = _workspace_client(OldClient, "p1")
    assert c.config.retry_timeout_seconds == 90 and c.config.http_timeout_seconds == 60
    assert c.config.profile == "p1"

    class NoConfigClient:  # an SDK that refuses config=: fall back to its defaults
        def __init__(self, profile=None):
            self.profile = profile

    assert _workspace_client(NoConfigClient, "p1").profile == "p1"


def test_type_error_is_not_called_a_sign_in_problem():
    from bricksentry.backends.databricks_backend import _auth_help

    msg = _auth_help(TypeError("unexpected keyword argument 'x'"), None)
    assert "Could not set up the Databricks client" in msg and "credentials" not in msg


def test_engine_error_reaches_the_first_line(clock):
    class Failing(StuckStatements):
        def execute_statement(self, statement, warehouse_id, **kw):
            err = NS(message="\n[COLUMN_ALIASES_NOT_ALLOWED] Column aliases are not allowed in MERGE.\n== SQL ==")
            return NS(statement_id="s1", status=NS(state=NS(value="FAILED"), error=err), manifest=None, result=None)

    b = DatabricksBackend(warehouse_id="wh", client=NS(statement_execution=Failing()))
    with pytest.raises(BricksentryQueryError) as e:
        b.query("MERGE INTO t USING (SELECT 1 AS a) s ON TRUE WHEN MATCHED THEN DELETE")
    first = str(e.value).splitlines()[0]
    assert "COLUMN_ALIASES_NOT_ALLOWED" in first and first.startswith("Databricks query FAILED: [")


def test_installed_sdk_accepts_the_limits_through_config():
    # Against the real SDK, without signing in: the Config attributes and the client's
    # config= argument that _workspace_client relies on exist (CI runs the newest SDK;
    # 0.122, 0.164 and 0.171 were checked by hand).
    pytest.importorskip("databricks.sdk")
    import inspect

    from databricks.sdk import WorkspaceClient
    from databricks.sdk.core import Config as SdkConfig

    from bricksentry.backends.databricks_backend import _SDK_LIMITS

    assert all(hasattr(SdkConfig, k) for k in _SDK_LIMITS)
    assert "config" in inspect.signature(WorkspaceClient.__init__).parameters
