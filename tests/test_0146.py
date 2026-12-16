"""v0.1.46: Deepak's follow-up notes on 0.1.45."""

import pytest

from bricksentry import Config, Sentry
from bricksentry import diff as D
from bricksentry.backends.duckdb_backend import DuckDBBackend
from bricksentry.history import check_change
from bricksentry.preview import PreviewGuardError, rewrite_for_preview


def ident(p):
    return p


# --- sampled diffs report whole-table duplicate and NULL-key counts ----------------------

def test_sampled_duplicate_count_is_the_whole_tables(backend, monkeypatch):
    monkeypatch.setattr(D, "_new_sample_salt", lambda: 12345)  # a salted sample, as in production
    backend.execute("CREATE TABLE sales_ci.orders AS SELECT * FROM sales.orders "
                    "UNION ALL SELECT * FROM sales.orders WHERE order_id <= 200")
    d = D.diff_tables(backend, "sales.orders", "sales_ci.orders", ["order_id"], sample_pct=10)
    assert d.sampled_pct == 10  # the sample saw some of the copies, so it stands
    assert d.duplicate_keys_candidate == 200 and d.duplicate_keys_base == 0
    assert any("whole table, not the sample" in n for n in d.notes)


def test_sampled_null_key_count_is_the_whole_tables(backend, monkeypatch):
    monkeypatch.setattr(D, "_new_sample_salt", lambda: 777)
    backend.execute("CREATE TABLE sales_ci.orders AS SELECT CASE WHEN order_id <= 300 THEN NULL ELSE order_id END "
                    "AS order_id, region, amount, status FROM sales.orders")
    d = D.diff_tables(backend, "sales.orders", "sales_ci.orders", ["order_id"], sample_pct=50)
    assert d.null_keys_candidate == 300


# --- previewing a rollback from the target's own history ----------------------------------

@pytest.mark.parametrize("sql", [
    "INSERT OVERWRITE {{target}} SELECT * FROM sales.orders VERSION AS OF 0",
    "INSERT OVERWRITE {{target}} SELECT * FROM {{target}} VERSION AS OF 0",
    "INSERT OVERWRITE sales.orders SELECT * FROM sales.orders VERSION AS OF 0",
    "insert overwrite sales.orders select * from `sales`.`orders` timestamp as of '2026-12-01'",
    "MERGE INTO {{target}} t USING (SELECT * FROM sales.orders VERSION AS OF 3) s ON t.order_id = s.order_id "
    "WHEN NOT MATCHED BY SOURCE THEN DELETE",
])
def test_rollback_reads_production_history(sql):
    out = rewrite_for_preview(sql, "sales.orders", "sandbox.clone", ident)
    head = out.split("SELECT")[0].split("select")[0].split("USING")[0]
    assert "sandbox.clone" in head  # the write goes to the clone
    low = out.lower()
    assert "orders version as of" in low.replace("`", "") or "orders timestamp as of" in low.replace("`", "")
    assert "clone version as of" not in low and "clone timestamp as of" not in low


def test_plain_reads_of_production_are_still_refused():
    with pytest.raises(PreviewGuardError):
        rewrite_for_preview("INSERT OVERWRITE {{target}} SELECT * FROM sales.orders", "sales.orders",
                            "sandbox.clone", ident)


def test_write_to_production_history_is_not_a_loophole():
    with pytest.raises(PreviewGuardError):
        rewrite_for_preview("INSERT INTO sales.orders VERSION AS OF 0 SELECT 1", "sales.orders", "sandbox.clone", ident)


# --- check-last-change --since: rows and totals in between -------------------------------

RUN = [
    {"version": 2, "timestamp": "2026-12-15 10:02:00", "operation": "WRITE"},
    {"version": 1, "timestamp": "2026-12-15 10:01:00", "operation": "WRITE"},
    {"version": 0, "timestamp": "2026-12-01 09:00:00", "operation": "CREATE TABLE"},
]


