"""0.1.53: history (SCD type 2) tables, and columns that start getting NULLs under agent-safe.

From an outside tester's long pipeline run on 0.1.51: the first correct update of a new SCD2
table was blocked (its business key repeated for the first time), and 20,000 new orders with an
empty customer_id passed under agent-safe.
"""

from __future__ import annotations

from bricksentry import Config, Sentry
from bricksentry.backends.duckdb_backend import DuckDBBackend


def _db():
    b = DuckDBBackend()
    b.execute("CREATE SCHEMA crm; CREATE SCHEMA sales")
    b.execute("CREATE TABLE crm.customers AS SELECT i AS customer_id, DATE '2026-01-01' AS valid_from, "
              "DATE '9999-12-31' AS valid_to, true AS is_current, 'Pune' AS city FROM range(1, 101) t(i)")
    # Five customers moved: a new current row each, and their old row closed.
    b.execute("CREATE TABLE crm.changes AS "
              "SELECT customer_id, DATE '2026-12-01' AS valid_from, DATE '9999-12-31' AS valid_to, true AS is_current, "
              "'Mumbai' AS city FROM crm.customers WHERE customer_id <= 5 UNION ALL "
              "SELECT customer_id, valid_from, DATE '2026-11-30', false, city FROM crm.customers WHERE customer_id <= 5")
    b.execute("CREATE TABLE sales.orders AS SELECT i AS order_id, 1000 + i AS customer_id, i * 2.0 AS amount, "
              "CASE WHEN i % 2 = 0 THEN 'gift' END AS note FROM range(1, 1001) t(i)")
    return b


SCD2 = """
MERGE INTO {{target}} t
USING crm.changes s
ON t.customer_id = s.customer_id AND t.valid_from = s.valid_from
WHEN MATCHED THEN UPDATE SET valid_to = s.valid_to, is_current = s.is_current
WHEN NOT MATCHED THEN INSERT *
"""


def _sentry(b, history=None, policy="builtin:agent-safe"):
    spec = {"keys": ["customer_id", "valid_from"]}
    if history is not None:
        spec["history"] = history
    return Sentry(Config.from_dict({
        "sandbox_schema": "sandbox", "assessment_store": False, "policy": policy,
        "tables": {"crm.customers": spec, "sales.orders": {"keys": ["order_id"]}},
        "lineage": {"type": "static", "edges": {}},
    }), backend=b)


def test_first_scd2_update_is_blocked_without_history():
    out = _sentry(_db()).preview_write(SCD2, "crm.customers")
    assert out["verdict"] == "block"
    assert any(h["rule"] == "key-column-duplicates" for h in out["rule_hits"])


def test_history_table_allows_its_business_key_to_repeat():
    out = _sentry(_db(), history=True).preview_write(SCD2, "crm.customers")
    assert not any(h["rule"] == "key-column-duplicates" for h in out["rule_hits"]), out["rule_hits"]
    assert out["verdict"] in ("pass", "warn"), out["rule_hits"]
    assert "history table" in str(out["tables"][0]["diff"]["notes"])


def test_history_table_still_blocks_a_duplicate_whole_key():
    dup = ("INSERT INTO {{target}} SELECT customer_id, DATE '2026-01-01', valid_to, is_current, 'X' "
           "FROM crm.changes WHERE is_current")
    out = _sentry(_db(), history=True).preview_write(dup, "crm.customers")
    assert out["verdict"] == "block"
    assert any(h["rule"] == "duplicate-keys" for h in out["rule_hits"])


def test_history_must_be_true_or_false():
    c = Config.from_dict({"tables": {"crm.customers": {"keys": ["customer_id"], "history": True}}})
    assert c.spec("crm.customers").history is True
    assert Config.from_dict({"tables": {"t.x.y": {"keys": ["a"]}}}).spec("t.x.y").history is False


def test_empty_customer_id_on_new_orders_asks_under_agent_safe():
    ins = "INSERT INTO {{target}} SELECT 5000 + i, NULL, 10.0, 'gift' FROM range(1, 21) t(i)"
    out = _sentry(_db()).preview_write(ins, "sales.orders")
    hits = {h["rule"]: h for h in out["rule_hits"]}
    assert out["verdict"] == "needs_human" and "nulls-appeared" in hits, out["rule_hits"]
    assert "customer_id" in hits["nulls-appeared"]["reason"]


def test_a_column_that_already_had_nulls_does_not_fire():
    ins = "INSERT INTO {{target}} SELECT 5000 + i, 7, 10.0, NULL FROM range(1, 21) t(i)"
    out = _sentry(_db()).preview_write(ins, "sales.orders")
    assert not any(h["rule"] == "nulls-appeared" for h in out["rule_hits"]), out["rule_hits"]
    assert out["verdict"] == "pass", out["rule_hits"]


def test_default_policy_does_not_add_nulls_appeared():
    ins = "INSERT INTO {{target}} SELECT 5000 + i, NULL, 10.0, 'gift' FROM range(1, 21) t(i)"
    out = _sentry(_db(), policy="builtin:default").preview_write(ins, "sales.orders")
    assert not any(h["rule"] == "nulls-appeared" for h in out["rule_hits"])
