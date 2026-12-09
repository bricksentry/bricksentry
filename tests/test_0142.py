"""0.1.42: duplicate-key pairing touches only the keys that have copies.

From an outside 10-billion-row test: one duplicate key outside the sample sent the
sample guard into a full comparison that numbered every row of both tables and ran
past a 30-minute limit."""
from bricksentry.backends.duckdb_backend import DuckDBBackend
from bricksentry.diff import diff_tables


def _tables():
    b = DuckDBBackend()
    b.execute("CREATE SCHEMA s")
    b.execute("CREATE TABLE s.base AS SELECT i AS id, i % 7 AS v, 'x' AS t FROM range(1, 2001) r(i)")
    # candidate: one extra copy of id 100, ids 1..10 changed, id 2000 removed, one new id
    b.execute("""CREATE TABLE s.cand AS
        SELECT id, CASE WHEN id <= 10 THEN v + 1 ELSE v END AS v, t FROM s.base WHERE id < 2000
        UNION ALL SELECT id, v, t FROM s.base WHERE id = 100
        UNION ALL SELECT 5000, 1, 'x'""")
    return b


def test_counts_with_one_duplicate_key():
    d = diff_tables(_tables(), "s.base", "s.cand", keys=["id"])
    assert (d.added_rows, d.removed_rows, d.changed_rows) == (2, 1, 10)
    assert d.duplicate_keys_base == 0 and d.duplicate_keys_candidate == 1
    assert d.unchanged_rows == 2000 - 10 - 1


def test_pairing_windows_read_only_duplicated_keys():
    b = _tables()
    seen = []
    real = b.query

    def spy(sql, *a, **k):
        seen.append(sql)
        return real(sql, *a, **k)

    b.query = spy
    diff_tables(b, "s.base", "s.cand", keys=["id"])
    joins = [s for s in seen if "FULL OUTER JOIN c_src" in s]
    assert joins
    for sql in joins:
        # every row-numbering CTE reads the duplicated-key subset, never a whole table
        assert "FROM b_d)" in sql and "FROM c_d)" in sql
        assert "ROW_NUMBER() OVER (PARTITION BY" in sql
        assert "FROM s.base" not in sql.split("b_raw AS")[0]
