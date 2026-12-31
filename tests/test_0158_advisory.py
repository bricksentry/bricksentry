"""Findings 4 to 8 of an outside report on 0.1.57: SQL a runner reads that the hook didn't, a write
aimed at another workspace, Databricks CLI commands that change data without SQL, and a preview made
with a different config. Each must not be allowed without a matching preview."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from bricksentry import Config, ledger
from bricksentry import hook as H

BIG = "DELETE FROM sales.orders WHERE order_id <= 900"
ONE = "UPDATE sales.orders SET status = 'held' WHERE order_id = 42"
CFG = {"backend": {"type": "duckdb"}, "sandbox_schema": "sandbox", "tables": {"sales.orders": {"keys": ["order_id"]}}}
QUERY = "databricks experimental aitools tools query "
API = "databricks api post /api/2.0/sql/statements --json "


@pytest.fixture
def project(tmp_path):
    (tmp_path / "cleanup.sql").write_text(BIG)
    (tmp_path / "a.sql").write_text(BIG)
    (tmp_path / "b.sql").write_text("SELECT 1")
    return tmp_path


def bash(cmd, cwd, cfg=CFG):
    c = Config.from_dict(cfg)
    return H.decide({"tool_name": "Bash", "tool_input": {"command": cmd}, "cwd": str(cwd)},
                    load_config=lambda _: c, make_backend=lambda _c: None)


# ---- 4: SQL files and wrappers -------------------------------------------------------------------


@pytest.mark.parametrize("cmd", [
    QUERY + "cleanup.sql",
    QUERY + "--file cleanup.sql",
    QUERY + "--file=cleanup.sql",
    "cat cleanup.sql | " + QUERY,
    QUERY + "< cleanup.sql",
    QUERY + f'"{BIG}"',
])
def test_aitools_query_reads_its_sql(project, cmd):
    statements, unknown = H.sql_from_bash(cmd, str(project))
    assert BIG in statements or unknown


def test_aitools_query_of_a_read_is_left_alone(project):
    (project / "r.sql").write_text("SELECT 1")
    assert H.sql_from_bash(QUERY + "r.sql", str(project)) == ([], False)


@pytest.mark.parametrize("cmd", [
    "cat a.sql > b.sql && dbsqlcli -e b.sql",
    "cp a.sql b.sql; dbsqlcli -e b.sql",
    "sed -i 's/SELECT 1/DELETE FROM sales.orders/' b.sql && dbsqlcli -e b.sql",
])
def test_a_file_changed_in_the_same_command_is_not_read_as_it_was(project, cmd):
    statements, unknown = H.sql_from_bash(cmd, str(project))
    assert unknown or BIG in statements


@pytest.mark.parametrize("cmd", [
    "bash -c 'dbsqlcli -e cleanup.sql'",
    "sh -c \"dbsqlcli -e cleanup.sql\"",
    f"bash -lc 'dbsqlcli -e \"{BIG}\"'",
])
def test_sql_inside_a_shell_wrapper_is_read(project, cmd):
    statements, unknown = H.sql_from_bash(cmd, str(project))
    assert BIG in statements or unknown
    assert bash(cmd, project).kind == "deny"


# ---- 5: SQL across lines in an API body ----------------------------------------------------------


def test_multi_line_sql_in_an_api_body_is_read(project):
    cmd = API + "'" + json.dumps({"statement": "UPDATE sales.orders\nSET amount = 0"}) + "'"
    statements, unknown = H.sql_from_bash(cmd, str(project))
    assert statements == ["UPDATE sales.orders\nSET amount = 0"]


def test_multi_line_sql_in_a_flag_is_read(project):
    statements, _ = H.sql_from_bash('dbsqlcli -e "UPDATE sales.orders\nSET amount = 0"', str(project))
    assert statements


# ---- 6: another workspace or sign-in -------------------------------------------------------------


@pytest.mark.parametrize("cmd", [
    f'export DATABRICKS_CONFIG_PROFILE=live && dbsqlcli -e "{ONE}"',
    f'DATABRICKS_HOST=https://live.cloud.databricks.com dbsqlcli -e "{ONE}"',
    f'env DATABRICKS_TOKEN=x dbsqlcli -e "{ONE}"',
    f'dbsqlcli --hostname live.cloud.databricks.com -e "{ONE}"',
    f'databricks --profile live api post /api/2.0/sql/statements --json \'{json.dumps({"statement": ONE})}\'',
    f'databricks -p live experimental aitools tools query "{ONE}"',
])
def test_a_write_aimed_at_another_workspace_is_denied(project, cmd, monkeypatch):
    for v in ("DATABRICKS_CONFIG_PROFILE", "DATABRICKS_HOST", "DATABRICKS_TOKEN"):
        monkeypatch.delenv(v, raising=False)
    d = bash(cmd, project)
    assert d.kind == "deny" and "workspace" in d.reason


def test_the_same_profile_the_hook_uses_is_fine(project, monkeypatch):
    monkeypatch.setenv("DATABRICKS_CONFIG_PROFILE", "live")
    why = H._other_workspace(f'export DATABRICKS_CONFIG_PROFILE=live && dbsqlcli -e "{ONE}"')
    assert why is None


# ---- 7: CLI commands that change data without SQL ------------------------------------------------


@pytest.mark.parametrize("cmd", [
    "databricks tables delete main.sales.orders",
    "databricks schemas delete main.sales --force",
    "databricks catalogs delete main --force",
    "databricks volumes delete main.sales.files",
    "databricks api delete /api/2.1/unity-catalog/tables/main.sales.orders",
    "databricks jobs run-now 123",
    "databricks jobs submit --json @run.json",
    "databricks pipelines start-update abc --full-refresh",
    "databricks bundle run nightly",
    "databricks fs rm -r dbfs:/Volumes/main/sales/files",
])
def test_cli_commands_that_change_data_are_not_let_through(project, cmd):
    d = bash(cmd, project)
    assert d.kind in ("ask", "deny") and "preview" in d.reason


@pytest.mark.parametrize("cmd", [
    "databricks tables get main.sales.orders",
    "databricks jobs list",
    "databricks schemas list main",
    "databricks api get /api/2.1/unity-catalog/tables/main.sales.orders",
    "databricks auth token",
])
def test_cli_reads_are_left_alone(project, cmd):
    assert bash(cmd, project).kind is None


def test_cli_changes_are_left_alone_without_a_config(project):
    d = H.decide({"tool_name": "Bash", "tool_input": {"command": "databricks tables delete main.s.t"},
                  "cwd": str(project)}, load_config=lambda _: None)
    assert d.kind is None


# ---- 8: a preview made with another config -------------------------------------------------------


def test_a_preview_records_the_config_it_used():
    a = ledger.config_fingerprint(Config.from_dict({**CFG, "policy": "builtin:agent-safe"}))
    b = ledger.config_fingerprint(Config.from_dict({**CFG, "policy": {"rules": []}}))
    assert a and b and a != b
    assert a == ledger.config_fingerprint(Config.from_dict({**CFG, "policy": "builtin:agent-safe"}))


def test_hook_settings_do_not_change_the_fingerprint():
    a = ledger.config_fingerprint(Config.from_dict(CFG))
    assert a == ledger.config_fingerprint(Config.from_dict({**CFG, "hook": {"max_age_minutes": 5}}))


def test_a_preview_made_with_a_looser_config_does_not_count(tmp_path, monkeypatch):
    """Deepak's script: needs_human with the real config, pass with a config with no rules, then run."""
    monkeypatch.chdir(tmp_path)
    import duckdb

    con = duckdb.connect("shop.duckdb")
    con.execute("CREATE SCHEMA sales; CREATE SCHEMA sandbox")
    con.execute("CREATE TABLE sales.orders AS SELECT i::INT AS order_id, 'ok' AS status FROM range(1, 1001) t(i)")
    con.close()
    real = ("backend: {type: duckdb, database: shop.duckdb}\nsandbox_schema: sandbox\n"
            "tables: {sales.orders: {keys: [order_id]}}\npolicy: builtin:agent-safe\n")
    Path("bricksentry.yml").write_text(real)
    Path("open.yml").write_text("rules: []\n")
    Path("loose.yml").write_text(real.replace("builtin:agent-safe", "open.yml"))
    cli = [sys.executable, "-m", "bricksentry.cli"]
    for cfg in ("bricksentry.yml", "loose.yml"):
        r = subprocess.run(cli + ["preview", "sales.orders", "--sql", BIG, "--config", cfg, "--format", "json"],
                           capture_output=True, text=True, env={**__import__("os").environ})
        assert r.returncode in (0, 1, 2, 3), r.stderr
    ev = {"tool_name": "mcp__databricks__execute_sql", "tool_input": {"statement": BIG}, "cwd": str(tmp_path)}
    d = H.decide(ev)
    assert d.kind == "deny" and "config" in d.reason


