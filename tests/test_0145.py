"""v0.1.45: the sample guard can't be switched off by a change inside the sample, and
writes with WITH SCHEMA EVOLUTION are recognised by the preview and the hook."""

import pytest

from bricksentry import Sentry
from bricksentry import diff as D
from bricksentry import hook as H
from bricksentry.diff import diff_tables
from bricksentry.preview import PreviewGuardError, rewrite_for_preview

MCP_SQL = "mcp__databricks__execute_sql"


def _ids(backend, inside: bool, n: int, pct: float = 10) -> list[int]:
    pred = backend.sample_predicate(["order_id"], pct)
    cond = pred if inside else f"NOT ({pred})"
    return [r["order_id"] for r in backend.query(
        f"SELECT order_id FROM sales.orders WHERE {cond} ORDER BY order_id LIMIT {n}")]


def _decoy(backend, pct: float = 10) -> int:
    """A new key (not in sales.orders) that falls inside the unsalted sample."""
    pred = backend.sample_predicate(["order_id"], pct)
    return backend.scalar(f"SELECT MIN(order_id) FROM (SELECT range AS order_id FROM range(1001, 5000)) t WHERE {pred}")


def _csv(ids):
    return ", ".join(map(str, ids))


# --- the sample guard (reported privately by Deepak Jonnadula) -----------------------------

def test_duplicates_outside_sample_are_found_despite_a_decoy_inside(backend):
    out = _ids(backend, inside=False, n=200)
    backend.execute(f"""CREATE TABLE sales_ci.orders AS SELECT * FROM sales.orders
        UNION ALL SELECT * FROM sales.orders WHERE order_id IN ({_csv(out)})
        UNION ALL SELECT {_decoy(backend)}, 'EMEA', 1.0, 'ok'""")
    d = diff_tables(backend, "sales.orders", "sales_ci.orders", ["order_id"], sample_pct=10)
    assert d.sampled_pct is None and "duplicate keys" in d.sample_note
    assert d.duplicate_keys_candidate == 200


def test_duplicates_block_through_sentry(backend, config):
    out = _ids(backend, inside=False, n=200)
    backend.execute(f"""CREATE TABLE sales_ci.orders AS SELECT * FROM sales.orders
        UNION ALL SELECT * FROM sales.orders WHERE order_id IN ({_csv(out)})
        UNION ALL SELECT {_decoy(backend)}, 'EMEA', 1.0, 'ok'""")
    config.sample_pct = 10
    a = Sentry(config, backend=backend).assess(["sales.orders"], candidates={"sales.orders": "sales_ci.orders"})
    assert a.verdict.value == "block"


def test_mass_row_loss_outside_sample_is_found_despite_a_decoy_inside(backend):
    keep = _ids(backend, inside=True, n=1000)
    backend.execute(f"""CREATE TABLE sales_ci.orders AS SELECT * FROM sales.orders WHERE order_id IN ({_csv(keep)})
        UNION ALL SELECT {_decoy(backend)}, 'EMEA', 1.0, 'ok'""")
    d = diff_tables(backend, "sales.orders", "sales_ci.orders", ["order_id"], sample_pct=10)
    assert d.sampled_pct is None and "row-count change" in d.sample_note
    assert d.removed_rows == 1000 - len(keep) and d.added_rows == 1


def test_null_key_outside_sample_is_found_despite_a_decoy_inside(backend):
    out = _ids(backend, inside=False, n=1)
    backend.execute(f"""CREATE TABLE sales_ci.orders AS
        SELECT CASE WHEN order_id = {out[0]} THEN NULL ELSE order_id END AS order_id, region, amount, status
        FROM sales.orders UNION ALL SELECT {_decoy(backend)}, 'EMEA', 1.0, 'ok'""")
    d = diff_tables(backend, "sales.orders", "sales_ci.orders", ["order_id"], sample_pct=10)
    assert d.sampled_pct is None and "NULL keys" in d.sample_note
    assert d.null_keys_candidate == 1


def test_an_even_change_stays_sampled(backend):
    # Every 10th row removed and every row's amount changed: the sample is representative.
    backend.execute("CREATE TABLE sales_ci.orders AS SELECT order_id, region, amount + 1 AS amount, status "
                    "FROM sales.orders WHERE order_id % 10 <> 0")
    d = diff_tables(backend, "sales.orders", "sales_ci.orders", ["order_id"], sample_pct=10)
    assert d.sampled_pct == 10 and d.sample_note is None
    assert any("key sample" in n for n in d.notes)


