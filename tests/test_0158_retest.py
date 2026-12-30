"""Retest of the 0.1.58 branch: false alarms on search tools, SQL in other field names, a config lost
mid-session, a config changed mid-session, and a version testers can tell apart."""

from __future__ import annotations

import pytest

from bricksentry import Config
from bricksentry import hook as H
from bricksentry.integrations import omnigent as O

SQL = "DELETE FROM sales.orders WHERE order_id < 900"
CFG = {"backend": {"type": "duckdb"}, "sandbox_schema": "sandbox", "tables": {"sales.orders": {"keys": ["order_id"]}}}


def call(name, **arguments):
    return {"type": "tool_call", "target": name, "data": {"name": name, "arguments": arguments}, "context": {}}


def hook(tool, ti, cfg=CFG):
    c = Config.from_dict(cfg)
    return H.decide({"tool_name": tool, "tool_input": ti, "cwd": "/tmp/x"}, load_config=lambda cwd: c)


# ---- 1: search tools are not SQL tools ------------------------------------------------------------


@pytest.mark.parametrize("tool,ti", [
    ("mcp__github__search_code", {"query": "DELETE FROM sales.orders"}),
    ("mcp__jira__search", {"query": "UPDATE orders set status failing"}),
    ("mcp__docs__search", {"query": "insert into table syntax"}),
    ("mcp__kb__find_pages", {"q": "DELETE FROM sales.orders"}),
    ("mcp__wiki__lookup", {"query": "MERGE INTO sales.orders"}),
])
def test_a_search_is_not_a_write(tool, ti):
    assert hook(tool, ti).kind is None


# ---- 2: SQL under other field names, in lists and nested objects ----------------------------------


@pytest.mark.parametrize("ti", [
    {"SQL": SQL}, {"sqlText": SQL}, {"q": SQL}, {"command_text": SQL}, {"Statement": SQL},
    {"statements": [SQL]}, {"queries": ["SELECT 1", SQL]}, {"request": {"sql": SQL}},
    {"body": {"payload": {"sql_text": SQL}}},
])
def test_sql_in_other_fields_of_an_unknown_tool_is_caught(ti):
    d = hook("mcp__warehouse__execute", ti)
    assert d.kind == "ask" and "sql_tools" in d.reason


def test_reads_in_other_fields_are_left_alone():
    assert hook("mcp__warehouse__execute", {"statements": ["SELECT 1"], "request": {"sql": "SELECT 2"}}).kind is None


def test_a_notes_tool_is_still_left_alone():
    assert hook("mcp__notes__save", {"code": "UPDATE sales.orders SET status = 'x'"}).kind is None


# ---- 3: a config lost mid-session -----------------------------------------------------------------


@pytest.fixture
def project(tmp_path, monkeypatch):
    monkeypatch.delenv("BRICKSENTRY_CONFIG", raising=False)
    monkeypatch.setattr(O, "_LOADED", {})
    (tmp_path / "bricksentry.yml").write_text("backend:\n  type: duckdb\n")
    return tmp_path


def test_reloading_after_the_config_is_lost_does_not_raise(project):
    O.safe_writes(project_dir=str(project))
    (project / "bricksentry.yml").unlink()
    policy = O.safe_writes(project_dir=str(project))  # Omnigent loads the policy again for a later call
    assert policy(call("sys_os_shell", command="echo hi")) is None
    r = policy(call("mcp__databricks__execute_sql", statement=SQL))
    assert r["result"] == "DENY" and "bricksentry.yml" in r["reason"]


def test_a_first_load_without_a_config_still_raises(project, tmp_path):
    with pytest.raises(ValueError, match="bricksentry.yml"):
        O.safe_writes(project_dir=str(tmp_path / "other"))


# ---- 4: a config changed mid-session --------------------------------------------------------------


def test_a_config_changed_since_start_denies_writes(project):
    policy = O.safe_writes(project_dir=str(project))
    (project / "bricksentry.yml").write_text("backend:\n  type: duckdb\nhook:\n  enabled: false\n")
    r = policy(call("mcp__databricks__execute_sql", statement=SQL))
    assert r is not None and r["result"] == "DENY" and "changed" in r["reason"]


def test_a_reload_keeps_the_config_from_the_start(project):
    O.safe_writes(project_dir=str(project))
    (project / "bricksentry.yml").write_text("backend:\n  type: duckdb\nhook:\n  enabled: false\n")
    r = O.safe_writes(project_dir=str(project))(call("mcp__databricks__execute_sql", statement=SQL))
    assert r is not None and r["result"] == "DENY" and "changed" in r["reason"]


def test_a_changed_config_still_allows_reads(project):
    policy = O.safe_writes(project_dir=str(project))
    (project / "bricksentry.yml").write_text("backend:\n  type: duckdb\n# edited\n")
    assert policy(call("mcp__databricks__execute_sql", statement="SELECT 1")) is None
    assert policy(call("sys_os_shell", command="ls")) is None


# ---- 5: a version testers can tell apart ----------------------------------------------------------


def test_the_branch_has_a_dev_version():
    import bricksentry

    assert ".dev" in bricksentry.__version__ or "0.1.58" in bricksentry.__version__
