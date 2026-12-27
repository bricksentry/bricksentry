"""The Omnigent policy (bricksentry.integrations.omnigent): the hook's decision as an Omnigent response."""

from __future__ import annotations

import time

import pytest

from bricksentry import Config, ledger
from bricksentry import hook as H
from bricksentry.integrations import omnigent as O

SQL = "DELETE FROM sales.orders WHERE order_id < 10"
NO_SOURCES = {"complete": True, "reason": None, "objects": {}}


@pytest.fixture
def policy(backend):
    cfg = Config.from_dict({"backend": {"type": "duckdb"}, "sandbox_schema": "sandbox",
                            "tables": {"sales.orders": {"keys": ["order_id"]}}})

    def decide(event, time_limit_s=10):
        return H.decide(event, load_config=lambda cwd: cfg, make_backend=lambda _c: backend, time_limit_s=time_limit_s)

    return O.safe_writes(project_dir="/tmp/project", _decide=decide)


def call(name, **arguments):
    return {"type": "tool_call", "target": name, "data": {"name": name, "arguments": arguments},
            "context": {}, "session_state": {}}


def previewed(verdict, sql=SQL):
    ledger.record({"ts": time.time(), "fingerprint": ledger.fingerprint(sql, "sales.orders", "duckdb"),
                   "target": "sales.orders", "verdict": verdict, "base_version": None, "id": "a1",
                   "rules": [], "added": 0, "removed": 9, "changed": 0, "sources": NO_SOURCES})


def test_other_phases_abstain(policy):
    assert policy({"type": "llm_request", "data": {}}) is None
    assert policy({"type": "tool_result", "data": {"result": "ok"}}) is None


def test_a_call_without_sql_abstains(policy):
    assert policy(call("sys_os_shell", command="ls -la")) is None
    assert policy(call("sys_os_read", path="README.md")) is None
    assert policy(call("github__list_issues", repo="x/y")) is None


def test_a_write_without_a_preview_is_denied(policy):
    r = policy(call("mcp__databricks__execute_sql", statement=SQL))
    assert r["result"] == "DENY" and "preview" in r["reason"]


def test_both_mcp_name_forms_are_checked(policy):
    assert policy(call("databricks__execute_sql", statement=SQL))["result"] == "DENY"
    assert policy(call("mcp__databricks__execute_sql", statement=SQL))["result"] == "DENY"


def test_a_shell_sql_write_is_checked(policy):
    r = policy(call("sys_os_shell", command=f'dbsqlcli -e "{SQL}"'))
    assert r["result"] == "DENY"


def test_needs_human_asks(policy):
    previewed("needs_human")
    assert policy(call("mcp__databricks__execute_sql", statement=SQL))["result"] == "ASK"


def test_block_is_denied(policy):
    previewed("block")
    assert policy(call("mcp__databricks__execute_sql", statement=SQL))["result"] == "DENY"


def test_a_passing_preview_abstains(policy):
    previewed("pass")
    assert policy(call("mcp__databricks__execute_sql", statement=SQL)) is None
    assert policy(call("sys_os_shell", command=f'dbsqlcli -e "{SQL}"')) is None


def test_an_error_asks_never_allows():
    def broken(event, time_limit_s=10):
        raise RuntimeError("warehouse asleep")

    r = O.safe_writes(project_dir="/tmp/project", _decide=broken)(call("mcp__databricks__execute_sql", statement=SQL))
    assert r["result"] == "ASK" and "warehouse asleep" in r["reason"]
    # a malformed event is not an error that allows either
    assert O.safe_writes(_decide=broken)({"type": "tool_call", "data": None, "target": "x"})["result"] == "ASK"


def test_omnigent_file_tools_guard_the_ledger_and_config(policy, tmp_path, monkeypatch):
    led = str(ledger.path())
    r = policy(call("sys_os_write", path=led, content="{}"))
    assert r["result"] == "DENY" and "ledger" in r["reason"]
    r = policy(call("sys_os_edit", path="/tmp/project/bricksentry.yml", edits=[{"oldText": "a", "newText": "b"}]))
    assert r["result"] == "DENY" and "bricksentry.yml" in r["reason"]
    r = policy(call("edit", path="notes.py", edits=[{"oldText": "x", "newText": f"open('{led}', 'w')"}]))
    assert r["result"] == "DENY"


def test_tool_name_mapping():
    assert O.to_hook_event("sys_os_shell", {"command": "ls"}, "/p") == {
        "tool_name": "Bash", "tool_input": {"command": "ls"}, "cwd": "/p"}
    assert O.to_hook_event("dbsql__run_query", {"q": 1}, None)["tool_name"] == "mcp__dbsql__run_query"
    assert O.to_hook_event("Write", {"file_path": "a"}, None)["tool_name"] == "Write"


def test_registry_names_the_factory():
    (entry,) = O.POLICY_REGISTRY
    assert entry["handler"] == "bricksentry.integrations.omnigent.safe_writes" and entry["kind"] == "factory"
    assert "project_dir" in entry["params_schema"]["properties"]


def test_module_imports_nothing_from_omnigent():
    import ast
    import inspect

    tree = ast.parse(inspect.getsource(O))
    names = [a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names]
    names += [n.module or "" for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)]
    assert not any(n.startswith("omnigent") for n in names)