def test_guard_off_keeps_the_sample(backend):
    keep = _ids(backend, inside=True, n=1000)
    backend.execute(f"CREATE TABLE sales_ci.orders AS SELECT * FROM sales.orders WHERE order_id IN ({_csv(keep)}) "
                    f"UNION ALL SELECT {_decoy(backend)}, 'EMEA', 1.0, 'ok'")
    d = diff_tables(backend, "sales.orders", "sales_ci.orders", ["order_id"], sample_pct=10, sample_guard=False)
    assert d.sampled_pct == 10


def test_sample_is_salted_per_diff(backend, monkeypatch):
    salts = iter([11, 22])
    monkeypatch.setattr(D, "_new_sample_salt", lambda: next(salts))
    backend.execute("CREATE TABLE sales_ci.orders AS SELECT * FROM sales.orders")
    d1 = diff_tables(backend, "sales.orders", "sales_ci.orders", ["order_id"], sample_pct=20)
    d2 = diff_tables(backend, "sales.orders", "sales_ci.orders", ["order_id"], sample_pct=20)
    assert d1.is_identical and d2.is_identical  # both sides still sample the same keys
    s1 = {r["order_id"] for r in backend.query(
        f"SELECT order_id FROM sales.orders WHERE {backend.sample_predicate(['order_id'], 20, salt=11)}")}
    s2 = {r["order_id"] for r in backend.query(
        f"SELECT order_id FROM sales.orders WHERE {backend.sample_predicate(['order_id'], 20, salt=22)}")}
    assert d1.base_rows == len(s1) and d2.base_rows == len(s2) and s1 != s2


def test_production_salt_is_random():
    from bricksentry.backends.databricks_backend import DatabricksBackend

    real = D.__dict__["secrets"]
    vals = {real.randbelow(2**31 - 1) + 1 for _ in range(5)}
    assert len(vals) > 1
    pred = DatabricksBackend.sample_predicate(object.__new__(DatabricksBackend), ["id"], 10, salt=7)
    assert pred.startswith("(abs(xxhash64(7, ")


# --- WITH SCHEMA EVOLUTION (issue #19) -------------------------------------------------------

EVOLVE = [
    "MERGE WITH SCHEMA EVOLUTION INTO sales.orders t USING src s ON t.order_id = s.order_id "
    "WHEN MATCHED THEN UPDATE SET *",
    "INSERT WITH SCHEMA EVOLUTION INTO sales.orders SELECT * FROM src",
    "insert with schema evolution overwrite table sales.orders SELECT * FROM src",
]


@pytest.mark.parametrize("sql", EVOLVE)
def test_preview_accepts_schema_evolution(sql):
    out = rewrite_for_preview(sql, "sales.orders", "sandbox.clone", lambda p: p)
    assert "sandbox.clone" in out and "sales.orders" not in out


def test_preview_still_refuses_other_statements():
    with pytest.raises(PreviewGuardError):
        rewrite_for_preview("SELECT * FROM sales.orders", "sales.orders", "sandbox.clone", lambda p: p)


@pytest.fixture
def run(config, backend):
    def _run(sql):
        e = {"tool_name": MCP_SQL, "tool_input": {"statement": sql}, "cwd": "/tmp"}
        return H.decide(e, load_config=lambda cwd: config, make_backend=lambda _c: backend, time_limit_s=10)
    return _run


@pytest.mark.parametrize("sql", EVOLVE)
def test_hook_needs_a_preview_for_schema_evolution(run, sql):
    d = run(sql)
    assert d.kind == "deny" and "preview_write" in d.reason and "sales.orders" in d.reason


def test_hook_asks_about_a_write_form_it_does_not_know(run):
    d = run("MERGE WITH SOME FUTURE OPTION INTO sales.orders t USING s ON t.order_id = s.order_id "
            "WHEN MATCHED THEN DELETE")
    assert d.kind == "ask" and "recognise" in d.reason


def test_hook_bash_runner_sees_schema_evolution():
    sql = "MERGE WITH SCHEMA EVOLUTION INTO sales.orders t USING s ON t.id = s.id WHEN MATCHED THEN DELETE"
    assert H.sql_from_bash(f'databricks sql -e "{sql}"') == ([sql], False)


