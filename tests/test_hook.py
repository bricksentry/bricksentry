"""The Claude Code PreToolUse hook (bricksentry.hook) and the preview ledger it reads."""

import io
import json
import shlex
import time

import pytest

from bricksentry import Config, ledger
from bricksentry import hook as H

MCP_SQL = "mcp__databricks__execute_sql"


def ev(tool, **ti):
    return {"tool_name": tool, "tool_input": ti, "cwd": "/tmp"}


@pytest.fixture
def run(config, backend):
    def _run(event, cfg=None, be=None):
        c = config if cfg is None else cfg
        return H.decide(event, load_config=lambda cwd: c, make_backend=lambda _c: be or backend, time_limit_s=10)
    return _run


NO_SOURCES = {"complete": True, "reason": None, "objects": {}}


def add(sql, target="sales.orders", verdict="pass", base_version=None, age_s=0, sources=NO_SOURCES, **extra):
    e = {"ts": time.time() - age_s, "fingerprint": ledger.fingerprint(sql, target, "duckdb"),
         "target": target, "verdict": verdict, "base_version": base_version, "id": "a1",
         "rules": extra.get("rules", []), "added": 0, "removed": 5, "changed": 0}
    if sources is not None:
        e["sources"] = sources
    ledger.record(e)


@pytest.fixture
def duck_config():
    return Config.from_dict({"backend": {"type": "duckdb"}, "sandbox_schema": "sandbox",
                             "tables": {"sales.orders": {"keys": ["order_id"]}}})


# ---- what the hook leaves alone ---------------------------------------------------


@pytest.mark.parametrize("event", [
    ev("Bash", command="ls -la"),
    ev("Bash", command='git commit -m "update docs: DELETE FROM is explained"'),
    ev("Bash", command='grep -n "DELETE FROM" queries/*.sql'),
    ev("Read", file_path="/tmp/x.sql"),
    ev(MCP_SQL, statement="SELECT * FROM sales.orders"),
    ev(MCP_SQL, statement="DESCRIBE HISTORY sales.orders"),
    ev("mcp__notes__save", code="UPDATE sales.orders SET status = 'x'"),
    ev("mcp__bricksentry__preview_write", sql="UPDATE sales.orders SET status = 'x'", target="sales.orders"),
    ev("mcp__plugin_bricksentry_bricksentry__preview_write", sql="DELETE FROM sales.orders", target="sales.orders"),
    ev(MCP_SQL, statement="INSERT INTO sandbox.scratch SELECT 1"),
])
def test_leaves_other_calls_alone(run, event):
    assert run(event).kind is None


def test_write_to_a_new_table_is_left_alone(run):
    assert run(ev(MCP_SQL, statement="INSERT INTO sales.brand_new SELECT 1 AS x")).kind is None


def test_no_config_or_disabled_means_no_hook(run, duck_config):
    e = ev(MCP_SQL, statement="UPDATE sales.orders SET status = 'x'")
    assert H.decide(e, load_config=lambda cwd: None).kind is None
    off = Config.from_dict({"hook": {"enabled": False}, "sandbox_schema": "sandbox"})
    assert run(e, cfg=off).kind is None


# ---- writes without a matching preview ------------------------------------------------


def test_write_without_preview_is_denied(run):
    d = run(ev(MCP_SQL, statement="UPDATE sales.orders SET status = 'x'"))
    assert d.kind == "deny" and "preview_write" in d.reason and "sales.orders" in d.reason


def test_statement_changed_after_preview_is_denied(run):
    add("UPDATE sales.orders SET status = 'x' WHERE region = 'APAC'")
    d = run(ev(MCP_SQL, statement="UPDATE sales.orders SET status = 'x' WHERE region = 'EMEA'"))
    assert d.kind == "deny"


def test_old_preview_is_denied(run):
    add("UPDATE sales.orders SET status = 'x'", age_s=31 * 60)
    assert run(ev(MCP_SQL, statement="UPDATE sales.orders SET status = 'x'")).kind == "deny"


def test_preview_of_another_table_does_not_count(run):
    add("UPDATE sales.orders SET status = 'x'", target="sales.other")
    assert run(ev(MCP_SQL, statement="UPDATE sales.orders SET status = 'x'")).kind == "deny"


# ---- writes with a matching preview ----------------------------------------------------


@pytest.mark.parametrize("verdict,kind", [("pass", "context"), ("warn", "context"), ("needs_human", "ask"),
                                          ("block", "deny"), ("weird", "ask")])
def test_verdict_decides(run, verdict, kind):
    add("DELETE FROM sales.orders WHERE region = 'APAC'", verdict=verdict, rules=["rows-removed"])
    d = run(ev(MCP_SQL, statement="DELETE FROM sales.orders WHERE region = 'APAC'"))
    assert d.kind == kind
    if kind != "context":
        assert d.reason.startswith("bricksentry:")
    if verdict in ("needs_human", "block"):
        assert "rows-removed" in d.reason


