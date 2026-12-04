"""0.1.38: signed deltas per changed numeric column (rows up/down, total up/down, net)."""
from bricksentry.agent_view import scrub
from bricksentry.diff import diff_tables
from bricksentry.explain import explain_diff


def _orders(backend):
    backend.execute("CREATE SCHEMA m")
    backend.execute("""CREATE TABLE m.base AS SELECT * FROM (VALUES
        (101, CAST(120.00 AS DECIMAL(12,2)), 'a'), (202, CAST(80.00 AS DECIMAL(12,2)), 'b'),
        (303, CAST(50.00 AS DECIMAL(12,2)), 'c')) t(order_id, amount, notes)""")


def test_ten_dollars_moved_between_orders(backend):
    _orders(backend)
    backend.execute("""CREATE TABLE m.cand AS SELECT order_id,
        CASE order_id WHEN 101 THEN amount - 10 WHEN 202 THEN amount + 10 ELSE amount END AS amount, notes
        FROM m.base""")
    d = diff_tables(backend, "m.base", "m.cand", ["order_id"])
    amt = next(c for c in d.columns if c.column == "amount")
    assert amt.changed_rows == 2
    assert (amt.rows_up, amt.rows_down) == (1, 1)
    assert (amt.sum_increase, amt.sum_decrease) == (10.0, 10.0)
    assert amt.net_change == 0
    assert amt.offsetting
    assert amt.sum_change_pct == 0  # the total alone shows nothing
    s = explain_diff(d)
    assert "amount moved between rows" in s and "+10" in s and "-10" in s


def test_notes_only_control_has_no_numeric_deltas(backend):
    _orders(backend)
    backend.execute("""CREATE TABLE m.cand AS SELECT order_id, amount,
        CASE WHEN order_id IN (101, 202) THEN notes || '!' ELSE notes END AS notes FROM m.base""")
    d = diff_tables(backend, "m.base", "m.cand", ["order_id"])
    amt = next(c for c in d.columns if c.column == "amount")
    notes = next(c for c in d.columns if c.column == "notes")
    assert amt.changed_rows == 0 and amt.rows_up is None and not amt.offsetting
    assert notes.changed_rows == 2 and notes.rows_up is None  # not numeric
    assert "moved between rows" not in explain_diff(d)


def test_one_way_change_is_not_offsetting(backend):
    _orders(backend)
    backend.execute("CREATE TABLE m.cand AS SELECT order_id, amount * 1.1 AS amount, notes FROM m.base")
    d = diff_tables(backend, "m.base", "m.cand", ["order_id"])
    amt = next(c for c in d.columns if c.column == "amount")
    assert (amt.rows_up, amt.rows_down) == (3, 0)
    assert round(amt.sum_increase, 2) == 25.0 and amt.sum_decrease == 0
    assert not amt.offsetting


def test_null_changes_are_not_counted_as_deltas(backend):
    _orders(backend)
    backend.execute("""CREATE TABLE m.cand AS SELECT order_id,
        CASE WHEN order_id = 303 THEN NULL ELSE amount END AS amount, notes FROM m.base""")
    d = diff_tables(backend, "m.base", "m.cand", ["order_id"])
    amt = next(c for c in d.columns if c.column == "amount")
    assert amt.changed_rows == 1 and (amt.rows_up, amt.rows_down) == (0, 0)


def test_agents_get_counts_not_delta_values(backend):
    _orders(backend)
    backend.execute("""CREATE TABLE m.cand AS SELECT order_id,
        CASE order_id WHEN 101 THEN amount - 10 WHEN 202 THEN amount + 10 ELSE amount END AS amount, notes
        FROM m.base""")
    d = diff_tables(backend, "m.base", "m.cand", ["order_id"])
    col = next(c for c in scrub(d.to_dict())["columns"] if c["column"] == "amount")
    assert col["rows_up"] == 1 and col["rows_down"] == 1 and col["offsetting"] is True
    for k in ("sum_increase", "sum_decrease", "net_change", "base_sum", "candidate_sum"):
        assert k not in col
    s = explain_diff(d, for_agent=True)
    assert "moved between rows" in s and "10" not in s.replace("101", "").replace("202", "")


def test_round_trip_keeps_deltas(backend):
    from bricksentry.models import TableDiff
    _orders(backend)
    backend.execute("CREATE TABLE m.cand AS SELECT order_id, amount + 1 AS amount, notes FROM m.base")
    d = diff_tables(backend, "m.base", "m.cand", ["order_id"])
    back = TableDiff.from_dict(d.to_dict())
    a, b = (next(c for c in x.columns if c.column == "amount") for x in (d, back))
    assert (b.rows_up, b.rows_down, b.sum_increase, b.sum_decrease) == (a.rows_up, a.rows_down, a.sum_increase, a.sum_decrease)