def test_ledger_keeps_schema_evolution_apart():
    from bricksentry import ledger

    evolve = ledger.fingerprint("INSERT WITH SCHEMA EVOLUTION INTO sales.orders SELECT * FROM src")
    plain = ledger.fingerprint("INSERT INTO sales.orders SELECT * FROM src")
    assert evolve and plain and evolve != plain
    m1 = ledger.fingerprint("MERGE WITH SCHEMA EVOLUTION INTO t USING s ON t.id = s.id WHEN MATCHED THEN DELETE")
    m2 = ledger.fingerprint("MERGE INTO t USING s ON t.id = s.id WHEN MATCHED THEN DELETE")
    assert m1 and m2 and m1 != m2


# --- a retyped key column (issue #19, item 3) ------------------------------------------------

@pytest.fixture
def trips(backend):
    backend.execute("CREATE SCHEMA nyc; CREATE TABLE nyc.trips AS SELECT DATE '2016-01-01' + i::INT AS trip_date, "
                    "i AS trips FROM range(0, 100) r(i)")
    return backend


def test_retyped_key_is_compared_as_text(trips):
    trips.execute("CREATE TABLE nyc.trips_ci AS SELECT strftime(trip_date, '%d/%m/%Y') AS trip_date, trips "
                  "FROM nyc.trips")
    d = diff_tables(trips, "nyc.trips", "nyc.trips_ci", ["trip_date"])
    assert d.error is None and "trip_date" in d.schema.type_changed
    assert (d.added_rows, d.removed_rows, d.changed_rows) == (100, 100, 0)
    assert any("compared as text" in n for n in d.notes)


def test_retyped_key_with_the_same_text_matches(trips):
    trips.execute("CREATE TABLE nyc.trips_ci AS SELECT CAST(trip_date AS VARCHAR) AS trip_date, trips FROM nyc.trips")
    d = diff_tables(trips, "nyc.trips", "nyc.trips_ci", ["trip_date"])
    assert (d.added_rows, d.removed_rows, d.changed_rows) == (0, 0, 0)


def test_retyped_key_sampled(trips):
    trips.execute("CREATE TABLE nyc.trips_ci AS SELECT CAST(trip_date AS VARCHAR) AS trip_date, trips + 1 AS trips "
                  "FROM nyc.trips")
    d = diff_tables(trips, "nyc.trips", "nyc.trips_ci", ["trip_date"], sample_pct=50)
    assert d.removed_rows == 0 and d.added_rows == 0 and d.changed_rows > 0


# --- a floating-point key column (issue #19, item 1) -----------------------------------------

def test_float_key_gets_a_note(backend):
    backend.execute("CREATE TABLE sales_ci.orders AS SELECT * FROM sales.orders")
    d = diff_tables(backend, "sales.orders", "sales_ci.orders", ["order_id", "amount"])
    assert any("amount are floating-point" in n and "float_tolerance" in n for n in d.notes)
    d = diff_tables(backend, "sales.orders", "sales_ci.orders", ["order_id"])
    assert not any("floating-point" in n for n in d.notes)


# --- near-duplicate keys (issue #18) ---------------------------------------------------------

NFC = "CAFÉ-01"
NFD = "CAFÉ-01"


@pytest.fixture
def customers(backend):
    backend.execute("CREATE SCHEMA crm")
    backend.execute("CREATE TABLE crm.customers (customer_id VARCHAR, name VARCHAR)")
    backend.execute("INSERT INTO crm.customers SELECT 'C' || lpad(CAST(i AS VARCHAR), 3, '0'), 'n' FROM range(1, 51) r(i)")
    backend.execute(f"INSERT INTO crm.customers VALUES ('{NFC}', 'cafe')")
    return backend


def _near(backend, extra_rows: list[str], **kw):
    backend.execute("CREATE OR REPLACE TABLE crm.customers_ci AS SELECT * FROM crm.customers")
    for v in extra_rows:
        backend.execute("INSERT INTO crm.customers_ci VALUES ('" + v.replace("'", "''") + "', 'x')")
    return diff_tables(backend, "crm.customers", "crm.customers_ci", ["customer_id"], **kw)


def test_near_duplicates_found(customers):
    d = _near(customers, ["c001 ", "C001​", NFD, "C999"])
    assert d.added_rows == 4 and d.duplicate_keys_candidate == 0
    assert d.near_duplicate_keys == 3
    found = {e["customer_id"] for e in d.near_duplicate_examples}
    assert found == {"c001 ", "C001​", NFD}


def test_no_near_duplicates_for_genuinely_new_keys(customers):
    d = _near(customers, ["C051", "C052"])
    assert d.near_duplicate_keys == 0 and d.near_duplicate_examples == []


