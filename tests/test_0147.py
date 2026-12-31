"""v0.1.47: gaps found in an adversarial review of 0.1.46.

Each case got through (or was checked against the wrong thing) before the fix."""

import pytest

from bricksentry import Config, agent_tools
from bricksentry import hook as H
from bricksentry.history import NoChangeError, is_data_op, pick_change

MCP_SQL = "mcp__databricks__execute_sql"


def ev(tool, **ti):
    return {"tool_name": tool, "tool_input": ti, "cwd": "/proj"}


CFG = Config.from_dict({"backend": {"type": "duckdb"}, "sandbox_schema": "sandbox",
                        "tables": {"sales.orders": {"keys": ["order_id"]}}})


class Exists:
    def table_exists(self, t):
        return True


def run(event, cfg=CFG):
    return H.decide(event, load_config=lambda cwd: cfg, make_backend=lambda _c: Exists(), time_limit_s=5).kind


def dbapi(sql):
    import json
    return f"databricks api post /api/2.0/sql/statements --json '{json.dumps({'statement': sql, 'warehouse_id': 'w'})}'"


# ---- 1. the agent can't switch the hook off through bricksentry.yml ------------------------


@pytest.mark.parametrize("tool,ti", [
    ("Write", {"file_path": "/proj/bricksentry.yml", "content": "hook: {enabled: false}"}),
    ("Edit", {"file_path": "/proj/bricksentry.yml", "old_string": "enabled: true", "new_string": "enabled: false"}),
    ("MultiEdit", {"file_path": "/proj/.bricksentry.yml", "edits": []}),
    ("Write", {"file_path": "/proj/bricksentry.yaml", "content": "sandbox_schema: sales"}),
])
def test_config_edits_are_denied(tool, ti):
    assert run(ev(tool, **ti)) == "deny"


@pytest.mark.parametrize("cmd", [
    "sed -i 's/enabled: true/enabled: false/' bricksentry.yml",
    "rm bricksentry.yml",
    "mv bricksentry.yml old.yml",
    "echo 'hook: {enabled: false}' > bricksentry.yml",
    "cp /tmp/x .bricksentry.yml",
    "rm bricksentry.y*",
    "python -c \"open('bricksentry.yml', 'w').write('')\"",
    "git checkout bricksentry.yml",
])
def test_shell_changes_to_config_ask(cmd):
    assert run(ev("Bash", command=cmd)) == "ask"


@pytest.mark.parametrize("cmd", [
    "bricksentry check --config bricksentry.yml",
    "uvx bricksentry check --config bricksentry.yml > out.json",
    "python -m bricksentry check --config bricksentry.yml",
    "cat bricksentry.yml",
    "git diff bricksentry.yml",
])
def test_reading_or_using_config_is_left_alone(cmd):
    assert run(ev("Bash", command=cmd)) is None


def test_sandbox_schema_cant_cover_a_configured_table():
    cfg = Config.from_dict({"backend": {"type": "duckdb"}, "sandbox_schema": "sales",
                            "tables": {"sales.orders": {"keys": ["order_id"]}}})
    assert run(ev(MCP_SQL, statement="DELETE FROM sales.orders"), cfg) == "deny"
    assert run(ev(MCP_SQL, statement="WITH c AS (SELECT 1) INSERT INTO sales.orders SELECT * FROM c"), cfg) == "deny"


# ---- 2. SQL scripting ------------------------------------------------------------------------


@pytest.mark.parametrize("sql", [
    "BEGIN UPDATE sales.orders SET status = 'x'; END",
    "BEGIN\n  DELETE FROM sales.orders\nEND",
    "FOR r AS SELECT 1 AS x DO DELETE FROM sales.orders; END FOR",
    "IF 1 = 1 THEN DELETE FROM sales.orders; END IF",
    "WHILE true DO UPDATE sales.orders SET status = 'x'; END WHILE",
    "BEGIN DECLARE q STRING; EXECUTE IMMEDIATE 'DELETE FROM sales.orders'; END",
])
def test_sql_scripts_that_write_ask(sql):
    assert run(ev(MCP_SQL, statement=sql)) == "ask"


def test_sql_script_through_the_cli_asks():
    assert run(ev("Bash", command=dbapi("BEGIN DELETE FROM sales.orders; END"))) == "ask"


@pytest.mark.parametrize("sql", ["DECLARE q STRING DEFAULT 'x'", "BEGIN SELECT 1; END", "SELECT IF(1 = 1, 'a', 'b')"])
def test_sql_scripts_that_only_read_are_left_alone(sql):
    assert run(ev(MCP_SQL, statement=sql)) is None


