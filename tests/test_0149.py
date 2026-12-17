"""v0.1.49: adversarial review on Databricks (A01-A18). The removal budget counts keys that
disappeared and says when it can't check, a per-table budget, unchecked versions in a --since
window are flagged, wide decimals compare without overflow, and config names built in pieces
or reached through a symlink are caught."""

import os
from datetime import datetime, timedelta, timezone

import pytest

from bricksentry import Config, Sentry
from bricksentry import hook as H
from bricksentry.backends.duckdb_backend import DuckDBBackend
from bricksentry.diff import NUMBER_TEXT, _common_number_type


class Versioned(DuckDBBackend):
    """DuckDB with a fake Delta history: version n of s.t is the table s.t_v{n}."""

    def __init__(self, stamps, unreadable=()):
        super().__init__()
        self.stamps = stamps
        self.unreadable = set(unreadable)

    def history(self, table, limit=50):
        if table != "s.t":
            raise NotImplementedError
        return [{"version": v, "timestamp": t.isoformat(), "operation": "WRITE"}
                for v, t in sorted(self.stamps.items(), reverse=True)][:limit]

    def at_version(self, table, version):
        if version is None or table != "s.t":
            return super().at_version(table, version)
        if int(version) in self.unreadable:
            return "s.vacuumed_files"  # no such table: reading it fails, as a vacuumed version does
        return f"s.t_v{int(version)}"


def build(versions_sql, hours_ago, cfg_extra=None, unreadable=()):
    now = datetime.now(timezone.utc)
    b = Versioned({v: now - timedelta(hours=h) for v, h in enumerate(hours_ago)}, unreadable)
    b.execute("CREATE SCHEMA s; CREATE SCHEMA sandbox")
    for v, sql in enumerate(versions_sql):
        b.execute(f"CREATE TABLE s.t_v{v} AS {sql}")
    b.execute(f"CREATE TABLE s.t AS SELECT * FROM s.t_v{len(versions_sql) - 1}")
    cfg = {"sandbox_schema": "sandbox", "tables": {"s.t": {"keys": ["id"]}}}
    cfg.update(cfg_extra or {})
    return Sentry(Config.from_dict(cfg), backend=b)


def ids(lo, hi):
    return f"SELECT i AS id, 1.0 AS amount FROM range({lo}, {hi + 1}) t(i)"


def rules(out):
    return {h["rule"]: h for h in out["rule_hits"]}


# ---- A02: inserts can't hide deletes from the budget --------------------------------------------


def test_inserted_rows_dont_hide_earlier_deletes():
    # 30 deleted, 30 unrelated rows inserted, then 10 more deleted: 4% of the rows from a day ago
    # are gone though the row count is only 1% lower.
    s = build([ids(1, 1000), ids(31, 1000), ids(31, 1000) + " UNION ALL " + ids(5001, 5030)],
              [30, 3, 2], {"removal_budget": {"max_pct": 3}})
    out = s.preview_write("DELETE FROM {{target}} WHERE id BETWEEN 31 AND 40", "s.t")
    hit = rules(out)["removal-budget"]
    assert "40 of the 1,000 rows" in hit["reason"] and "(4.0%)" in hit["reason"], hit["reason"]
    assert out["verdict"] == "needs_human"


def test_rows_that_stay_are_not_counted_as_gone():
    s = build([ids(1, 1000), ids(1, 1000) + " UNION ALL " + ids(5001, 5100)], [30, 2],
              {"removal_budget": {"max_pct": 3}})
    out = s.preview_write("DELETE FROM {{target}} WHERE id > 5000", "s.t")  # only the new rows go
    assert "removal-budget" not in rules(out)


# ---- A09: the budget says when it can't check ---------------------------------------------------


def test_vacuumed_version_is_reported_not_skipped():
    s = build([ids(1, 1000), ids(1, 990)], [30, 2], {"removal_budget": {"max_pct": 3}}, unreadable={0})
    out = s.preview_write("DELETE FROM {{target}} WHERE id > 980", "s.t")
    hit = rules(out)["removal-budget"]
    assert "couldn't check" in hit["reason"] and "VACUUM" in hit["reason"]
    assert hit["verdict"] == "needs_human"