def test_near_duplicates_policy(customers):
    from bricksentry import Config

    customers.execute("CREATE OR REPLACE TABLE crm.customers_ci AS SELECT * FROM crm.customers "
                      "UNION ALL SELECT 'c001 ', 'x'")
    config = Config.from_dict({"assessment_store": False, "lineage": {"type": "static", "edges": {}},
                               "tables": {"crm.customers": {"keys": ["customer_id"]}}})
    a = Sentry(config, backend=customers).assess(["crm.customers"],
                                                 candidates={"crm.customers": "crm.customers_ci"})
    hit = [h for h in a.hits if h.rule == "near-duplicate-keys"]
    assert hit and hit[0].verdict.value == "warn" and "c001 " in hit[0].reason


def test_near_duplicates_with_a_sample_look_at_the_whole_base(customers):
    d = _near(customers, ["c001 "] + [f"N{i:03d}" for i in range(200)], sample_pct=100)
    assert d.near_duplicate_keys == 1


def test_numeric_keys_skip_the_check(backend):
    backend.execute("CREATE TABLE sales_ci.orders AS SELECT * FROM sales.orders UNION ALL SELECT 5000, 'EMEA', 1, 'ok'")
    d = diff_tables(backend, "sales.orders", "sales_ci.orders", ["order_id"])
    assert d.added_rows == 1 and d.near_duplicate_keys == 0


def test_near_duplicates_survive_to_dict(customers):
    from bricksentry.models import TableDiff

    d = _near(customers, ["c001 "])
    back = TableDiff.from_dict(d.to_dict())
    assert back.near_duplicate_keys == 1 and back.near_duplicate_examples == d.near_duplicate_examples


# --- check-last-change --since and versions in between (private report) -------------------------

from bricksentry.backends.duckdb_backend import DuckDBBackend  # noqa: E402
from bricksentry.config import Config  # noqa: E402
from bricksentry.history import check_change  # noqa: E402

RUN_HISTORY = [
    {"version": 2, "timestamp": "2026-12-15 10:02:00", "operation": "WRITE"},
    {"version": 1, "timestamp": "2026-12-15 10:01:00", "operation": "WRITE"},
    {"version": 0, "timestamp": "2026-12-01 09:00:00", "operation": "CREATE TABLE"},
]


class Delta(DuckDBBackend):
    """Version N of `t` is table `t_vN`; reads at a version go there too."""

    supports_time_travel = True

    def __init__(self, v1_dupes: bool = True):
        super().__init__()
        self.execute("CREATE SCHEMA sales; "
                     "CREATE TABLE sales.orders_v0 AS SELECT i AS order_id, i * 1.5 AS amount FROM range(1, 1001) t(i);")
        extra = " UNION ALL SELECT * FROM sales.orders_v0 WHERE order_id <= 50" if v1_dupes else ""
        self.execute(f"CREATE TABLE sales.orders_v1 AS SELECT * FROM sales.orders_v0{extra}; "
                     "CREATE TABLE sales.orders_v2 AS SELECT * FROM sales.orders_v0; "
                     "CREATE TABLE sales.orders AS SELECT * FROM sales.orders_v2;")

    def history(self, table, limit=50):
        return RUN_HISTORY[:limit]

    def clone_version(self, source, target, version):
        self.execute(f"CREATE OR REPLACE TABLE {target} AS SELECT * FROM {source}_v{version}")

    def at_version(self, table, version):
        return self.qualified(table) if version is None else f"{table}_v{int(version)}"

    def primary_key(self, table):
        return ["order_id"]


def _sentry(db):
    cfg = Config.from_dict({"sandbox_schema": "scratch", "assessment_store": False,
                            "lineage": {"type": "static", "edges": {}}})
    return Sentry(cfg, backend=db)


def test_since_flags_a_bad_version_in_between():
    db = Delta()
    a, change = check_change(_sentry(db), "sales.orders", since="2026-12-15T10:00:00Z")
    assert change.versions == [1, 2]
    hit = [h for h in a.hits if h.rule == "intermediate-versions"]
    assert hit and "v1: 50 duplicate key(s)" in hit[0].reason
    assert a.verdict.value == "needs_human"


def test_since_clean_versions_in_between_pass():
    db = Delta(v1_dupes=False)
    a, _ = check_change(_sentry(db), "sales.orders", since="2026-12-15T10:00:00Z")
    assert a.verdict.value == "pass"
    assert any("Versions in between (v1) were checked" in n for n in a.tables[0].diff.notes)


def test_single_version_check_is_unchanged():
    db = Delta()
    a, change = check_change(_sentry(db), "sales.orders")
    assert change.versions == [2] and not [h for h in a.hits if h.rule == "intermediate-versions"]
