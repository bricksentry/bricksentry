"""0.1.44: an empty lineage result says so.

From Deepak's outside test on Databricks Premium: in a new workspace,
system.access.table_lineage had no rows, so a certified downstream table went unseen and the
assessment said "nothing downstream found", with no hint that nothing had been recorded at all.
A failed lineage lookup already fires lineage-unavailable; an empty one now adds a note.
"""

from __future__ import annotations

import pytest

from bricksentry import Config, Sentry
from bricksentry.lineage import StaticLineage, UnityCatalogLineage


def _lineage_tables(backend, rows: str | None):
    backend.execute("CREATE SCHEMA IF NOT EXISTS sys3")
    values = rows or "('x.y.never', 'x.y.other', 'JOB', '1', current_date - INTERVAL 1 DAY)"
    backend.execute(
        "CREATE OR REPLACE TABLE sys3.table_lineage AS SELECT * FROM (VALUES "
        f"{values}) t(source_table_full_name, target_table_full_name, entity_type, entity_id, event_date)"
    )
    backend.execute(
        "CREATE OR REPLACE TABLE sys3.tables AS SELECT * FROM (VALUES ('x','x','x','x')) "
        "t(table_catalog, table_schema, table_name, table_owner)"
    )
    backend.execute(
        "CREATE OR REPLACE TABLE sys3.table_tags AS SELECT * FROM (VALUES ('x','x','x','x', NULL)) "
        "t(catalog_name, schema_name, table_name, tag_name, tag_value)"
    )


def _uc(backend, lineage_table="sys3.table_lineage"):
    return UnityCatalogLineage(backend, lineage_table=lineage_table, tables_table="sys3.tables",
                               tags_table="sys3.table_tags")


def test_recorded(backend):
    _lineage_tables(backend, "('sales.orders', 'sales.daily', 'JOB', '1', current_date), "
                             "('sales.old', 'sales.older', 'JOB', '2', current_date - INTERVAL 400 DAY)")
    lin = _uc(backend)
    assert lin.recorded("sales.orders") is True  # as a source
    assert lin.recorded("SALES.DAILY") is True  # as a target, any case
    assert lin.recorded("sales.unknown") is False
    assert lin.recorded("sales.old") is False  # only outside the lookback window
    assert _uc(backend, "sys3.no_such_table").recorded("sales.orders") is None  # unknown, not False
    assert StaticLineage().recorded("sales.orders") is None


def _sentry(backend):
    cfg = Config.from_dict({
        "sandbox_schema": "sandbox",
        "tables": {"sales.orders": {"keys": ["order_id"]}},
        "lineage": {"type": "databricks", "lineage_table": "sys3.table_lineage", "tables_table": "sys3.tables",
                    "tags_table": "sys3.table_tags", "lookback_days": 30},
    })
    return Sentry(cfg, backend=backend)


@pytest.fixture
def candidate(backend):
    backend.execute("CREATE TABLE sales_ci.orders AS SELECT * FROM sales.orders")
    return {"sales.orders": "sales_ci.orders"}


def test_no_lineage_recorded_gets_a_note(backend, candidate):
    _lineage_tables(backend, None)  # the lineage table has rows, none for sales.orders
    t = _sentry(backend).assess(["sales.orders"], candidates=candidate).tables[0]
    assert t.downstream == []
    assert t.lineage_note.startswith("Unity Catalog has no lineage recorded for sales.orders in the last 30 days")
    assert "under lineage: in bricksentry.yml" in t.lineage_note
    assert t.lineage_note in t.summary and "nothing downstream found in lineage" not in t.summary
    assert t.to_dict()["lineage_note"] == t.lineage_note
    assert [h.rule for h in t.hits] == []  # a note, not a rule: the verdict is unchanged


def test_lineage_recorded_but_nothing_downstream_has_no_note(backend, candidate):
    _lineage_tables(backend, "('sales.raw', 'sales.orders', 'JOB', '1', current_date)")  # orders is only a target
    t = _sentry(backend).assess(["sales.orders"], candidates=candidate).tables[0]
    assert t.downstream == [] and t.lineage_note is None
    assert "nothing downstream found in lineage" in t.summary


def test_downstream_found_has_no_note(backend, candidate):
    _lineage_tables(backend, "('sales.orders', 'sales.daily', 'JOB', '1', current_date)")
    t = _sentry(backend).assess(["sales.orders"], candidates=candidate).tables[0]
    assert t.downstream and t.lineage_note is None  # the job reading it counts as downstream


def test_note_survives_the_store_round_trip(backend, candidate):
    _lineage_tables(backend, None)
    s = _sentry(backend)
    a = s.assess(["sales.orders"], candidates=candidate)
    from bricksentry.models import Assessment

    again = Assessment.from_dict(a.to_dict())
    assert again.tables[0].lineage_note == a.tables[0].lineage_note