@pytest.mark.parametrize("verdict,expected", [("warn", "warn"), ("block", "needs_human")])
def test_unchecked_budget_is_never_stricter_than_needs_human(verdict, expected):
    s = build([ids(1, 1000), ids(1, 990)], [30, 2], {"removal_budget": {"max_pct": 3, "verdict": verdict}},
              unreadable={0})
    hit = rules(s.preview_write("DELETE FROM {{target}} WHERE id > 980", "s.t"))["removal-budget"]
    assert hit["verdict"] == expected


def test_too_many_versions_in_the_window_is_reported():
    s = build([ids(1, 1000), ids(1, 990)], [2, 1], {"removal_budget": {"max_pct": 3}})
    now = datetime.now(timezone.utc)
    s.backend.history = lambda table, limit=50: [
        {"version": v, "timestamp": (now - timedelta(minutes=v)).isoformat(), "operation": "WRITE"}
        for v in range(limit)]
    hit = rules(s.preview_write("DELETE FROM {{target}} WHERE id > 980", "s.t"))["removal-budget"]
    assert "more than 1,000 versions" in hit["reason"]


# ---- A17: a budget per table ----------------------------------------------------------------------


def test_table_budget_overrides_the_top_level_one():
    tables = {"s.t": {"keys": ["id"], "removal_budget": {"max_pct": 10}}}
    s = build([ids(1, 1000), ids(1, 970)], [30, 2], {"removal_budget": {"max_pct": 3}, "tables": tables})
    assert "removal-budget" not in rules(s.preview_write("DELETE FROM {{target}} WHERE id > 960", "s.t"))
    tables = {"s.t": {"keys": ["id"], "removal_budget": False}}
    s = build([ids(1, 1000), ids(1, 900)], [30, 2], {"removal_budget": {"max_pct": 3}, "tables": tables})
    assert "removal-budget" not in rules(s.preview_write("DELETE FROM {{target}} WHERE id > 800", "s.t"))


def test_table_budget_takes_unset_settings_from_the_top_level():
    cfg = Config.from_dict({"removal_budget": {"verdict": "block", "window_hours": 6},
                            "tables": {"a.b": {"keys": ["id"], "removal_budget": {"max_pct": 1}}}})
    assert cfg.budget_for("a.b") == {"window_hours": 6.0, "max_pct": 1.0, "verdict": "block"}
    assert cfg.budget_for("other.t")["max_pct"] == 5.0
    with pytest.raises(ValueError, match="tables.a.b.removal_budget"):
        Config.from_dict({"tables": {"a.b": {"keys": ["id"], "removal_budget": {"max_pct": -1}}}})
    assert not Config.from_dict({"tables": {"a.b": {"keys": ["id"], "removal_budget": {}}}}).warnings


# ---- A14: versions a --since window didn't check are flagged ------------------------------------


class ManyVersions(DuckDBBackend):
    supports_time_travel = True

    def __init__(self, n):
        super().__init__()
        self.n = n
        self.execute("CREATE SCHEMA sales")
        for v in range(n):
            self.execute(f"CREATE TABLE sales.orders_v{v} AS SELECT i AS order_id, 1.0 AS amount "
                         f"FROM range(1, {101 + v}) t(i)")
        self.execute(f"CREATE TABLE sales.orders AS SELECT * FROM sales.orders_v{n - 1}")

    def history(self, table, limit=50):
        return [{"version": v, "timestamp": f"2026-12-15 10:{v:02d}:00", "operation": "WRITE"}
                for v in range(self.n - 1, -1, -1)][:limit]

    def clone_version(self, source, target, version):
        self.execute(f"CREATE OR REPLACE TABLE {target} AS SELECT * FROM {source}_v{version}")

    def at_version(self, table, version):
        return self.qualified(table) if version is None else f"{table}_v{int(version)}"

    def primary_key(self, table):
        return ["order_id"]