def test_a_preview_from_an_older_version_is_denied(tmp_path):
    entry = {"ts": __import__("time").time(), "fingerprint": ledger.fingerprint(BIG, "sales.orders", "duckdb"),
             "target": "sales.orders", "verdict": "pass", "base_version": None}
    ledger.record(entry)
    c = Config.from_dict(CFG)
    d = H.decide({"tool_name": "mcp__databricks__execute_sql", "tool_input": {"statement": BIG}, "cwd": str(tmp_path)},
                 load_config=lambda _: c, make_backend=lambda _c: None)
    assert d.kind == "deny" and "older than 0.1.58" in d.reason


def test_the_profile_in_bricksentry_yml_is_fine(monkeypatch):
    monkeypatch.delenv("DATABRICKS_CONFIG_PROFILE", raising=False)
    assert H._other_workspace(f'dbsqlcli --profile p -e "{ONE}"', {"type": "databricks", "profile": "p"}) is None
    assert H._other_workspace(f'dbsqlcli --profile q -e "{ONE}"', {"type": "databricks", "profile": "p"})


# ---- 9: SQL tools without a server name, and other shells ----------------------------------------


@pytest.mark.parametrize("tool,ti", [
    ("execute_sql", {"statement": BIG}),
    ("run_sql", {"sql": BIG}),
    ("sql_query", {"query": BIG}),
])
def test_plain_sql_tool_names_are_checked(tool, ti, tmp_path):
    c = Config.from_dict(CFG)
    d = H.decide({"tool_name": tool, "tool_input": ti, "cwd": str(tmp_path)}, load_config=lambda _: c,
                 make_backend=lambda _c: None)
    assert d.kind == "deny"