@pytest.mark.parametrize("executed", [
    "delete   from sales.orders\nwhere region = 'APAC';",
    '-- cleanup\nDELETE FROM "sales"."orders" WHERE region = \'APAC\'',
    "/* agent */ DELETE FROM sales.orders WHERE region = 'APAC' ;",
])
def test_formatting_differences_still_match(run, executed):
    add("DELETE FROM {{target}} WHERE region = 'APAC'")
    assert run(ev(MCP_SQL, statement=executed)).kind == "context"


def test_value_case_is_not_ignored(run):
    add("UPDATE sales.orders SET status = 'X'")
    assert run(ev(MCP_SQL, statement="UPDATE sales.orders SET status = 'x'")).kind == "deny"


class Versions:
    def __init__(self, v, fail=False):
        self.v, self.fail = v, fail

    def table_exists(self, t):
        return True

    def current_version(self, t):
        if self.fail:
            raise RuntimeError("warehouse asleep")
        return self.v


def test_table_changed_since_preview_is_denied(run):
    add("UPDATE sales.orders SET status = 'x'", base_version=7)
    e = ev(MCP_SQL, statement="UPDATE sales.orders SET status = 'x'")
    assert run(e, be=Versions(7)).kind == "context"
    d = run(e, be=Versions(9))
    assert d.kind == "deny" and "7 -> 9" in d.reason
    assert run(e, be=Versions(None)).kind == "ask"
    assert run(e, be=Versions(7, fail=True)).kind == "ask"


def test_version_check_can_be_turned_off(run, config):
    add("UPDATE sales.orders SET status = 'x'", base_version=7)
    cfg = Config.from_dict({"sandbox_schema": "sandbox", "hook": {"check_version": False}})
    assert run(ev(MCP_SQL, statement="UPDATE sales.orders SET status = 'x'"), cfg=cfg, be=Versions(9)).kind \
        == "context"


# ---- statements that can't be matched ----------------------------------------------------


@pytest.mark.parametrize("sql", ["DROP TABLE sales.orders", "TRUNCATE TABLE sales.orders",
                                 "ALTER TABLE sales.orders ADD COLUMN x INT", "RESTORE TABLE sales.orders TO VERSION AS OF 3",
                                 "GRANT SELECT ON TABLE sales.orders TO `x`"])
def test_destructive_statements_ask(run, sql):
    assert run(ev(MCP_SQL, statement=sql)).kind == "ask"


def test_several_statements_ask(run):
    add("UPDATE sales.orders SET status = 'x'")
    d = run(ev(MCP_SQL, statement="UPDATE sales.orders SET status = 'x'; DELETE FROM sales.orders"))
    assert d.kind == "ask" and "more than one" in d.reason


def test_a_semicolon_in_a_value_is_one_statement(run):
    add("UPDATE sales.orders SET status = 'a;b'")
    assert run(ev(MCP_SQL, statement="UPDATE sales.orders SET status = 'a;b'")).kind == "context"


# ---- shell commands ------------------------------------------------------------------------


def test_databricks_api_statement_is_checked(run):
    body = json.dumps({"warehouse_id": "w1", "statement": "UPDATE sales.orders SET status = 'x'"})
    cmd = f"databricks api post /api/2.0/sql/statements --json {shlex.quote(body)}"
    assert run(ev("Bash", command=cmd)).kind == "deny"
    add("UPDATE sales.orders SET status = 'x'")
    assert run(ev("Bash", command=cmd)).kind == "context"


def test_dbsqlcli_execute_is_checked(run):
    assert run(ev("Bash", command='dbsqlcli -e "DELETE FROM sales.orders WHERE order_id < 10"')).kind == "deny"


def test_shell_write_it_cant_take_apart_asks(run):
    cmd = """python -c "from databricks import sql; c = sql.connect(); c.cursor().execute('UPDATE sales.orders SET status = 1')" """
    assert run(ev("Bash", command=cmd)).kind == "ask"


# ---- the ledger itself ------------------------------------------------------------------


def test_ledger_edits_are_denied(run):
    p = str(ledger.path())
    assert run(ev("Write", file_path=p, content="{}")).kind == "deny"
    assert run(ev("Edit", file_path=p, old_string="a", new_string="b")).kind == "deny"
    assert run(ev("Bash", command=f"echo '{{}}' >> {p}")).kind == "deny"


def test_preview_write_records_the_ledger(sentry):
    sentry.preview_write("UPDATE {{target}} SET status = 'x' WHERE order_id < 10", "sales.orders")
    (e,) = ledger.entries()
    assert e["target"] == "sales.orders" and e["verdict"] in ("pass", "warn", "needs_human", "block")
    assert e["fingerprint"] == ledger.fingerprint("update sales.orders set status = 'x' where order_id < 10",
                                                  "sales.orders", "duckdb")
    assert e["changed"] == 9
    # names, versions, verdicts and counts only: never a value from the table
    assert set(e) == {"ts", "fingerprint", "target", "base_version", "base_id", "verdict", "id", "rules", "added", "removed",
                      "changed", "identity", "sources", "tags", "governance"}
    assert e["identity"] is None  # a local engine has no workspace or user to bind to
    assert (ledger.path().stat().st_mode & 0o777) == 0o600


