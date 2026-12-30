"""Omnigent report on 0.1.55 and 0.1.57 (live on Databricks from Windows, and local): a policy that
couldn't find its config, SQL tools under other server names, a preview server stuck on sign-in, and
the agent YAML a normal ``omnigent run`` rejected."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from bricksentry import Config, mcp_server
from bricksentry import hook as H
from bricksentry.integrations import omnigent as O

SQL = "DELETE FROM sales.orders WHERE order_id < 900"
CFG = {"backend": {"type": "duckdb"}, "sandbox_schema": "sandbox", "tables": {"sales.orders": {"keys": ["order_id"]}}}


def call(name, **arguments):
    return {"type": "tool_call", "target": name, "data": {"name": name, "arguments": arguments}, "context": {}}


# ---- Problem 1: no bricksentry.yml where the policy looks -------------------------------------------


def test_the_policy_refuses_to_load_without_a_config(tmp_path, monkeypatch):
    monkeypatch.delenv("BRICKSENTRY_CONFIG", raising=False)
    with pytest.raises(ValueError, match="bricksentry.yml"):
        O.safe_writes(project_dir=str(tmp_path / "projectt"))


def test_the_policy_refuses_a_folder_with_no_config(tmp_path, monkeypatch):
    monkeypatch.delenv("BRICKSENTRY_CONFIG", raising=False)
    with pytest.raises(ValueError, match="bricksentry.yml"):
        O.safe_writes(project_dir=str(tmp_path))


def test_the_policy_loads_with_a_config(tmp_path, monkeypatch):
    monkeypatch.delenv("BRICKSENTRY_CONFIG", raising=False)
    (tmp_path / "bricksentry.yml").write_text("backend:\n  type: duckdb\n")
    assert callable(O.safe_writes(project_dir=str(tmp_path)))


def _gone(event, time_limit_s=10):
    return H.decide(event, load_config=lambda cwd: None, time_limit_s=time_limit_s)


@pytest.mark.parametrize("name,args", [
    ("mcp__databricks__execute_sql", {"statement": SQL}),
    ("sys_os_shell", {"command": f'dbsqlcli -e "{SQL}"'}),
])
def test_a_config_that_disappears_denies_sql_writes(name, args):
    r = O.safe_writes(project_dir="/tmp/project", on_ask="ask", _decide=_gone)(call(name, **args))
    assert r is not None and r["result"] == "DENY" and "bricksentry.yml" in r["reason"]


def test_a_missing_config_still_allows_reads_and_other_tools():
    policy = O.safe_writes(project_dir="/tmp/project", _decide=_gone)
    assert policy(call("mcp__databricks__execute_sql", statement="SELECT * FROM sales.orders")) is None
    assert policy(call("sys_os_shell", command="ls -la")) is None


def test_the_claude_code_hook_still_skips_projects_without_a_config():
    # Installed for every project: a project without bricksentry.yml isn't checked.
    ev = {"tool_name": "mcp__databricks__execute_sql", "tool_input": {"statement": SQL}, "cwd": "/tmp/x"}
    assert H.decide(ev, load_config=lambda cwd: None).kind is None


# ---- Problem 2: SQL tools under a server name bricksentry doesn't know -----------------------------


def _with(cfg_dict):
    cfg = Config.from_dict(cfg_dict)
    return lambda event, time_limit_s=10: H.decide(event, load_config=lambda cwd: cfg, time_limit_s=time_limit_s)


@pytest.mark.parametrize("name,field", [
    ("mcp__warehouse__execute_sql", "sql"),
    ("mcp__dbx__execute_sql", "statement"),
    ("mcp__lakehouse__execute_statement", "statement"),
    ("mcp__lakehouse__run", "query"),
])
def test_a_sql_write_through_an_unknown_tool_is_not_let_through(name, field):
    r = O.safe_writes(project_dir="/tmp/project", _decide=_with(CFG))(call(name, **{field: SQL}))
    assert r is not None and r["result"] == "DENY"
    assert "sql_tools" in r["reason"] and name in r["reason"]


def test_the_hook_asks_for_an_unknown_tool_that_writes():
    ev = {"tool_name": "mcp__warehouse__execute_sql", "tool_input": {"sql": SQL}, "cwd": "/tmp/x"}
    d = H.decide(ev, load_config=lambda cwd: Config.from_dict(CFG))
    assert d.kind == "ask" and "sql_tools" in d.reason and "skip_tools" in d.reason


def test_an_unknown_tool_that_only_reads_is_left_alone():
    ev = {"tool_name": "mcp__warehouse__execute_sql", "tool_input": {"sql": "SELECT 1"}, "cwd": "/tmp/x"}
    assert H.decide(ev, load_config=lambda cwd: Config.from_dict(CFG)).kind is None


def test_skip_tools_marks_a_tool_that_does_not_reach_databricks():
    cfg = Config.from_dict({**CFG, "hook": {"skip_tools": ["^mcp__postgres__"]}})
    ev = {"tool_name": "mcp__postgres__query", "tool_input": {"sql": SQL}, "cwd": "/tmp/x"}
    assert H.decide(ev, load_config=lambda cwd: cfg).kind is None


def test_skip_tools_does_not_switch_off_a_known_sql_tool():
    cfg = Config.from_dict({**CFG, "hook": {"skip_tools": [".*"]}})
    ev = {"tool_name": "mcp__databricks__execute_sql", "tool_input": {"statement": SQL}, "cwd": "/tmp/x"}
    assert H.decide(ev, load_config=lambda cwd: cfg, make_backend=lambda c: None).kind in ("ask", "deny")


def test_skip_tools_is_a_known_hook_setting():
    assert not [w for w in Config.from_dict({**CFG, "hook": {"skip_tools": []}}).warnings if "skip_tools" in w]


# ---- Problem 3: a sign-in program that inherits the server's input ---------------------------------


@pytest.fixture
def isolated(monkeypatch):
    monkeypatch.setattr(subprocess.Popen, "__init__", subprocess.Popen.__init__)
    monkeypatch.setattr(subprocess, "run", subprocess.run)
    mcp_server.isolate_child_programs(time_limit_s=2)


def test_child_programs_get_an_empty_input(isolated):
    out = subprocess.run([sys.executable, "-c", "import sys; print(repr(sys.stdin.read()))"],
                         capture_output=True, text=True)
    assert out.stdout.strip() == "''"


def test_given_input_is_still_passed(isolated):
    out = subprocess.run([sys.executable, "-c", "import sys; print(sys.stdin.read())"],
                         input="hello", capture_output=True, text=True)
    assert out.stdout.strip() == "hello"


def test_a_stuck_sign_in_returns_an_error(isolated):
    with pytest.raises(subprocess.TimeoutExpired):
        subprocess.run([sys.executable, "-c", "import time; time.sleep(30)"], capture_output=True)


def test_isolating_twice_does_not_wrap_twice(isolated):
    first = subprocess.Popen.__init__
    mcp_server.isolate_child_programs(time_limit_s=2)
    assert subprocess.Popen.__init__ is first


def test_serve_isolates_child_programs(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    seen = {}
    monkeypatch.setattr(mcp_server, "isolate_child_programs", lambda **kw: seen.setdefault("called", True))

    class Server:
        def run(self, transport):
            pass

    monkeypatch.setattr(mcp_server, "build_server", lambda read_only=False: Server())
    mcp_server.serve("stdio")
    assert seen.get("called")


# ---- Problem 4: the docs ---------------------------------------------------------------------------


def test_the_docs_say_policy_modules_is_needed_for_omnigent_run():
    doc = (Path(__file__).parent.parent / "docs" / "omnigent.md").read_text()
    assert "Optional: list it in Omnigent's policy picker" not in doc
    assert "policy_modules" in doc and "--no-session" in doc


@pytest.mark.parametrize("key", ["check_sources", "check_governance", "skip_tools"])
def test_documented_hook_settings_are_not_reported_as_typos(key):
    assert not [w for w in Config.from_dict({**CFG, "hook": {key: True}}).warnings if key in w]
