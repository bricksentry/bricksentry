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
