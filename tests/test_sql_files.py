"""SQL that a shell command runs from a file or a pipe (dbsqlcli -e file.sql, cat file | dbsqlcli -e -,
databricks api ... --json @file): the hook reads local files and asks when it can't see the SQL."""

from __future__ import annotations

import json
import time

import pytest

from bricksentry import Config, ledger
from bricksentry import hook as H
from bricksentry.integrations import omnigent as O

SQL = "DELETE FROM sales.orders WHERE order_id < 10"
READ = "SELECT count(*) FROM sales.orders"
NO_SOURCES = {"complete": True, "reason": None, "objects": {}}


@pytest.fixture
def project(tmp_path):
    (tmp_path / "update.sql").write_text(SQL + ";\n")
    (tmp_path / "report.sql").write_text(READ + "\n")
    (tmp_path / "req.json").write_text(json.dumps({"statement": SQL, "warehouse_id": "w"}))
    return tmp_path


def found(cmd, cwd):
    statements, unparsed = H.sql_from_bash(cmd, cwd=str(cwd))
    return [s.strip().rstrip(";") for s in statements], unparsed


@pytest.mark.parametrize("cmd", [
    "dbsqlcli -e update.sql",
    "dbsqlcli --execute update.sql",
    "dbsqlcli --execute=update.sql",
    "dbsqlcli -e ./update.sql --table-format csv",
    "cat update.sql | dbsqlcli -e -",
    "dbsqlcli -e - < update.sql",
    "cd /tmp && dbsqlcli -e {dir}/update.sql",
])
def test_a_sql_file_is_read_and_checked(project, cmd):
    assert found(cmd.format(dir=project), project) == ([SQL], False)


def test_a_json_request_file_is_read(project):
    cmd = "databricks api post /api/2.0/sql/statements --json @req.json"
    assert found(cmd, project) == ([SQL], False)


@pytest.mark.parametrize("cmd", [
    "dbsqlcli -e report.sql",
    "cat report.sql | dbsqlcli -e -",
    "dbsqlcli -e - < report.sql",
    'dbsqlcli -e "SELECT 1" | head -5',
    "databricks clusters list | grep RUNNING",
])
def test_reads_and_output_pipes_run_without_a_prompt(project, cmd):
    assert found(cmd, project) == ([], False)


@pytest.mark.parametrize("cmd", [
    "python make_sql.py | dbsqlcli -e -",
    "curl -s https://example.com/x.sql | dbsqlcli -e -",
    "dbsqlcli -e - < missing.sql",
    "dbsqlcli -e $SQL_FILE",
])
def test_sql_the_hook_cannot_see_asks(project, cmd):
    assert found(cmd, project) == ([], True)


def test_a_relative_file_without_a_folder_asks():
    assert H.sql_from_bash("dbsqlcli -e update.sql", cwd=None) == ([], True)


def test_a_file_too_big_or_unreadable_asks(project):
    (project / "big.sql").write_text("-- x\n" * (H.MAX_SHELL_CHARS // 4))
    (project / "dir.sql").mkdir()
    assert found("dbsqlcli -e big.sql", project) == ([], True)
    assert found("dbsqlcli -e dir.sql", project) == ([], True)


def test_inline_sql_is_unchanged(project):
    assert found(f'dbsqlcli -e "{SQL}"', project) == ([SQL], False)
    assert found("ls -la", project) == ([], False)


def _config(_cwd):
    return Config.from_dict({"backend": {"type": "duckdb"}, "sandbox_schema": "sandbox",
                             "tables": {"sales.orders": {"keys": ["order_id"]}}})


def test_the_hook_stops_a_file_write_without_a_preview(project, backend):
    d = H.decide({"tool_name": "Bash", "tool_input": {"command": "dbsqlcli -e update.sql"}, "cwd": str(project)},
                 load_config=_config, make_backend=lambda _c: backend, time_limit_s=10)
    assert d.kind in ("ask", "deny") and "preview" in d.reason


def test_the_hook_lets_a_previewed_file_write_run(project, backend):
    ledger.record({"ts": time.time(), "fingerprint": ledger.fingerprint(SQL, "sales.orders", "duckdb"),
                   "target": "sales.orders", "verdict": "pass", "base_version": None, "id": "a1",
                   "rules": [], "added": 0, "removed": 9, "changed": 0, "sources": NO_SOURCES})
    d = H.decide({"tool_name": "Bash", "tool_input": {"command": "dbsqlcli -e update.sql"}, "cwd": str(project)},
                 load_config=_config, make_backend=lambda _c: backend, time_limit_s=10)
    assert d.kind in (None, "context")  # runs; "context" only adds a note for the agent


def test_the_omnigent_policy_denies_a_piped_write(project, backend):
    def decide(event, time_limit_s=10):
        return H.decide(event, load_config=_config, make_backend=lambda _c: backend, time_limit_s=time_limit_s)

    policy = O.safe_writes(project_dir=str(project), _decide=decide)
    for cmd in ("dbsqlcli -e update.sql", "python gen.py | dbsqlcli -e -"):
        event = {"type": "tool_call", "target": "sys_os_shell",
                 "data": {"name": "sys_os_shell", "arguments": {"command": cmd}}, "context": {}, "session_state": {}}
        assert policy(event)["result"] == "DENY"


@pytest.mark.parametrize("cmd", [
    "databricks jobs create --json @job.json",
    "databricks workspace import --file nb.py /Users/x/nb",
    "databricks bundle deploy -t dev",
])
def test_other_databricks_commands_with_files_run_without_a_prompt(cmd):
    assert H.sql_from_bash(cmd, cwd=None) == ([], False)


def test_a_sql_api_request_file_that_cannot_be_read_asks():
    cmd = "databricks api post /api/2.0/sql/statements --json @req.json"
    assert H.sql_from_bash(cmd, cwd=None) == ([], True)
