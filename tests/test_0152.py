"""0.1.52: preview freshness, table ids, tags and lookups that fail closed (outside tester's report on 0.1.51)."""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from bricksentry import Config, Sentry, agent_tools, ledger
from bricksentry.backends.duckdb_backend import DuckDBBackend


class DeltaLike(DuckDBBackend):
    """DuckDB with Delta-style versions and table ids: every write through ``commit`` is a new
    version, kept as a snapshot that ``VERSION AS OF`` reads."""

    def __init__(self) -> None:
        super().__init__()
        self.versions: dict[str, int] = {}
        self.ids: dict[str, str] = {}
        self.ops: dict[str, dict[int, str]] = {}
        self.after_clone = None  # called once right after the preview clones the target
        self.fail: set[str] = set()  # method names that raise once
        self.execute("CREATE SCHEMA IF NOT EXISTS _v")

    def _snap(self, table: str, v: int) -> str:
        return f"_v.{table.replace('.', '__')}__{self.ids[table]}__{v}"

    def commit(self, table: str, sql: str | None = None, op: str = "WRITE", recreate: bool = False) -> int:
        if sql:
            self.execute(sql)
        if recreate or table not in self.ids:
            self.ids[table] = uuid.uuid4().hex[:8]
            self.versions[table] = -1
            self.ops[table] = {}
        v = self.versions[table] + 1
        self.versions[table] = v
        self.ops[table][v] = op
        self.execute(f"CREATE OR REPLACE TABLE {self._snap(table, v)} AS SELECT * FROM {table}")
        return v

    def _maybe_fail(self, name: str) -> None:
        if name in self.fail:
            self.fail.discard(name)
            raise RuntimeError(f"injected failure in {name}")

    def current_version(self, table: str) -> int | None:
        self._maybe_fail("current_version")
        return self.versions.get(table)

    def table_state(self, table: str) -> dict[str, Any] | None:
        try:
            self._maybe_fail("table_state")
        except RuntimeError:
            return None  # as the Databricks backend does when DESCRIBE fails
        if table not in self.versions:
            return None
        return {"id": self.ids[table], "version": self.versions[table]}

    def history(self, table: str, limit: int = 50) -> list[dict[str, Any]]:
        self._maybe_fail("history")
        return [{"version": v, "operation": op, "timestamp": None}
                for v, op in sorted(self.ops.get(table, {}).items(), reverse=True)][:limit]

    def at_version(self, table: str, version: int | None) -> str:
        if version is None or table not in self.ids:
            return self.qualified(table)
        return self._snap(table, int(version))

    def columns_at(self, table: str, version: int | None, strict: bool = False) -> dict[str, str]:
        if version is None or table not in self.ids:
            return self.columns(table)
        return self.columns(self._snap(table, int(version)))

    def clone_version(self, source: str, target: str, version: int) -> None:
        self.execute(f"CREATE OR REPLACE TABLE {target} AS SELECT * FROM {self._snap(source, int(version))}")
        if self.after_clone:
            hook, self.after_clone = self.after_clone, None
            hook()


@pytest.fixture
def db():
    b = DeltaLike()
    b.execute("CREATE SCHEMA sales")
    b.commit("sales.orders", "CREATE TABLE sales.orders AS SELECT i AS order_id, 'ok' AS status, "
                             "(i * 1.5)::DOUBLE AS amount FROM generate_series(1, 1000) t(i)")
    return b


def _sentry(db, lineage=None, **cfg):
    c = Config.from_dict({"sandbox_schema": "sandbox", "assessment_store": False,
                          "tables": {"sales.orders": {"keys": ["order_id"]}}, **cfg})
    return Sentry(c, backend=db, lineage=lineage)


INSERT = ("INSERT INTO {{target}} VALUES (5001, 'new', 1.0), (5002, 'new', 1.0), (5003, 'new', 1.0), "
          "(5004, 'new', 1.0), (5005, 'new', 1.0)")


def test_a_commit_during_the_preview_is_not_mixed_in(db):
    s = _sentry(db)
    # Another job adds order 5001 after the clone was made, before the comparison.
    db.after_clone = lambda: db.commit("sales.orders", "INSERT INTO sales.orders VALUES (5001, 'other', 2.0)")
    out = s.preview_write(INSERT, "sales.orders")
    t = out["tables"][0]
    assert t["diff"]["added_rows"] == 5, t["diff"]  # compared with the version it cloned, not the newer one
    assert t["diff"]["pinned_versions"]["base"] == 0
    stale = s.preview_freshness(out["id"])
    assert stale and "changed since the preview (version 0 -> 1)" in stale
    agent_tools.set_sentry(s)
    try:
        assert agent_tools.safe_to_ship(out["id"])["safe_to_ship"] is False
    finally:
        agent_tools.set_sentry(None)


