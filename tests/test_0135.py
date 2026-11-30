"""0.1.35: a key column that was unique and stops being unique is caught, even when the key
given is wider (the Genie Code skill test: keys=(order_id, region) hid 25 duplicate order_ids)."""

import pytest

from bricksentry import Config, Sentry
from bricksentry.backends.duckdb_backend import DuckDBBackend
from bricksentry.diff import diff_tables
from bricksentry.explain import explain_diff
from bricksentry.policy_templates import get_template


@pytest.fixture
def db():
    b = DuckDBBackend()
    b.execute("CREATE SCHEMA t")
    b.execute("""CREATE TABLE t.orders AS SELECT i AS order_id,
                 ['north','south','east','west'][(i % 4) + 1] AS region, CAST(10 AS DECIMAL(18,2)) AS amount, 'pending' AS status
                 FROM range(1, 1001) r(i)""")
    # The bad MERGE: matching on (order_id, region) with uppercase regions inserts 25 copies.
    b.execute("CREATE TABLE t.orders_merged AS SELECT * FROM t.orders")
    b.execute("""INSERT INTO t.orders_merged SELECT order_id, upper(region), 99.99, 'updated'
                 FROM t.orders WHERE order_id <= 25""")
    return b


def test_wide_key_still_catches_duplicated_order_id(db):
    d = diff_tables(db, "t.orders", "t.orders_merged", keys=["order_id", "region"])
    assert d.duplicate_keys_candidate == 0  # by the pair, nothing repeats
    assert d.added_rows == 25 and d.key_column_duplicates == {"order_id": 25}
    assert not d.is_identical
    text = explain_diff(d, [])
    assert "order_id was unique before the change and now repeats (25 value(s))" in text


def test_correct_key_unchanged(db):
    d = diff_tables(db, "t.orders", "t.orders_merged", keys=["order_id"])
    assert d.duplicate_keys_candidate == 25 and d.key_column_duplicates == {}


def test_column_that_already_repeated_is_not_flagged(db):
    # (order_id, line_no): order_id legitimately repeats, so adding another line is fine.
    db.execute("""CREATE TABLE t.lines AS SELECT i // 2 AS order_id, i % 2 AS line_no, 1 AS qty
                  FROM range(0, 200) r(i)""")
    db.execute("CREATE TABLE t.lines2 AS SELECT * FROM t.lines UNION ALL SELECT 5, 2, 1")
    d = diff_tables(db, "t.lines", "t.lines2", keys=["order_id", "line_no"])
    assert d.added_rows == 1 and d.key_column_duplicates == {}
    # line_no was not unique either; nothing to report.


def _assess(db, policy):
    cfg = Config.from_dict({"backend": {"type": "duckdb"}, "assessment_store": False, "sandbox_schema": "sb",
                            "lineage": {"type": "static"}, "policy": policy,
                            "tables": {"t.orders": {"keys": ["order_id", "region"]}}})
    s = Sentry(cfg, backend=db)
    return s.assess(["t.orders"], candidates={"t.orders": "t.orders_merged"})


def test_policy_verdicts(db):
    a = _assess(db, "builtin:default")
    assert a.verdict.value == "needs_human"
    hit = next(h for h in a.hits if h.rule == "key-column-duplicates")
    assert "order_id (25 duplicated value(s))" in hit.reason and "(order_id, region)" in hit.reason
    assert _assess(db, "builtin:agent-safe").verdict.value == "block"
    assert _assess(db, "builtin:strict").verdict.value == "block"


def test_every_template_has_the_rule():
    for name in ("default", "strict", "agent-safe", "pii", "certified", "finance"):
        rules = {r["name"]: r["then"] for r in get_template(name)["rules"]}
        assert "key-column-duplicates" in rules, name


def test_preview_with_wide_key(db):
    cfg = Config.from_dict({"backend": {"type": "duckdb"}, "assessment_store": False, "sandbox_schema": "sb",
                            "lineage": {"type": "static"}, "policy": "builtin:agent-safe"})
    s = Sentry(cfg, backend=db)
    out = s.preview_write("INSERT INTO {{target}} SELECT order_id, upper(region), 99.99, 'updated' "
                          "FROM {{target}} WHERE order_id <= 25", "t.orders", keys=["order_id", "region"])
    assert out["verdict"] == "block"
    assert out["tables"][0]["diff"]["key_column_duplicates"] == {"order_id": 25}
    assert db.scalar("SELECT COUNT(*) FROM t.orders") == 1000
