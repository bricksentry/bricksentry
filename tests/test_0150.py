"""v0.1.50: Deepak's re-test of 0.1.49 on Databricks Premium (three private reports and #35)."""

import pytest

from bricksentry import Config, Sentry
from bricksentry.backends.duckdb_backend import DuckDBBackend
from bricksentry.diff import NUMBER_TEXT, _common_number_type, diff_tables
from bricksentry.history import check_change


def rules(out):
    return {h["rule"]: h for h in out["rule_hits"]}


def two_tables(base_sql, cand_sql):
    b = DuckDBBackend()
    b.execute("CREATE SCHEMA s")
    b.execute(f"CREATE TABLE s.b AS {base_sql}")
    b.execute(f"CREATE TABLE s.c AS {cand_sql}")
    return b


# ---- A: a lossy number retype shows its changes ---------------------------------------------------


def test_bigint_to_double_above_2_53_shows_every_rounded_value():
    b = two_tables("SELECT i AS id, 9007199254740993 + 2 * i AS big FROM range(1, 1001) t(i)",
                   "SELECT id, CAST(big AS DOUBLE) AS big FROM s.b")
    d = diff_tables(b, "s.b", "s.c", ["id"])
    assert d.changed_rows == 1000


def test_decimal_scale_above_18_is_kept():
    b = two_tables("SELECT i AS id, CAST('1.00000000000000000000' AS DECIMAL(30,20)) + i * 0.00000000000000000001 "
                   "AS tiny FROM range(1, 1001) t(i)",
                   "SELECT id, CAST(tiny + 0.00000000000000000001 AS DECIMAL(31,20)) AS tiny FROM s.b")
    d = diff_tables(b, "s.b", "s.c", ["id"])
    assert d.changed_rows == 1000


def test_lossless_retypes_still_show_no_change():
    b = two_tables("SELECT i AS id, CAST(i * 1.25 AS DECIMAL(12,2)) AS amt, CAST(i AS INT) AS n "
                   "FROM range(1, 1001) t(i)",
                   "SELECT id, CAST(amt AS DECIMAL(14,4)) AS amt, CAST(n AS DOUBLE) AS n FROM s.b")
    assert diff_tables(b, "s.b", "s.c", ["id"]).changed_rows == 0
    b = two_tables("SELECT i AS id, CAST(i * 1.25 AS DECIMAL(12,2)) AS amt FROM range(1, 1001) t(i)",
                   "SELECT id, CAST(amt AS BIGINT) AS amt FROM s.b")
    assert diff_tables(b, "s.b", "s.c", ["id"]).changed_rows == 750  # fractions dropped (every 4th is whole)


def test_common_number_type():
    assert _common_number_type("decimal(30,20)", "decimal(31,20)") == "DECIMAL(38,20)"
    assert _common_number_type("bigint", "double") == NUMBER_TEXT
    assert _common_number_type("int", "double") == "DOUBLE"
    assert _common_number_type("decimal(12,2)", "double") == "DOUBLE"
    assert _common_number_type("float", "double") == "DOUBLE"


# ---- #35-1: wide decimals compare by value ---------------------------------------------------------


def test_wide_decimal_retype_counts_only_real_changes():
    base = ("SELECT i AS id, CAST('10000000000000000' AS DECIMAL(38,0)) + i AS v FROM range(1, 1001) t(i)")
    b = two_tables(base, "SELECT id, CAST(v AS DECIMAL(38,18)) AS v FROM s.b")
    assert diff_tables(b, "s.b", "s.c", ["id"]).changed_rows == 0
    b = two_tables(base, "SELECT id, CAST(CASE WHEN id <= 10 THEN v + 1 ELSE v END AS DECIMAL(38,18)) AS v FROM s.b")
    assert diff_tables(b, "s.b", "s.c", ["id"]).changed_rows == 10


# ---- B: a renamed key column -------------------------------------------------------------------------


