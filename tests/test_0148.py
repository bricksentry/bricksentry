"""v0.1.48: a removal budget across writes, and a removed key column blocks."""

from datetime import datetime, timedelta, timezone

import pytest

from bricksentry import Config, Sentry
from bricksentry.backends.duckdb_backend import DuckDBBackend


class Versioned(DuckDBBackend):
    """DuckDB with a fake Delta history: version n of s.t is the table s.t_v{n}."""

    def __init__(self, stamps):
        super().__init__()
        self.stamps = stamps  # version -> datetime

    def history(self, table, limit=50):
        if table != "s.t":
            raise NotImplementedError
        return [{"version": v, "timestamp": t.isoformat(), "operation": "DELETE"}
                for v, t in sorted(self.stamps.items(), reverse=True)][:limit]

    def at_version(self, table, version):
        if version is None or table != "s.t":
            return super().at_version(table, version)
        return f"s.t_v{int(version)}"


def build(rows_by_version, hours_ago, budget=None):
    """Versions 0..n of s.t with the given row counts, committed ``hours_ago`` hours ago."""
    now = datetime.now(timezone.utc)
    b = Versioned({v: now - timedelta(hours=h) for v, h in enumerate(hours_ago)})
    b.execute("CREATE SCHEMA s; CREATE SCHEMA sandbox")
    for v, n in enumerate(rows_by_version):
        b.execute(f"CREATE TABLE s.t_v{v} AS SELECT i AS id, i * 1.0 AS amount FROM range(1, {n + 1}) t(i)")
    b.execute(f"CREATE TABLE s.t AS SELECT * FROM s.t_v{len(rows_by_version) - 1}")
    cfg = {"sandbox_schema": "sandbox", "tables": {"s.t": {"keys": ["id"]}}}
    if budget is not None:
        cfg["removal_budget"] = budget
    return Sentry(Config.from_dict(cfg), backend=b)


def rules(out):
    return {h["rule"]: h for h in out["rule_hits"]}


# ---- removal budget --------------------------------------------------------------------------


def test_small_deletes_add_up():
    # 1,000 rows a day ago, then three 1% deletes today; a fourth 1% delete passes alone but the
    # table would be 4% smaller than at the start of the window... with a 3% budget that's too much.
    s = build([1000, 990, 980, 970], [30, 3, 2, 1], budget={"max_pct": 3})
    out = s.preview_write("DELETE FROM {{target}} WHERE id > 960", "s.t")
    hit = rules(out)["removal-budget"]
    assert hit["verdict"] == "needs_human" and "4.0% fewer rows" in hit["reason"] and "1,000" in hit["reason"]
    assert out["verdict"] == "needs_human"


def test_default_budget_is_5_pct_in_24_hours():
    s = build([1000, 990, 980, 970, 960, 950], [30, 5, 4, 3, 2, 1])
    out = s.preview_write("DELETE FROM {{target}} WHERE id > 945", "s.t")  # 5.5% below 24 h ago
    assert "removal-budget" in rules(out)
    s = build([1000, 990, 980], [30, 2, 1])
    out = s.preview_write("DELETE FROM {{target}} WHERE id > 975", "s.t")  # 2.5%: within the budget
    assert "removal-budget" not in rules(out)


def test_older_deletes_outside_the_window_dont_count():
    s = build([1000, 900, 890], [72, 48, 1], budget={"max_pct": 3})
    out = s.preview_write("DELETE FROM {{target}} WHERE id > 885", "s.t")  # 0.6% below the window start
    assert "removal-budget" not in rules(out)


def test_inserts_in_the_window_offset_deletes():
    s = build([1000, 1100, 1050], [30, 2, 1], budget={"max_pct": 3})
    out = s.preview_write("DELETE FROM {{target}} WHERE id > 1040", "s.t")
    assert "removal-budget" not in rules(out)


def test_a_write_that_removes_nothing_is_not_checked():
    s = build([1000, 970], [30, 1], budget={"max_pct": 1})
    out = s.preview_write("UPDATE {{target}} SET amount = 0 WHERE id = 1", "s.t")
    assert "removal-budget" not in rules(out)


def test_budget_settings():
    s = build([1000, 970, 960], [30, 2, 1], budget={"max_pct": 2, "verdict": "block", "window_hours": 48})
    out = s.preview_write("DELETE FROM {{target}} WHERE id > 955", "s.t")
    assert rules(out)["removal-budget"]["verdict"] == "block" and out["verdict"] == "block"
    s = build([1000, 970, 960], [30, 2, 1], budget=False)
    assert "removal-budget" not in rules(s.preview_write("DELETE FROM {{target}} WHERE id > 955", "s.t"))
    with pytest.raises(ValueError, match="unknown key"):
        Config.from_dict({"removal_budget": {"max": 3}})
    with pytest.raises(ValueError, match="verdict"):
        Config.from_dict({"removal_budget": {"verdict": "pass"}})


def test_no_history_means_no_budget_check(sentry):
    out = sentry.preview_write("DELETE FROM {{target}} WHERE order_id <= 30", "sales.orders")
    assert "removal-budget" not in rules(out)


# ---- a removed key column blocks -----------------------------------------------------------------


def test_removing_the_key_column_blocks(sentry):
    out = sentry.preview_write("CREATE OR REPLACE TABLE {{target}} AS SELECT region, amount, status FROM {{target}}",
                               "sales.orders")
    assert out["verdict"] == "block"
    hit = rules(out)["key-column-removed"]
    assert "order_id" in hit["reason"] and "diff-failed" not in rules(out)


def test_removed_key_in_ci_blocks(sentry, backend):
    backend.execute("CREATE TABLE sales_ci.orders AS SELECT region, amount, status FROM sales.orders")
    a = sentry.assess(["sales.orders"], candidates={"sales.orders": "sales_ci.orders"})
    assert a.verdict.value == "block" and any(h.rule == "key-column-removed" for h in a.hits)


def test_the_hook_sees_the_block(sentry):
    from bricksentry import hook as H
    from bricksentry import ledger

    sql = "CREATE OR REPLACE TABLE sales.orders AS SELECT region, amount, status FROM sales.orders"
    sentry.preview_write(sql, "sales.orders")
    e = ledger.find(ledger.fingerprint(sql, "sales.orders", "duckdb"), "sales.orders", 600)
    assert e["verdict"] == "block" and "key-column-removed" in e["rules"]
    d = H.decide({"tool_name": "mcp__databricks__execute_sql", "tool_input": {"statement": sql}, "cwd": "/tmp"},
                 load_config=lambda c: sentry.config, make_backend=lambda c: sentry.backend, time_limit_s=5)
    assert d.kind == "deny"


def test_maintenance_commits_are_not_counted_as_writes():
    # On Databricks an OPTIMIZE (auto-compaction) can land between deletes; it removes no rows.
    s = build([1000, 990, 990, 980, 970], [30, 4, 3, 2, 1], budget={"max_pct": 3})
    s.backend.history = lambda table, limit=50: [
        {"version": v, "timestamp": t.isoformat(), "operation": "OPTIMIZE" if v == 2 else "DELETE"}
        for v, t in sorted(s.backend.stamps.items(), reverse=True)][:limit]
    hit = rules(s.preview_write("DELETE FROM {{target}} WHERE id > 960", "s.t"))["removal-budget"]
    assert "over 3 earlier write(s)" in hit["reason"], hit["reason"]
