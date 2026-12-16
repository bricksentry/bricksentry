"""Every CLI command end to end on a local DuckDB file: output formats, exit codes and
the error paths a CI job relies on (0 = below --fail-on, 1 = at or above, 2 = setup problem)."""

import json
import sys
from types import SimpleNamespace as NS

import click
import duckdb
import pytest
from click.testing import CliRunner

from bricksentry import cli
from bricksentry.assess import Bricksentry
from bricksentry.cli import main


@pytest.fixture
def proj(tmp_path, monkeypatch):
    """A DuckDB file with sales.orders and a candidate that adds duplicate keys."""
    db = tmp_path / "t.duckdb"
    con = duckdb.connect(str(db))
    con.execute("CREATE SCHEMA sales; CREATE SCHEMA sales_ci; CREATE SCHEMA sandbox")
    con.execute("CREATE TABLE sales.orders AS SELECT i AS order_id, i * 1.5 AS amount, 'ok' AS status "
                "FROM range(1, 101) t(i)")
    con.execute("CREATE TABLE sales_ci.orders AS SELECT * FROM sales.orders UNION ALL "
                "SELECT * FROM sales.orders WHERE order_id <= 3")
    con.execute("CREATE TABLE sales_ci.orders_ok AS SELECT * FROM sales.orders")
    con.close()
    (tmp_path / "bricksentry.yml").write_text(
        f"backend: {{type: duckdb, database: '{db}'}}\n"
        "sandbox_schema: sandbox\n"
        "tables:\n"
        "  sales.orders: {keys: [order_id], paths: ['pipelines/orders/**']}\n"
        "lineage:\n"
        "  type: static\n"
        "  edges: {sales.orders: [sales.daily, 'dashboard:Revenue']}\n"
        "  owners: {sales.daily: finance}\n"
        "  tags: {sales.daily: {certified: 'true'}}\n")
    monkeypatch.chdir(tmp_path)
    return tmp_path


def run(*args, **kw):
    return CliRunner().invoke(main, list(args), **kw)


def body(out):
    return json.loads(out[out.index("{"):])


# --- diff / impact / rollback --------------------------------------------------------------


def test_diff_text_and_json(proj):
    r = run("diff", "sales.orders", "sales_ci.orders")
    assert r.exit_code == 0, r.output
    assert "duplicate" in r.output.lower()
    r = run("diff", "sales.orders", "sales_ci.orders", "--format", "json", "-k", "order_id")
    assert r.exit_code == 0 and body(r.output)["candidate_rows"] == 103


def test_impact_text_and_json(proj):
    r = run("impact", "sales.orders")
    assert r.exit_code == 0 and "[table] sales.daily" in r.output and "finance" in r.output
    assert "certified" in r.output
    r = run("impact", "sales.orders", "--format", "json", "--depth", "1")
    names = {n["name"] for n in body(r.output)["downstream"]}
    assert {"sales.daily", "Revenue"} <= names or "sales.daily" in names


def test_rollback_prints_sql(proj):
    r = run("rollback", "sales.orders")
    assert r.exit_code == 0 and r.output.strip()


# --- assess --------------------------------------------------------------------------------


def test_assess_blocks_with_exit_1_and_writes_markdown(proj):
    out = proj / "report.md"
    r = run("assess", "-t", "sales.orders", "--candidate", "sales.orders=sales_ci.orders", "-o", str(out),
            "--no-notify")
    assert r.exit_code == 1, r.output
    assert r.output.startswith("BLOCK") and "[block] duplicate-keys" in r.output
    assert "Notify: finance" in r.output
    assert "duplicate" in out.read_text().lower()


def test_assess_formats_and_fail_on(proj):
    args = ["assess", "-t", "sales.orders", "--candidate", "sales.orders=sales_ci.orders_ok", "--no-notify"]
    r = run(*args, "--format", "json")
    assert r.exit_code == 0, r.output
    assert body(r.output)["verdict"] in ("pass", "needs_human", "warn")
    r = run(*args, "--format", "markdown", "--fail-on", "pass")
    assert r.exit_code == 1 and "sales.orders" in r.output


def test_assess_comment_and_notify(proj, monkeypatch):
    seen = {}
    monkeypatch.setattr("bricksentry.github.upsert_pr_comment",
                        lambda md, pr=None: seen.update(md=md, pr=pr) or "https://example.test/c/1")
    monkeypatch.setattr(Bricksentry, "notify", lambda self, a, pr=None, force=False: ["slack: sent"])
    r = run("assess", "-t", "sales.orders", "--candidate", "sales.orders=sales_ci.orders_ok", "--comment",
            "--pr", "7")
    assert r.exit_code == 0, r.output
    assert "PR comment: https://example.test/c/1" in r.output and "notify slack: sent" in r.output
    assert seen["pr"] == "7" and "sales.orders" in seen["md"]


def test_assess_nothing_to_do_exits_0(proj):
    r = run("assess")
    assert r.exit_code == 0 and "Nothing to assess" in r.output