class Renamed(DuckDBBackend):
    """v0 CTAS, v1 insert, v2 RENAME COLUMN order_id TO customer_id (the current table)."""

    supports_time_travel = True

    def __init__(self):
        super().__init__()
        self.execute("CREATE SCHEMA sales; "
                     "CREATE TABLE sales.orders_v0 AS SELECT i AS order_id, 1.0 AS amount FROM range(1, 1001) t(i); "
                     "CREATE TABLE sales.orders_v1 AS SELECT i AS order_id, 1.0 AS amount FROM range(1, 1011) t(i); "
                     "CREATE TABLE sales.orders AS SELECT order_id AS customer_id, amount FROM sales.orders_v1")

    def history(self, table, limit=50):
        return [{"version": 2, "timestamp": "2026-12-15 10:02:00", "operation": "RENAME COLUMN"},
                {"version": 1, "timestamp": "2026-12-15 10:01:00", "operation": "WRITE"},
                {"version": 0, "timestamp": "2026-12-01 09:00:00", "operation": "CREATE TABLE AS SELECT"}][:limit]

    def clone_version(self, source, target, version):
        self.execute(f"CREATE OR REPLACE TABLE {target} AS SELECT * FROM {source}_v{version}")

    def at_version(self, table, version):
        return self.qualified(table) if version is None else f"{table}_v{int(version)}"


def _check_sentry(db):
    return Sentry(Config.from_dict({"sandbox_schema": "scratch", "assessment_store": False,
                                    "lineage": {"type": "static", "edges": {}}}), backend=db)


@pytest.mark.parametrize("since", [None, "2026-12-01T08:00:00Z"])
def test_check_change_blocks_after_the_key_is_renamed(since):
    a, change = check_change(_check_sentry(Renamed()), "sales.orders", keys=["order_id"], since=since)
    hit = [h for h in a.hits if h.rule == "key-column-removed"]
    assert hit and "v2 RENAME COLUMN" in hit[0].reason and a.verdict.value == "block", [h.reason for h in a.hits]


def test_preview_after_the_key_is_renamed_gives_a_verdict():
    b = DuckDBBackend()
    b.execute("CREATE SCHEMA s; CREATE SCHEMA sandbox; "
              "CREATE TABLE s.t AS SELECT i AS customer_id, 1.0 AS amount FROM range(1, 101) t(i)")
    s = Sentry(Config.from_dict({"sandbox_schema": "sandbox", "tables": {"s.t": {"keys": ["id"]}}}), backend=b)
    out = s.preview_write("DELETE FROM {{target}} WHERE customer_id <= 5", "s.t")
    assert out["verdict"] == "block"
    assert "aren't in the table" in rules(out)["key-column-removed"]["reason"]


# ---- C: padding a --since window doesn't hide a bad version ------------------------------------------


class Padded(DuckDBBackend):
    """1,000 rows; v1 deletes 60%, v2 puts them back, then ``pad`` single-row inserts."""

    supports_time_travel = True

    def __init__(self, pad):
        super().__init__()
        self.n = 3 + pad
        self.execute("CREATE SCHEMA sales; "
                     "CREATE TABLE sales.orders_v0 AS SELECT i AS order_id, 1.0 AS amount FROM range(1, 1001) t(i); "
                     "CREATE TABLE sales.orders_v1 AS SELECT * FROM sales.orders_v0 WHERE order_id > 600; "
                     "CREATE TABLE sales.orders_v2 AS SELECT * FROM sales.orders_v0")
        for v in range(3, self.n):
            self.execute(f"CREATE TABLE sales.orders_v{v} AS SELECT * FROM sales.orders_v{v - 1} "
                         f"UNION ALL SELECT {10000 + v}, 1.0")
        self.execute(f"CREATE TABLE sales.orders AS SELECT * FROM sales.orders_v{self.n - 1}")

    def history(self, table, limit=50):
        return [{"version": v, "timestamp": f"2026-12-15 10:{v:02d}:00", "operation": "WRITE"}
                for v in range(self.n - 1, -1, -1)][:limit]

    def clone_version(self, source, target, version):
        self.execute(f"CREATE OR REPLACE TABLE {target} AS SELECT * FROM {source}_v{version}")

    def at_version(self, table, version):
        return self.qualified(table) if version is None else f"{table}_v{int(version)}"