class Delta(DuckDBBackend):
    supports_time_travel = True

    def __init__(self, v1: str, v2: str):
        super().__init__()
        self.execute("CREATE SCHEMA sales; CREATE TABLE sales.orders_v0 AS "
                     "SELECT i AS order_id, i * 1.5 AS amount FROM range(1, 1001) t(i);")
        self.execute(f"CREATE TABLE sales.orders_v1 AS {v1}; CREATE TABLE sales.orders_v2 AS {v2}; "
                     "CREATE TABLE sales.orders AS SELECT * FROM sales.orders_v2;")

    def history(self, table, limit=50):
        return RUN[:limit]

    def clone_version(self, source, target, version):
        self.execute(f"CREATE OR REPLACE TABLE {target} AS SELECT * FROM {source}_v{version}")

    def at_version(self, table, version):
        return self.qualified(table) if version is None else f"{table}_v{int(version)}"

    def primary_key(self, table):
        return ["order_id"]


def _check(v1, v2):
    cfg = Config.from_dict({"sandbox_schema": "scratch", "assessment_store": False,
                            "lineage": {"type": "static", "edges": {}}})
    return check_change(Sentry(cfg, backend=Delta(v1, v2)), "sales.orders", since="2026-12-15T10:00:00Z")[0]


V0 = "SELECT * FROM sales.orders_v0"


def test_rows_deleted_then_put_back():
    a = _check(f"{V0} WHERE order_id > 600", V0)
    hit = [h for h in a.hits if h.rule == "intermediate-versions"]
    assert a.verdict.value == "needs_human" and hit and "400 rows" in hit[0].reason


def test_amounts_zeroed_then_restored():
    a = _check("SELECT order_id, CASE WHEN order_id <= 600 THEN 0 ELSE amount END AS amount FROM sales.orders_v0", V0)
    hit = [h for h in a.hits if h.rule == "intermediate-versions"]
    assert a.verdict.value == "needs_human" and hit and "sum(amount)" in hit[0].reason


def test_steady_growth_is_not_flagged():
    a = _check(f"{V0} UNION ALL SELECT i, 1.0 FROM range(1001, 1011) t(i)",
               f"{V0} UNION ALL SELECT i, 1.0 FROM range(1001, 1021) t(i)")
    assert not [h for h in a.hits if h.rule == "intermediate-versions"]
    assert a.tables[0].diff.added_rows == 20


def test_a_big_load_in_steps_is_not_flagged():
    # Half the rows replaced in v1, the rest in v2: v1 sits between both ends.
    a = _check("SELECT order_id, CASE WHEN order_id <= 500 THEN amount * 2 ELSE amount END AS amount FROM sales.orders_v0",
               "SELECT order_id, amount * 2 AS amount FROM sales.orders_v0")
    assert not [h for h in a.hits if h.rule == "intermediate-versions"]


# --- near-duplicate keys: more look-alikes ------------------------------------------------

@pytest.fixture
def customers(backend):
    backend.execute("CREATE SCHEMA crm")
    backend.execute("CREATE TABLE crm.customers AS SELECT 'C' || lpad(CAST(i AS VARCHAR), 3, '0') AS customer_id, "
                    "'n' AS name FROM range(1, 51) r(i)")
    return backend


def _near(backend, rows):
    backend.execute("CREATE OR REPLACE TABLE crm.customers_ci AS SELECT * FROM crm.customers")
    for v in rows:
        backend.execute("INSERT INTO crm.customers_ci VALUES ('" + v.replace("'", "''") + "', 'x')")
    return D.diff_tables(backend, "crm.customers", "crm.customers_ci", ["customer_id"])


@pytest.mark.parametrize("key", ["C003\t", "Ｃ００４", "C0­07", "\nC008", "C009᠎"])
def test_more_look_alikes_against_existing(customers, key):
    d = _near(customers, [key])
    assert d.near_duplicate_keys == 1, d.near_duplicate_examples


def test_look_alikes_among_new_keys(customers):
    d = _near(customers, ["X1", "x1 ", "Y7", "Y7​", "Z9"])
    assert d.near_duplicate_keys == 4
    assert all(any(k.startswith("also_added_") for k in e) for e in d.near_duplicate_examples)


def test_full_width_among_new_keys(customers):
    d = _near(customers, ["W5", "Ｗ５"])
    assert d.near_duplicate_keys == 2


def test_no_double_count(customers):
    d = _near(customers, ["c001 ", "C001​"])  # both near an existing key and near each other
    assert d.near_duplicate_keys == 2