def test_assess_from_git(proj, monkeypatch):
    monkeypatch.setattr("bricksentry.changes.changed_files", lambda base: ["pipelines/orders/job.py", "x.md"])
    r = run("assess", "--from-git", "origin/main", "--candidate", "sales.orders=sales_ci.orders_ok",
            "--no-notify")
    assert r.exit_code == 0, r.output
    assert "2 changed file(s) -> 1 table(s): sales.orders" in r.output


def test_assess_from_git_failure_exits_2(proj, monkeypatch):
    from bricksentry.changes import GitError

    def boom(base):
        raise GitError("git diff origin/main...HEAD failed: not a git repository")

    monkeypatch.setattr("bricksentry.changes.changed_files", boom)
    r = run("assess", "--from-git", "origin/main")
    assert r.exit_code == 2 and "not a git repository" in r.output


# --- preview -------------------------------------------------------------------------------


def test_preview_needs_sql(proj):
    r = run("preview", "sales.orders")
    assert r.exit_code == 2 and "pass --sql or --file" in r.output


def test_preview_text_from_file_and_notify(proj, monkeypatch):
    sql = proj / "w.sql"
    sql.write_text("DELETE FROM {{target}} WHERE order_id <= 50")
    monkeypatch.setattr(Bricksentry, "notify", lambda self, a, pr=None, force=False: ["teams: sent"])
    r = run("preview", "sales.orders", "--file", str(sql), "--fail-on", "block")
    assert r.exit_code == 0, r.output
    assert "notify teams: sent\nNEEDS_HUMAN" in r.output and "row-loss" in r.output
    r = run("preview", "sales.orders", "--file", str(sql), "--fail-on", "needs_human", "--no-notify")
    assert r.exit_code == 1


def test_preview_refused_statement_exits_2(proj):
    r = run("preview", "sales.orders", "--sql", "DROP TABLE sales.orders")
    assert r.exit_code == 2 and "Refused" in r.output


def test_preview_config_error_exits_2(proj):
    (proj / "bricksentry.yml").write_text(
        (proj / "bricksentry.yml").read_text().replace("{keys: [order_id], ", "{"))
    r = run("preview", "sales.orders", "--sql", "UPDATE {{target}} SET status = 'x'")
    assert r.exit_code == 2 and "key" in r.output.lower()


# --- check-last-change ---------------------------------------------------------------------


def test_check_last_change_needs_history(proj):
    r = run("check-last-change", "sales.orders")
    assert r.exit_code == 2 and "history" in r.output


def test_check_last_change_version_and_since_together(proj):
    r = run("check-last-change", "sales.orders", "--version", "3", "--since", "2026-01-01")
    assert r.exit_code == 2 and "not both" in r.output


def test_check_last_change_no_change(proj, monkeypatch):
    from bricksentry.history import NoChangeError

    def none(self, *a, **k):
        raise NoChangeError("no data change since then")

    monkeypatch.setattr(Bricksentry, "check_change", none)
    assert run("check-last-change", "sales.orders").exit_code == 2
    r = run("check-last-change", "sales.orders", "--allow-no-change")
    assert r.exit_code == 0 and "no data change" in r.output


@pytest.fixture
def checked(proj, monkeypatch):
    """check_change answers with a real assessment of the duplicate-key candidate."""
    def fake(self, table, **kw):
        a = self.assess([table], candidates={table: "sales_ci.orders"})
        a.tables[0].rollback_warning = "a later write would be undone too"
        return a, NS(to_dict=lambda: {"from_version": 4, "to_version": 5})

    monkeypatch.setattr(Bricksentry, "check_change", fake)
    monkeypatch.setattr(Bricksentry, "notify", lambda self, a, pr=None, force=False: ["slack: sent"])
    return proj


def test_check_last_change_text(checked):
    out = checked / "c.md"
    r = run("check-last-change", "sales.orders", "-o", str(out))
    assert r.exit_code == 1, r.output
    assert "BLOCK" in r.output and "Warning before you undo" in r.output and "Undo:" in r.output
    assert "notify slack: sent" in r.output and "Notify: finance" in r.output
    assert out.read_text()


def test_check_last_change_json_and_markdown(checked):
    r = run("check-last-change", "sales.orders", "--format", "json", "--no-notify", "--fail-on", "block")
    assert r.exit_code == 1 and body(r.output)["change"] == {"from_version": 4, "to_version": 5}
    r = run("check-last-change", "sales.orders", "--format", "markdown", "--no-notify")
    assert "duplicate" in r.output.lower()


# --- init / policies / demo / test-alert ---------------------------------------------------