def test_a_recreated_table_does_not_keep_its_approval(db):
    s = _sentry(db)
    out = s.preview_write(INSERT, "sales.orders")
    assert out["verdict"] == "pass" and s.preview_freshness(out["id"]) is None
    # Dropped and created again with other data: version 0 again, new table id.
    db.execute("DROP TABLE sales.orders")
    db.commit("sales.orders", "CREATE TABLE sales.orders AS SELECT 5001 AS order_id, 'x' AS status, 1.0 AS amount",
              recreate=True)
    assert db.versions["sales.orders"] == 0
    stale = s.preview_freshness(out["id"])
    assert stale and "dropped and created again" in stale


def test_a_version_that_could_not_be_read_at_preview_time_is_not_fresh(db):
    s = _sentry(db)
    db.fail.add("table_state")
    out = s.preview_write(INSERT, "sales.orders")
    stale = s.preview_freshness(out["id"])
    assert stale and "couldn't record which version" in stale


def test_a_preview_missing_from_the_ledger_is_not_fresh(db, monkeypatch):
    s = _sentry(db)

    def broken(entry):
        raise OSError("read-only file system")

    monkeypatch.setattr(ledger, "record", broken)
    out = s.preview_write(INSERT, "sales.orders")
    stale = s.preview_freshness(out["id"])
    assert stale and "preview ledger" in stale


def test_a_failed_history_read_does_not_skip_the_removal_budget(db):
    s = _sentry(db)
    delete = "DELETE FROM {{target}} WHERE order_id <= 90"  # 9%: over the 5% budget
    db.fail.add("history")
    out = s.preview_write(delete, "sales.orders")
    hits = {h["rule"]: h for h in out["rule_hits"]}
    assert "removal-budget" in hits and "couldn't check the removal budget" in hits["removal-budget"]["reason"]
    assert out["verdict"] == "needs_human"


def _uc(db, with_tags=True):
    from bricksentry.lineage import UnityCatalogLineage

    db.execute("CREATE SCHEMA IF NOT EXISTS sysx")
    db.execute("CREATE OR REPLACE TABLE sysx.table_lineage AS SELECT * FROM (VALUES "
               "('sales.orders', 'sales.daily', 'JOB', '1', current_date)) "
               "t(source_table_full_name, target_table_full_name, entity_type, entity_id, event_date)")
    db.execute("CREATE OR REPLACE TABLE sysx.tables AS SELECT * FROM (VALUES (NULL, 'sales', 'orders', 'o')) "
               "t(table_catalog, table_schema, table_name, table_owner)")
    db.execute("CREATE OR REPLACE TABLE sysx.column_tags AS SELECT * FROM (VALUES ('x', 'x', 'x', 'x', 'x', NULL)) "
               "t(catalog_name, schema_name, table_name, column_name, tag_name, tag_value)")
    if with_tags:
        db.execute("CREATE OR REPLACE TABLE sysx.table_tags AS SELECT * FROM (VALUES ('x', 'x', 'x', 'x', NULL)) "
                   "t(catalog_name, schema_name, table_name, tag_name, tag_value)")
    return UnityCatalogLineage(db, lineage_table="sysx.table_lineage", tables_table="sysx.tables",
                               tags_table="sysx.table_tags", column_tags_table="sysx.column_tags")


def test_tags_that_cannot_be_read_ask_a_human(db):
    s = _sentry(db, lineage=_uc(db, with_tags=False), policy="builtin:pii")
    out = s.preview_write("UPDATE {{target}} SET status = 'x' WHERE order_id = 1", "sales.orders")
    assert out["verdict"] == "needs_human"
    assert any(h["rule"] == "tags-unavailable" and "table tags" in h["reason"] for h in out["rule_hits"])


def test_tags_that_can_be_read_add_nothing(db):
    s = _sentry(db, lineage=_uc(db))
    out = s.preview_write("UPDATE {{target}} SET status = 'x' WHERE order_id = 1", "sales.orders")
    assert not any(h["rule"] == "tags-unavailable" for h in out["rule_hits"])


def test_a_tag_added_after_approval_makes_the_preview_stale(db):
    s = _sentry(db, lineage=_uc(db))
    out = s.preview_write(INSERT, "sales.orders")
    assert s.preview_freshness(out["id"]) is None
    db.execute("INSERT INTO sysx.table_tags VALUES (NULL, 'sales', 'orders', 'pii', NULL)")
    stale = s.preview_freshness(out["id"])
    assert stale and "new tag(s)" in stale and "pii" in stale