def test_hook_matches_a_real_preview(sentry, config, backend):
    sql = "UPDATE sales.orders SET status = 'x' WHERE order_id < 10"
    out = sentry.preview_write(sql, "sales.orders")
    d = H.decide(ev(MCP_SQL, statement=sql), load_config=lambda cwd: config, make_backend=lambda c: backend)
    expected = {"pass": "context", "warn": "context", "needs_human": "ask", "block": "deny"}[out["verdict"]]
    assert d.kind == expected


def test_ledger_compacts(monkeypatch):
    monkeypatch.setattr(ledger, "_COMPACT_AT", 20)
    monkeypatch.setattr(ledger, "KEEP", 5)
    for i in range(25):
        ledger.record({"ts": i, "fingerprint": str(i), "target": "t"})
    assert len(ledger.entries()) <= 20 and ledger.entries()[-1]["fingerprint"] == "24"


# ---- the command ------------------------------------------------------------------------


def test_main_prints_nothing_for_an_unrelated_call():
    out = io.StringIO()
    assert H.main(io.StringIO(json.dumps(ev("Bash", command="ls"))), out) == 0
    assert out.getvalue() == ""


def test_main_asks_when_it_breaks():
    out = io.StringIO()
    assert H.main(io.StringIO("not json"), out) == 0
    d = json.loads(out.getvalue())["hookSpecificOutput"]
    assert d["permissionDecision"] == "ask" and d["hookEventName"] == "PreToolUse"


def test_hook_settings_typos_warn():
    c = Config.from_dict({"hook": {"max_age_minute": 5}})
    assert any("hook" in w and "max_age_minutes" in w for w in c.warnings)


def test_backticked_names_match_on_databricks(run):
    cfg = Config.from_dict({"backend": {"type": "databricks"}, "sandbox_schema": "main.sandbox"})
    ledger.record({"ts": time.time(), "fingerprint": ledger.fingerprint("DELETE FROM main.sales.orders WHERE x = 1"),
                   "target": "main.sales.orders", "verdict": "pass", "base_version": 1, "sources": NO_SOURCES})
    e = ev(MCP_SQL, statement="DELETE FROM `main`.`sales`.`orders` WHERE x = 1")
    assert run(e, cfg=cfg, be=Versions(1)).kind == "context"


def test_json_file_written_in_the_same_command_is_read(run):
    stmt = "UPDATE sales.orders SET status = 'shipped' WHERE order_id <= 10"
    body = json.dumps({"warehouse_id": "w1", "statement": stmt, "wait_timeout": "50s"})
    cmd = (f"cat > /tmp/x/upd.json <<'EOF'\n{body}\nEOF\n"
           "databricks api post /api/2.0/sql/statements --profile p --json @/tmp/x/upd.json")
    assert run(ev("Bash", command=cmd)).kind == "deny"
    add(stmt)
    assert run(ev("Bash", command=cmd)).kind == "context"


def test_json_file_from_elsewhere_still_asks(run):
    cmd = "databricks api post /api/2.0/sql/statements --json @/tmp/x/upd.json  # UPDATE sales.orders SET a = 1"
    assert run(ev("Bash", command=cmd)).kind == "ask"


def test_deny_mentions_an_old_server():
    from bricksentry import Config
    from bricksentry.hook import decide
    cfg = Config.from_dict({"sandbox_schema": "sandbox"})

    class B:
        def table_exists(self, t):
            return True

    d = decide(ev(MCP_SQL, statement="UPDATE sales.orders SET status = 'x'"), load_config=lambda c: cfg,
               make_backend=lambda c: B())
    assert d.kind == "deny" and "older than this hook" in d.reason


class Compacted(Versions):
    """The target got commits since the preview; ``ops`` says which."""

    def __init__(self, v, ops):
        super().__init__(v)
        self.ops = ops

    def data_unchanged_between(self, t, a, b):
        from bricksentry.backends.base import Backend

        return Backend.data_unchanged_between(self, t, a, b)

    def history(self, t, limit=50):
        return [{"version": v, "operation": op} for v, op in sorted(self.ops.items(), reverse=True)]


def test_target_only_compacted_since_preview_is_allowed(run):
    add("UPDATE sales.orders SET status = 'x'", base_version=7)
    e = ev(MCP_SQL, statement="UPDATE sales.orders SET status = 'x'")
    d = run(e, be=Compacted(9, {7: "UPDATE", 8: "OPTIMIZE", 9: "VACUUM END"}))
    assert d.kind == "context" and "maintenance commits" in d.reason and "7 -> 9" in d.reason
    d = run(e, be=Compacted(9, {7: "UPDATE", 8: "OPTIMIZE", 9: "MERGE"}))
    assert d.kind == "deny" and "7 -> 9" in d.reason