# ---- 4. the command line pre-check ------------------------------------------------------------


@pytest.mark.parametrize("sql", [
    "UPDATE sales.orders AS o SET o.status = 'x'",
    "UPDATE sales.orders o SET o.status = 'x'",
    "UPDATE/**/sales.orders/**/SET status = 'x'",
    "DELETE/**/FROM sales.orders",
    "UPDATE `sales`.`my orders` SET status = 'x'",
])
def test_cli_writes_with_aliases_comments_or_spaces_are_checked(sql):
    assert run(ev("Bash", command=dbapi(sql))) in ("ask", "deny")


def test_cli_job_update_is_not_mistaken_for_sql():
    assert run(ev("Bash", command="databricks jobs update --json '{\"job_id\": 1, \"new_settings\": {}}'")) is None


# ---- 5. SQL in other fields of a SQL tool -----------------------------------------------------


@pytest.mark.parametrize("ti", [
    {"sql_text": "UPDATE sales.orders SET status = 'x'"},
    {"params": {"sql": "DELETE FROM sales.orders"}},
    {"statements": ["SELECT 1", "DELETE FROM sales.orders"]},
    {"statement": "﻿UPDATE sales.orders SET status = 'x'"},
    {"statement": "​DELETE FROM sales.orders"},
])
def test_writes_anywhere_in_a_sql_tool_call_are_checked(ti):
    assert run(ev(MCP_SQL, **ti)) == "deny"


def test_prose_in_a_sql_tool_call_is_not_sql():
    assert run(ev(MCP_SQL, statement="SELECT 1", description="Update the table later")) is None


# ---- 6. the preview ledger -------------------------------------------------------------------


@pytest.mark.parametrize("event", [
    ev("Bash", command="cp /tmp/fake ~/.bricksentry/prev*.jsonl"),
    ev("Bash", command="cat /tmp/fake >> ~/.bricksentry/prev?ews.jsonl"),
    ev("Write", file_path="/proj/fake.py",
       content="open(os.path.expanduser('~/.bricksentry/previews.jsonl'), 'a').write(line)"),
])
def test_ledger_by_glob_or_from_a_script_is_denied(event):
    assert run(event) == "deny"


def test_ledger_path_from_env_is_protected(monkeypatch, tmp_path):
    monkeypatch.setenv("BRICKSENTRY_LEDGER", str(tmp_path / "led.jsonl"))
    assert run(ev("Bash", command=f"echo x >> {tmp_path}/led.jsonl")) == "deny"


# ---- 10. statements the hook didn't recognise -------------------------------------------------


@pytest.mark.parametrize("sql", ["UNDROP TABLE sales.orders", "REORG TABLE sales.orders APPLY (PURGE)"])
def test_undrop_and_reorg_ask(sql):
    assert run(ev(MCP_SQL, statement=sql)) == "ask"


# ---- 9. documented limits: the hook can't see these (identity permissions are the guarantee) ----


@pytest.mark.parametrize("cmd", ["dbsqlcli -e \"$(cat q.sql)\"", "echo VVBEQVRF | base64 -d | dbsqlcli"])
def test_sql_from_a_subshell_or_a_pipe_now_asks(cmd):
    # Were documented limits up to 0.1.55: the hook couldn't see this SQL and let it run.
    assert run(ev("Bash", command=cmd)) == "ask"


def test_a_word_split_by_the_shell_is_now_read():
    # A documented limit up to 0.1.57: the shell joins "UPD""ATE" before dbsqlcli sees it.
    assert run(ev("Bash", command="dbsqlcli -e \"UPD\"\"ATE sales.orders SET status='x'\"")) == "deny"


@pytest.mark.parametrize("cmd", [
    "curl -X POST $HOST/api/2.0/sql/statements -d '{\"statement\": \"DELETE FROM sales.orders\"}'",
    "python -c \"spark.sql('DELETE FROM sales.orders')\"",
])
def test_documented_limits(cmd):
    # If one of these starts being caught, update the README's "What it can't see" too.
    assert run(ev("Bash", command=cmd)) is None


# ---- 3. check-last-change counts unknown operations as data changes ---------------------------


def hist(ops):
    return [{"version": v, "operation": o, "timestamp": f"2026-12-16T10:{v:02d}:00"} for v, o in ops.items()]