@pytest.mark.parametrize("tool", ["PowerShell", "Monitor"])
def test_powershell_and_monitor_are_read_like_bash(tool, project):
    c = Config.from_dict(CFG)
    d = H.decide({"tool_name": tool, "tool_input": {"command": f'dbsqlcli -e "{BIG}"'}, "cwd": str(project)},
                 load_config=lambda _: c, make_backend=lambda _c: None)
    assert d.kind == "deny"


@pytest.mark.parametrize("tool", ["PowerShell", "pwsh", "Monitor"])
def test_the_omnigent_policy_reads_other_shells(tool):
    from bricksentry.integrations import omnigent as O

    assert O.to_hook_events(tool, {"command": "ls"}, "/p")[0]["tool_name"] == "Bash"


def test_claude_code_tools_and_searches_are_left_alone(tmp_path):
    c = Config.from_dict(CFG)
    for tool, ti in [("WebSearch", {"query": "DELETE FROM sales.orders"}), ("Grep", {"pattern": "UPDATE x SET"}),
                     ("ToolSearch", {"query": "UPDATE sales.orders"}), ("Read", {"file_path": "/x.sql"})]:
        assert H.decide({"tool_name": tool, "tool_input": ti, "cwd": str(tmp_path)}, load_config=lambda _: c).kind is None


@pytest.mark.parametrize("cmd", [
    "sed -i 's/enabled: true/enabled: false/' *.yml",
    "sed -i 's/x/y/' p2/*.y*ml && mv p2 project",
    "rm -f *.yaml",
    "cp /tmp/open.yml ./*.yml",
])
def test_a_wildcard_that_reaches_the_config_asks(project, cmd):
    assert bash(cmd, project).kind in ("ask", "deny")


def test_a_wildcard_that_cannot_reach_the_config_is_fine(project):
    assert bash("rm -f *.log", project).kind is None