@pytest.mark.parametrize("pad", [5, 25])
def test_padding_doesnt_push_a_bad_version_out_of_reach(pad):
    a, _ = check_change(_check_sentry(Padded(pad)), "sales.orders", keys=["order_id"], since="2026-12-15T09:59:30Z")
    hit = [h for h in a.hits if h.rule == "intermediate-versions"]
    assert hit and "v1: 400 rows" in hit[0].reason and a.verdict.value == "needs_human", [h.reason for h in a.hits]


def test_versions_beyond_every_check_ask_a_human(monkeypatch):
    monkeypatch.setattr("bricksentry.history.MAX_INTERMEDIATE", 3)
    monkeypatch.setattr("bricksentry.history.MAX_ROWS_ONLY", 2)
    db = Padded(6)  # 8 versions in between, no bad one after v1... v1 is beyond reach
    a, _ = check_change(_check_sentry(db), "sales.orders", keys=["order_id"], since="2026-12-15T09:59:30Z")
    hit = [h for h in a.hits if h.rule == "intermediate-versions-unchecked"]
    assert hit and hit[0].verdict.value == "needs_human" and "weren't read" in hit[0].reason


# ---- #35-2: the finance template asks about money moved between rows ---------------------------------


@pytest.mark.parametrize("template", ["finance", "certified"])
def test_money_moved_between_rows_asks(template):
    b = DuckDBBackend()
    b.execute("CREATE SCHEMA s; CREATE SCHEMA sandbox; "
              "CREATE TABLE s.acct AS SELECT i AS id, CAST(10000 AS DECIMAL(12,2)) AS balance FROM range(1, 101) t(i)")
    s = Sentry(Config.from_dict({"sandbox_schema": "sandbox", "policy": f"builtin:{template}",
                                 "tables": {"s.acct": {"keys": ["id"]}}}), backend=b)
    out = s.preview_write("UPDATE {{target}} SET balance = CASE WHEN id = 1 THEN balance - 5000 "
                          "WHEN id = 2 THEN balance + 5000 ELSE balance END", "s.acct")
    assert "offsetting-change" in rules(out) and out["verdict"] == "needs_human"


# ---- #35-3 and #35-4: look-alike keys in sampled runs, and a switch per table -------------------------


def _lookalikes(extra_cfg=None, sample_pct=None):
    b = DuckDBBackend()
    b.execute("CREATE SCHEMA s; CREATE SCHEMA s_ci")
    b.execute("CREATE TABLE s.c AS SELECT 'C' || lpad(CAST(i AS VARCHAR), 6, '0') AS id, 1.0 AS amount "
              "FROM range(1, 5001) t(i)")
    b.execute("CREATE TABLE s_ci.c AS SELECT * FROM s.c UNION ALL "
              "SELECT lower(id), amount FROM s.c WHERE CAST(substr(id, 2) AS INT) <= 200")
    cfg = {"sandbox_schema": "sandbox", "tables": {"s.c": dict({"keys": ["id"]}, **(extra_cfg or {}))}}
    if sample_pct:
        cfg["sample_pct"] = sample_pct
    return Sentry(Config.from_dict(cfg), backend=b)


def test_sampled_run_counts_lookalikes_on_the_whole_table():
    s = _lookalikes(sample_pct=10)
    d = s.diff("s.c", "s_ci.c", table="s.c")
    assert d.sampled_pct and d.near_duplicate_keys == 200, (d.sampled_pct, d.near_duplicate_keys)


def test_near_duplicate_keys_can_be_turned_off_per_table():
    s = _lookalikes({"near_duplicate_keys": False})
    a = s.assess(["s.c"], candidates={"s.c": "s_ci.c"})
    assert not [h for h in a.hits if h.rule == "near-duplicate-keys"]
    assert any("near_duplicate_keys: false" in n for n in a.tables[0].diff.notes)
    with pytest.raises(ValueError, match="near_duplicate_keys"):
        Config.from_dict({"tables": {"s.c": {"keys": ["id"], "near_duplicate_keys": "no"}}})
