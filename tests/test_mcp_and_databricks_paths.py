"""The MCP server's start-up paths and the Databricks backend's warehouse, polling and
metadata paths, against fakes (no network, no workspace)."""

import os
import sys
from types import SimpleNamespace as NS

import pytest

from bricksentry import mcp_server
from bricksentry.backends import databricks_backend as dbb
from bricksentry.backends.databricks_backend import BricksentryQueryError, DatabricksBackend

# --- MCP server --------------------------------------------------------------------------------


def test_startup_line_without_config(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("BRICKSENTRY_CONFIG", raising=False)
    assert "no bricksentry.yml" in mcp_server.startup_line()


def test_startup_line_names_the_warehouse(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("BRICKSENTRY_CONFIG", raising=False)
    (tmp_path / "bricksentry.yml").write_text("backend: {type: databricks, warehouse_id: abc123}\n")
    line = mcp_server.startup_line()
    assert "(databricks, warehouse abc123)" in line


def test_startup_line_reports_a_broken_config(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("BRICKSENTRY_CONFIG", raising=False)
    (tmp_path / "bricksentry.yml").write_text("tables: [\n")
    assert "could not read" in mcp_server.startup_line()


def test_serve_stdio(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    ran = {}

    class Server:
        def run(self, transport):
            ran["transport"] = transport

    monkeypatch.setattr(mcp_server, "build_server", lambda read_only=False: ran.update(ro=read_only) or Server())
    mcp_server.serve("stdio", read_only=True)
    assert ran == {"ro": True, "transport": "stdio"}


@pytest.mark.parametrize("transport,path", [("streamable-http", "/mcp"), ("sse", "/sse")])
def test_serve_http_runs_uvicorn(monkeypatch, tmp_path, capsys, transport, path):
    pytest.importorskip("uvicorn")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("BRICKSENTRY_MCP_TOKEN", "t0k")
    seen = {}
    monkeypatch.setattr("uvicorn.run", lambda app, host, port, log_level: seen.update(app=app, host=host, port=port))
    mcp_server.serve(transport, host="0.0.0.0", port=9100, read_only=True)
    assert seen["host"] == "0.0.0.0" and seen["port"] == 9100
    assert isinstance(seen["app"], mcp_server.BearerAuth)
    err = capsys.readouterr().err
    assert f"bearer token required) on http://0.0.0.0:9100{path}" in err and "read-only" in err


def test_http_app_behind_a_proxy_and_with_allowed_hosts(monkeypatch):
    pytest.importorskip("mcp")
    monkeypatch.delenv("BRICKSENTRY_ALLOWED_HOSTS", raising=False)
    app = mcp_server.http_app("sse", "0.0.0.0", 8000)
    assert not isinstance(app, mcp_server.BearerAuth)
    monkeypatch.setenv("BRICKSENTRY_ALLOWED_HOSTS", "bricksentry.example.com, ")
    assert mcp_server.http_app("streamable-http", "0.0.0.0", 8000) is not None


def test_bearer_auth_passes_non_http_scopes():
    import asyncio

    seen = []

    async def app(scope, receive, send):
        seen.append(scope["type"])

    asyncio.run(mcp_server.BearerAuth(app, "x")({"type": "lifespan"}, None, None))
    assert seen == ["lifespan"]


def test_mcp_command_passes_flags_and_config(monkeypatch, tmp_path):
    from click.testing import CliRunner

    from bricksentry.cli import main

    seen = {}
    monkeypatch.setattr(mcp_server, "serve", lambda transport, **kw: seen.update(transport=transport, **kw))
    monkeypatch.setenv("BRICKSENTRY_READ_ONLY", "yes")
    cfg = tmp_path / "b.yml"
    cfg.write_text("backend: {type: duckdb}\n")
    monkeypatch.setenv("BRICKSENTRY_CONFIG", "")
    r = CliRunner().invoke(main, ["mcp", "--config", str(cfg), "--port", "7000"])
    assert r.exit_code == 0, r.output
    assert seen["read_only"] is True and seen["port"] == 7000
    assert os.environ["BRICKSENTRY_CONFIG"] == str(cfg.resolve())


# --- Databricks backend: construction and sign-in ----------------------------------------------


def test_warehouse_id_is_required(monkeypatch):
    monkeypatch.delenv("DATABRICKS_WAREHOUSE_ID", raising=False)
    with pytest.raises(ValueError, match="needs a SQL warehouse"):
        DatabricksBackend(client=NS())


def test_auth_help_messages():
    assert "bricksentry bug" in dbb._auth_help(TypeError("unexpected kw"), None)
    msg = dbb._auth_help(RuntimeError("no creds\nstack"), "prod")
    assert "profile 'prod'" in msg and "(no creds)" in msg and "databricks auth login" in msg


def test_sign_in_failure_is_one_message(monkeypatch):
    pytest.importorskip("databricks.sdk")

    def boom(*a, **k):
        raise RuntimeError("default auth: cannot configure default credentials")

    monkeypatch.setattr(dbb, "_workspace_client", boom)
    with pytest.raises(ValueError, match="Could not sign in to Databricks"):
        DatabricksBackend(warehouse_id="wh")


def test_workspace_client_falls_back_without_sdk_config(monkeypatch):
    pytest.importorskip("databricks.sdk")
    calls = []

    def old_config(**kw):
        raise TypeError("unexpected keyword argument 'retry_timeout_seconds'")

    def wc(**kw):
        calls.append(kw)
        return "client"

    monkeypatch.setattr("databricks.sdk.core.Config", old_config)
    assert dbb._workspace_client(wc, "dev") == "client" and calls == [{"profile": "dev"}]


# --- Databricks backend: warehouse start-up ----------------------------------------------------


class Warehouses:
    def __init__(self, states, fail_get=None, fail_start=False):
        self.states = list(states)
        self.fail_get = fail_get
        self.fail_start = fail_start
        self.started = False

    def get(self, wid):
        if self.fail_get:
            raise self.fail_get
        st = self.states.pop(0) if len(self.states) > 1 else self.states[0]
        return NS(state=NS(value=st))

    def start(self, wid):
        if self.fail_start:
            raise PermissionError("no")
        self.started = True


def _backend(wh, **kw):
    return DatabricksBackend(warehouse_id="wh", client=NS(warehouses=wh), **kw)


@pytest.fixture
def no_sleep(monkeypatch):
    monkeypatch.setattr("time.sleep", lambda s: None)


def test_missing_warehouse_is_named(no_sleep):
    b = _backend(Warehouses(["RUNNING"], fail_get=RuntimeError("Warehouse xyz does not exist")))
    with pytest.raises(BricksentryQueryError, match="was not found"):
        b.ensure_warehouse()


def test_unreadable_warehouse_state_goes_ahead(no_sleep):
    b = _backend(Warehouses(["RUNNING"], fail_get=PermissionError("forbidden")))
    b.ensure_warehouse()
    assert b._checked_at is not None
    b.ensure_warehouse()  # checked recently: no second call


def test_deleted_warehouse_is_refused(no_sleep):
    with pytest.raises(BricksentryQueryError, match="is deleted"):
        _backend(Warehouses(["DELETED"])).ensure_warehouse()


def test_stopped_warehouse_is_started_and_waited_for(no_sleep):
    wh = Warehouses(["STOPPED", "STARTING", "RUNNING"])
    _backend(wh).ensure_warehouse()
    assert wh.started


def test_start_without_permission_still_waits(no_sleep):
    wh = Warehouses(["STOPPED", "RUNNING"], fail_start=True)
    _backend(wh).ensure_warehouse()
    assert not wh.started


def test_warehouse_that_never_starts_times_out(no_sleep):
    b = _backend(Warehouses(["STARTING"]), start_timeout_s=0)
    with pytest.raises(BricksentryQueryError, match="wasn't running after 0s"):
        b.ensure_warehouse()


def test_state_read_failing_mid_wait_stops_waiting(no_sleep):
    wh = Warehouses(["STARTING"])
    b = _backend(wh)
    orig = wh.get
    n = {"i": 0}

    def get(wid):
        n["i"] += 1
        if n["i"] > 1:
            raise RuntimeError("flaky")
        return orig(wid)

    wh.get = get
    b.ensure_warehouse()
    assert b._checked_at is not None


def test_call_time_limit_caps_the_wait(no_sleep, monkeypatch):
    monkeypatch.setattr(dbb, "time_left", lambda: 0.0)
    with pytest.raises(BricksentryQueryError, match="after 0s"):
        _backend(Warehouses(["STARTING"])).ensure_warehouse()


# --- Databricks backend: statements ------------------------------------------------------------


class Statements:
    """Each execute returns the first state; get_statement walks the rest."""

    def __init__(self, states, error=None, columns=True):
        self.states = list(states)
        self.error = error
        self.columns = columns
        self.cancelled = False

    def _resp(self, st):
        cols = [NS(name="v", type_name=NS(value="DOUBLE")), NS(name="b", type_name=NS(value="BOOLEAN")),
                NS(name="i", type_name=NS(value="INT"))]
        return NS(statement_id="s", status=NS(state=NS(value=st), error=self.error),
                  manifest=NS(schema=NS(columns=cols if self.columns else [])),
                  result=NS(data_array=[["1.5", "true", "x"]], next_chunk_index=None))

    def execute_statement(self, **kw):
        return self._resp(self.states.pop(0))

    def get_statement(self, sid):
        return self._resp(self.states.pop(0) if len(self.states) > 1 else self.states[0])

    def cancel_execution(self, sid):
        self.cancelled = True
        raise RuntimeError("already gone")


def _q(st, **kw):
    return DatabricksBackend(warehouse_id="wh", client=NS(statement_execution=st), **kw)


def test_values_are_converted_and_bad_ints_kept(no_sleep):
    rows = _q(Statements(["SUCCEEDED"])).query("SELECT 1")
    assert rows == [{"v": 1.5, "b": True, "i": "x"}]


def test_no_columns_gives_no_rows(no_sleep):
    assert _q(Statements(["SUCCEEDED"], columns=False)).query("SELECT 1") == []


def test_failed_query_message_is_one_line(no_sleep):
    st = Statements(["FAILED"], error=NS(message="\n[PARSE_SYNTAX_ERROR] Syntax error\n at pos 3"))
    with pytest.raises(BricksentryQueryError, match=r"FAILED: \[PARSE_SYNTAX_ERROR\] Syntax error at pos 3"):
        _q(st).query("SELEC 1")


def test_query_stuck_in_the_queue(no_sleep):
    st = Statements(["PENDING"])
    with pytest.raises(BricksentryQueryError, match="waited -1s .* without starting"):
        _q(st, queue_timeout_s=-1).query("SELECT 1")
    assert st.cancelled


def test_query_running_too_long(no_sleep):
    st = Statements(["RUNNING"])
    with pytest.raises(BricksentryQueryError, match="timed out after running"):
        _q(st, timeout_s=-1).query("SELECT 1")


def test_query_past_the_call_time_limit(no_sleep, monkeypatch):
    b = _q(Statements(["RUNNING"]))
    left = iter([5.0, 5.0, 0.0])
    monkeypatch.setattr(dbb, "time_left", lambda: next(left, 0.0))
    with pytest.raises(BricksentryQueryError, match="time limit"):
        b.query("SELECT 1")


def test_check_time_refuses_before_starting(monkeypatch):
    monkeypatch.setattr(dbb, "time_left", lambda: -1.0)
    with pytest.raises(BricksentryQueryError, match="time limit"):
        _q(Statements(["SUCCEEDED"])).query("SELECT 1")


# --- Databricks backend: metadata (SQL is checked, answers are scripted) ------------------------


class Scripted(DatabricksBackend):
    def __init__(self, answers):
        super().__init__(warehouse_id="wh", client=NS())
        self.answers = answers  # list of (substring, rows or exception)
        self.sql = []

    def query(self, sql):
        self.sql.append(sql)
        for key, ans in self.answers:
            if key in sql:
                if isinstance(ans, Exception):
                    raise ans
                return ans
        return []


def test_dialect_helpers():
    b = Scripted([])
    assert b.row_checksum(["a"]).startswith("SUM(CAST(xxhash64(`a`)")
    assert b.canon("x", "map<string,int>") == "to_json(array_sort(map_entries(x)))"
    assert b.canon("x", "struct<m: map<string,int>>") == "to_json(x)"
    assert b.days_ago(3) == "date_sub(current_date(), 3)"
    assert "12345, " in b.sample_predicate(["id"], 5, alias="t", salt=12345)


def test_clone_falls_back_without_table_properties():
    b = Scripted([("TBLPROPERTIES", RuntimeError("not allowed"))])
    b.clone("c.s.t", "c.s.u")
    assert b.sql[-1].endswith("SHALLOW CLONE `c`.`s`.`t`")


def test_unqualified_names_use_the_current_schema():
    b = Scripted([])
    assert b.view_definitions(["v"]) == {}
    assert "lower(current_schema())" in b.sql[-1]
    b.function_bodies(["f"])
    assert "lower(routine_name) = 'f'" in b.sql[-1]
    assert b._name_filter([], "a", "b", "c", False) == "FALSE"


def test_schema_exists():
    assert Scripted([]).schema_exists("one_part") is None
    assert Scripted([("schemata", RuntimeError("no catalog"))]).schema_exists("c.s") is None
    assert Scripted([("schemata", [{"x": 1}])]).schema_exists("c.s") is True
    assert Scripted([]).schema_exists("c.s") is False


def test_list_tables():
    with pytest.raises(ValueError, match="catalog.schema"):
        Scripted([]).list_tables("s")
    rows = Scripted([("information_schema.tables", [{"table_name": "t", "created": "2026-01-01"}])]).list_tables("c.s")
    assert rows == [{"name": "t", "created": "2026-01-01"}]


def test_columns_at_versions():
    desc = [{"col_name": "id", "data_type": "BIGINT"}, {"col_name": "", "data_type": ""}]
    b = Scripted([("DESCRIBE QUERY", desc), ("DESCRIBE TABLE", [{"col_name": "id", "data_type": "int"},
                                                                {"col_name": "# Partition", "data_type": ""}])])
    assert b.columns_at("c.s.t", None) == {"id": "int"}
    assert b.columns_at("c.s.t", 3) == {"id": "bigint"}
    failing = Scripted([("DESCRIBE QUERY", RuntimeError("version gone")),
                        ("DESCRIBE TABLE", [{"col_name": "id", "data_type": "int"}])])
    assert failing.columns_at("c.s.t", 3) == {"id": "int"}
    with pytest.raises(RuntimeError, match="version gone"):
        failing.columns_at("c.s.t", 3, strict=True)
    empty = Scripted([("DESCRIBE QUERY", [])])
    with pytest.raises(RuntimeError, match="no columns"):
        empty.columns_at("c.s.t", 3, strict=True)
    assert b.at_version("c.s.t", None) == "`c`.`s`.`t`"


def test_versions_and_state():
    assert Scripted([("DESCRIBE HISTORY", RuntimeError("not delta"))]).current_version("c.s.t") is None
    assert Scripted([("DESCRIBE HISTORY", [])]).current_version("c.s.t") is None
    assert Scripted([("DESCRIBE HISTORY", [{"version": None}])]).current_version("c.s.t") is None
    assert Scripted([("DESCRIBE HISTORY", [{"version": "7"}])]).current_version("c.s.t") == 7
    assert Scripted([("DESCRIBE DETAIL", RuntimeError("gone"))]).table_state("c.s.t") is None
    assert Scripted([("DESCRIBE DETAIL", [{"id": "abc"}])]).table_state("c.s.t") is None
    ok = Scripted([("DESCRIBE DETAIL", [{"id": "abc"}]), ("DESCRIBE HISTORY", [{"version": 4}])])
    assert ok.table_state("c.s.t") == {"id": "abc", "version": 4}
    assert ok.history("c.s.t", 5) == [{"version": 4}] and ok.sql[-1].endswith("LIMIT 5")
    ok.clone_version("c.s.t", "c.s.u", 2)
    assert ok.sql[-1].endswith("SHALLOW CLONE `c`.`s`.`t` VERSION AS OF 2")


def test_primary_key():
    assert Scripted([]).primary_key("s.t") == []
    assert Scripted([("table_constraints", RuntimeError("no UC"))]).primary_key("c.s.t") == []
    b = Scripted([("table_constraints", [{"column_name": "id"}, {"column_name": "day"}])])
    assert b.primary_key("c.s.o'k") == ["id", "day"] and "'o''k'" in b.sql[-1]


def test_protections_skip_unreadable_catalogs():
    b = Scripted([("`bad`.information_schema", RuntimeError("no access")),
                  ("`c`.information_schema", [{"kind": "mask", "table_schema": "s", "table_name": "t",
                                               "column_name": "ssn"},
                                              {"kind": "filter", "table_schema": "s", "table_name": "t"}])])
    assert b.protections(["c.s.t", "bad.s.t", "two.parts"]) == {"c.s.t": {"masked": ["ssn"], "row_filter": True}}


def test_identity_falls_back_to_application_id():
    me = NS(user_name=None, application_id="sp-1")
    b = DatabricksBackend(warehouse_id="wh", client=NS(config=NS(host="https://X.cloud/"),
                                                       current_user=NS(me=lambda: me)))
    assert b.identity() == {"workspace": "https://x.cloud", "user": "sp-1"}


def test_module_is_importable_without_sdk_on_path():
    assert "databricks_backend" in sys.modules[DatabricksBackend.__module__].__name__


# --- MCP server on the older mcp 1.x API ---------------------------------------------------------


class OldFastMCP:
    """mcp 1.x: no version argument, options live on .settings."""

    def __init__(self, name, instructions):
        self.name, self.instructions = name, instructions
        self._mcp_server = NS(version=None)
        self.settings = NS(stateless_http=False, host=None, port=None, transport_security=None)
        self.tools = []

    def tool(self, name, description, annotations):
        self.tools.append(name)
        return lambda fn: fn

    def streamable_http_app(self):
        return ("streamable", self.settings)

    def sse_app(self):
        return ("sse", self.settings)


@pytest.fixture
def mcp1(monkeypatch):
    import types

    pytest.importorskip("mcp")
    fake = types.ModuleType("mcp.server.fastmcp")
    fake.FastMCP = OldFastMCP
    monkeypatch.setitem(sys.modules, "mcp.server.mcpserver", None)  # import fails, as on 1.x
    monkeypatch.setitem(sys.modules, "mcp.server.fastmcp", fake)


def test_build_server_on_mcp_1x(mcp1):
    from bricksentry import __version__

    s = mcp_server.build_server(read_only=True)
    assert isinstance(s, OldFastMCP) and s._mcp_server.version == __version__
    assert "preview_write" not in s.tools and "assess_change" in s.tools


@pytest.mark.parametrize("transport", ["streamable-http", "sse"])
def test_http_app_on_mcp_1x(mcp1, transport):
    kind, settings = mcp_server.http_app(transport, "127.0.0.1", 8123)
    assert kind == transport.split("-")[0]
    assert (settings.host, settings.port) == ("127.0.0.1", 8123)
    assert settings.transport_security is not None
    assert settings.stateless_http is (transport == "streamable-http")