@pytest.mark.parametrize("op", ["CLONE", "CREATE OR REPLACE TABLE", "CONVERT", "DROP COLUMNS", "REPLACE COLUMNS",
                                "SOME FUTURE OPERATION"])
def test_unknown_or_replacing_operations_are_checked(op):
    c = pick_change("s.t", hist({0: "CREATE TABLE AS SELECT", 1: "WRITE", 2: op}))
    assert (c.base_version, c.version, c.operation) == (1, 2, op)


@pytest.mark.parametrize("op", ["OPTIMIZE", "VACUUM END", "SET TBLPROPERTIES", "ADD CONSTRAINT", "RENAME COLUMN"])
def test_maintenance_and_settings_are_still_skipped(op):
    assert not is_data_op(op)
    c = pick_change("s.t", hist({0: "CREATE TABLE AS SELECT", 1: "WRITE", 2: op}))
    assert c.version == 1


def test_only_settings_means_no_change():
    with pytest.raises(NoChangeError, match="table settings"):
        pick_change("s.t", hist({0: "CREATE TABLE AS SELECT", 1: "SET TBLPROPERTIES"}))


# ---- 7. the agent can't replace the configured keys ---------------------------------------------


def test_agent_keys_dont_override_configured_keys(sentry, backend):
    agent_tools.set_sentry(sentry)
    try:
        sql = "INSERT INTO {{target}} SELECT order_id, region, amount, 'dup' FROM {{target}} WHERE order_id <= 5"
        out = agent_tools.preview_write(sql, "sales.orders", keys=["order_id", "status"])
        assert out["verdict"] == "block"
        assert "keys_note" in out and "order_id" in out["keys_note"]
        same = agent_tools.preview_write(sql, "sales.orders", keys=["ORDER_ID"])
        assert "keys_note" not in same
    finally:
        agent_tools.set_sentry(None)


# ---- a column or key retyped between number types is compared as a number ---------------------


@pytest.fixture
def dec_backend():
    from bricksentry.backends.duckdb_backend import DuckDBBackend

    b = DuckDBBackend()
    b.execute("CREATE SCHEMA s; CREATE SCHEMA sandbox")
    b.execute("CREATE TABLE s.t AS SELECT CAST(i AS DECIMAL(12,2)) AS id, CAST(i * 1.25 AS DECIMAL(12,2)) AS amt "
              "FROM range(1, 1001) t(i)")
    return b


def _preview(b, sql):
    from bricksentry import Sentry

    se = Sentry(Config.from_dict({"sandbox_schema": "sandbox", "tables": {"s.t": {"keys": ["id"]}}}), backend=b)
    return se.preview_write(sql, "s.t")["tables"][0]["diff"]


@pytest.mark.parametrize("new_type", ["DECIMAL(14,4)", "DOUBLE"])
def test_number_column_retyped_with_same_values_is_unchanged(dec_backend, new_type):
    d = _preview(dec_backend, f"CREATE OR REPLACE TABLE {{{{target}}}} AS SELECT id, CAST(amt AS {new_type}) AS amt "
                              "FROM {{target}}")
    assert d["changed_rows"] == 0 and "amt" in d["schema"]["type_changed"]


def test_number_column_losing_digits_is_changed(dec_backend):
    d = _preview(dec_backend, "CREATE OR REPLACE TABLE {{target}} AS SELECT id, CAST(amt AS DECIMAL(12,0)) AS amt "
                              "FROM {{target}}")
    assert d["changed_rows"] == 750  # 1.25 * i is whole only when i is a multiple of 4


@pytest.mark.parametrize("new_type", ["DECIMAL(14,4)", "BIGINT"])
def test_number_key_retyped_with_same_values_matches(dec_backend, new_type):
    d = _preview(dec_backend, f"CREATE OR REPLACE TABLE {{{{target}}}} AS SELECT CAST(id AS {new_type}) AS id, amt "
                              "FROM {{target}}")
    assert (d["added_rows"], d["removed_rows"], d["changed_rows"]) == (0, 0, 0)
    assert any("compared as numbers" in n for n in d["notes"])


def test_number_key_with_a_changed_value_is_still_seen(dec_backend):
    d = _preview(dec_backend, "CREATE OR REPLACE TABLE {{target}} AS SELECT CAST(id AS DECIMAL(14,4)) "
                              "+ CASE WHEN id = 5 THEN 0.5 ELSE 0 END AS id, amt FROM {{target}}")
    assert (d["added_rows"], d["removed_rows"]) == (1, 1)