def test_init_writes_and_skips(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    r = run("init")
    assert "wrote bricksentry.yml" in r.output and "wrote policy.yml" in r.output
    r = run("init")
    assert "skip bricksentry.yml" in r.output
    r = run("init", "--policy", "nope")
    assert r.exit_code == 2 and "unknown template" in r.output


def test_init_with_a_template(tmp_path, monkeypatch):
    from bricksentry.policy_templates import TEMPLATES

    monkeypatch.chdir(tmp_path)
    name = next(n for n in TEMPLATES if n != "default")
    r = run("init", "--policy", name, "--force")
    assert r.exit_code == 0 and "rules" in (tmp_path / "policy.yml").read_text()


def test_policies_list_and_show():
    r = run("policies")
    assert r.exit_code == 0 and "builtin:<name>" in r.output
    r = run("policies", "default")
    assert r.exit_code == 0 and "rules" in r.output
    r = run("policies", "nope")
    assert r.exit_code == 2 and "unknown template" in r.output


def test_demo_reports_a_missing_engine(monkeypatch):
    def missing(path=None):
        raise ImportError("the demo needs bricksentry[duckdb]")

    monkeypatch.setattr("bricksentry.demo.run_demo", missing)
    r = run("demo")
    assert r.exit_code == 1 and "bricksentry[duckdb]" in r.output


def test_test_alert_bad_notify_settings(proj):
    with open(proj / "bricksentry.yml", "a") as f:
        f.write("notify: {on: sometimes}\n")
    r = run("test-alert")
    assert r.exit_code == 2


# --- cleanup -------------------------------------------------------------------------------


def _leftovers(proj, *names):
    con = duckdb.connect(str(proj / "t.duckdb"))
    for n in names:
        con.execute(f"CREATE TABLE sandbox.{n} AS SELECT 1 AS x")
    con.close()


def test_cleanup_nothing_to_drop(proj):
    r = run("cleanup")
    assert r.exit_code == 0 and "No leftover bricksentry clones" in r.output


def test_cleanup_keeps_clones_of_unknown_age(proj):
    _leftovers(proj, "orders__preview_0123abcd")
    r = run("cleanup")
    assert "Keeping 1 recent clone" in r.output and "No leftover" in r.output


def test_cleanup_without_yes_drops_nothing_when_not_interactive(proj):
    _leftovers(proj, "orders__preview_0123abcd", "mine")
    r = run("cleanup", "--older-than-hours", "0")
    assert "Nothing dropped. Re-run with --yes" in r.output and "mine" not in r.output


def test_cleanup_asks_and_drops(proj, monkeypatch):
    _leftovers(proj, "orders__preview_0123abcd", "bs_check_orders_v3_89abcdef")
    monkeypatch.setattr(cli, "sys", NS(stdin=NS(isatty=lambda: True), exit=sys.exit))
    monkeypatch.setattr(click, "confirm", lambda *a, **k: False)
    r = run("cleanup", "--older-than-hours", "0")
    assert "Nothing dropped." in r.output
    monkeypatch.setattr(click, "confirm", lambda *a, **k: True)
    r = run("cleanup", "--older-than-hours", "0")
    assert r.exit_code == 0 and r.output.count("  dropped ") == 2
    assert "No leftover" in run("cleanup", "--older-than-hours", "0").output


def test_cleanup_reports_a_failed_drop(proj, monkeypatch):
    _leftovers(proj, "orders__preview_0123abcd")

    def fail(self, table):
        raise RuntimeError("permission denied\nmore")

    monkeypatch.setattr("bricksentry.backends.duckdb_backend.DuckDBBackend.drop", fail)
    r = run("cleanup", "--older-than-hours", "0", "--yes")
    assert r.exit_code == 2 and "could not drop sandbox.orders__preview_0123abcd: permission denied" in r.output


# --- hook and entry points -----------------------------------------------------------------


def test_hook_pre_tool_use_reads_stdin(proj):
    call = {"tool_name": "Bash", "tool_input": {"command": "ls"}}
    r = run("hook", "pre-tool-use", input=json.dumps(call))
    assert r.exit_code == 0


def test_entry_turns_errors_into_exit_2(monkeypatch, capsys):
    @click.command()
    @click.option("--mode")
    def cmd(mode):
        if mode == "click":
            raise click.ClickException("bad flag")
        if mode == "abort":
            raise click.exceptions.Abort()
        if mode == "boom":
            raise RuntimeError("kaboom")
        raise SystemExit(1)

    for mode, code in (("click", 2), ("abort", 2), ("boom", 2), ("sys", 1)):
        monkeypatch.setattr("sys.argv", ["bricksentry", "--mode", mode])
        with pytest.raises(SystemExit) as e:
            cli._run(cmd)
        assert e.value.code == code, mode
    assert "bricksentry: error: kaboom" in capsys.readouterr().err


def test_entry_points_run_the_cli(monkeypatch):
    seen = []
    monkeypatch.setattr(cli, "_run", lambda cmd, prog_name=None: seen.append((cmd.name, prog_name)))
    cli.entry()
    cli.mcp_entry()
    assert seen == [("main", None), ("mcp", "bricksentry-mcp")]


def test_emit_plain_text():
    r = CliRunner().invoke(click.command()(lambda: cli._emit("hello", "text")))
    assert r.output == "hello\n"
    r = CliRunner().invoke(click.command()(lambda: cli._emit({"a": 1}, "text")))
    assert json.loads(r.output) == {"a": 1}