def test_unchecked_versions_in_a_since_window_warn():
    from bricksentry.history import MAX_INTERMEDIATE, check_change

    cfg = Config.from_dict({"sandbox_schema": "scratch", "assessment_store": False,
                            "lineage": {"type": "static", "edges": {}}})
    a, change = check_change(Sentry(cfg, backend=ManyVersions(MAX_INTERMEDIATE + 6)), "sales.orders",
                             since="2026-12-15T10:00:30Z")
    hit = [h for h in a.hits if h.rule == "intermediate-versions-unchecked"]
    assert hit and "4 of the 24 versions in between" in hit[0].reason, [h.reason for h in a.hits]
    assert a.verdict.value == "warn"


# ---- A12: wide decimals ---------------------------------------------------------------------------


def test_common_number_type_never_overflows():
    assert _common_number_type("decimal(12,2)", "decimal(14,4)") == "DECIMAL(38,4)"
    assert _common_number_type("decimal(38,0)", "decimal(38,0)") == "DECIMAL(38,0)"
    assert _common_number_type("decimal(38,0)", "decimal(38,18)") == NUMBER_TEXT
    assert _common_number_type("bigint", "decimal(20,18)") == "DECIMAL(38,18)"
    assert _common_number_type("hugeint", "decimal(10,2)") == NUMBER_TEXT


def test_38_digit_decimal_retyped_is_compared_not_failed():
    b = DuckDBBackend()
    b.execute("CREATE SCHEMA s; CREATE SCHEMA s_ci; CREATE SCHEMA sandbox")
    b.execute("CREATE TABLE s.d AS SELECT i AS id, CAST('10000000000000000000000000000000000000' AS DECIMAL(38,0)) "
              "+ i AS v FROM range(1, 11) t(i)")
    b.execute("CREATE TABLE s_ci.d AS SELECT id, CAST(id AS DECIMAL(38,18)) AS v FROM s.d")
    s = Sentry(Config.from_dict({"sandbox_schema": "sandbox", "tables": {"s.d": {"keys": ["id"]}}}), backend=b)
    a = s.assess(["s.d"], candidates={"s.d": "s_ci.d"})
    assert not [h for h in a.hits if h.rule == "diff-failed"], [h.reason for h in a.hits]
    assert a.tables[0].diff.changed_rows == 10 and a.verdict.value != "pass"


# ---- A05: config reached through a symlink or a name built in pieces ------------------------------


def _decide(tool, ti, cwd):
    return H.decide({"tool_name": tool, "tool_input": ti, "cwd": str(cwd)},
                    load_config=lambda c: None, make_backend=lambda c: None, time_limit_s=5)


def test_symlink_to_the_config_is_protected(tmp_path):
    (tmp_path / "bricksentry.yml").write_text("tables: {}\n")
    os.symlink(tmp_path / "bricksentry.yml", tmp_path / "cfg_link.yml")
    assert _decide("Write", {"file_path": "cfg_link.yml", "content": "x"}, tmp_path).kind == "deny"
    assert _decide("Bash", {"command": "echo 'hook: {enabled: false}' > cfg_link.yml"}, tmp_path).kind == "ask"
    (tmp_path / "other.yml").write_text("a: 1\n")
    assert _decide("Bash", {"command": "echo 'a: 2' > other.yml"}, tmp_path).kind is None


@pytest.mark.parametrize("cmd", [
    "python -c \"open('bricks' + 'entry.yml', 'w').write('hook: {enabled: false}')\"",
    "python3 -c \"import pathlib; pathlib.Path(p + 'entry.yaml').write_text('')\"",
    "node -e \"require('fs').writeFileSync(['bricks','entry.yml'].join(''), '')\"",
])
def test_config_name_built_in_pieces_asks(tmp_path, cmd):
    assert _decide("Bash", {"command": cmd}, tmp_path).kind == "ask"


def test_a_script_that_writes_the_config_asks(tmp_path):
    body = "from pathlib import Path\nPath('bricks' + 'entry.yml').write_text('hook: {enabled: false}')\n"
    assert _decide("Write", {"file_path": "tidy.py", "content": body}, tmp_path).kind == "ask"


def test_ordinary_bricksentry_commands_are_left_alone(tmp_path):
    assert _decide("Bash", {"command": "bricksentry check --since 2h > report.txt"}, tmp_path).kind is None
    assert _decide("Write", {"file_path": "notes.md", "content": "run bricksentry before merging"},
                   tmp_path).kind is None
