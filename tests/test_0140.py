"""0.1.40: maintenance commits (OPTIMIZE, auto-compaction, VACUUM) don't count as a change.

Found on a 1-billion-row Premium table: Databricks auto-compacted the preview clone about two
seconds after a 1% UPDATE, so the clone's version moved while the diff ran and the check asked a
person for nothing. The same commits on a production table between the preview and the write
made the hook deny a write whose rows were exactly what the preview saw."""

from types import SimpleNamespace

import pytest

from bricksentry import sources
from bricksentry.backends.base import Backend
from bricksentry.backends.databricks_backend import DatabricksBackend
from bricksentry.diff import _note_moves


class History:
    """Just enough of a backend: a version per table and its Delta history."""

    name = "databricks"

    def __init__(self, ops, version=None, table_id="id-1", fail=False):
        self.ops = dict(ops)  # version -> operation
        self.version = max(self.ops) if version is None else version
        self.table_id = table_id
        self.fail = fail

    def history(self, table, limit=50):
        if self.fail:
            raise RuntimeError("no history")
        return [{"version": v, "operation": op} for v, op in sorted(self.ops.items(), reverse=True)][:limit]

    def data_unchanged_between(self, table, a, b):
        return Backend.data_unchanged_between(self, table, a, b)

    def current_version(self, table):
        return self.version

    def table_state(self, table):
        return {"id": self.table_id, "version": self.version}

    def table_exists(self, table):
        return True


# ---- which commits change no rows ------------------------------------------------------


@pytest.mark.parametrize("ops,a,b,expected", [
    ({1: "UPDATE", 2: "OPTIMIZE"}, 1, 2, True),
    ({1: "UPDATE", 2: "OPTIMIZE", 3: "VACUUM START", 4: "VACUUM END"}, 1, 4, True),
    ({1: "UPDATE", 2: "optimize"}, 1, 2, True),
    ({1: "UPDATE", 2: "OPTIMIZE", 3: "MERGE"}, 1, 3, False),
    ({1: "UPDATE", 2: "WRITE"}, 1, 2, False),
    ({1: "UPDATE", 2: "RESTORE"}, 1, 2, False),
    ({1: "UPDATE", 2: "SET TBLPROPERTIES"}, 1, 2, False),
    ({1: "UPDATE", 3: "OPTIMIZE"}, 1, 3, False),        # version 2 missing from the history
    ({1: "UPDATE"}, 1, 1, True),
    ({1: "UPDATE", 2: "OPTIMIZE"}, 2, 1, False),        # going backwards
    ({1: "UPDATE", 2: "OPTIMIZE"}, None, 2, False),
])
def test_maintenance_only_between(ops, a, b, expected):
    assert Backend.data_unchanged_between(History(ops), "t", a, b) is expected


def test_too_many_commits_or_no_history_count_as_changed():
    many = {v: "OPTIMIZE" for v in range(1, 30)}
    assert Backend.data_unchanged_between(History(many), "t", 1, 25) is False
    assert Backend.data_unchanged_between(History({1: "UPDATE", 2: "OPTIMIZE"}, fail=True), "t", 1, 2) is False


# ---- the diff: a clone compacted while it was being checked ----------------------------


def _d():
    return SimpleNamespace(notes=[], moved_during_check=[], pinned_versions=None)


def test_auto_compacted_clone_is_not_a_change_during_the_check():
    # The order seen live: CLONE, the previewed UPDATE, then Databricks' auto-compaction.
    be = History({0: "CLONE", 1: "UPDATE", 2: "OPTIMIZE"})
    d = _d()
    _note_moves(be, d, "main.s.big", "sandbox.big__preview_x", {"sandbox.big__preview_x": 1},
                {"sandbox.big__preview_x": 1})
    assert d.moved_during_check == []
    assert any("maintenance" in n and "1 -> 2" in n for n in d.notes)


def test_a_real_write_to_the_clone_still_counts():
    be = History({0: "CLONE", 1: "UPDATE", 2: "MERGE"})
    d = _d()
    _note_moves(be, d, "main.s.big", "sandbox.c", {"sandbox.c": 1}, {"sandbox.c": 1})
    assert d.moved_during_check == ["candidate"]


def test_a_backend_without_history_still_counts_the_move():
    class NoHistory:
        def current_version(self, t):
            return 2

    d = _d()
    _note_moves(NoHistory(), d, "b", "c", {"c": 1}, {"c": 1})
    assert d.moved_during_check == ["candidate"]


# ---- source tables in the hook ---------------------------------------------------------


def _call(fn):
    try:
        return True, fn()
    except Exception:
        return False, None


def _recorded(version, table_id="id-1"):
    return {"complete": True, "reason": None,
            "objects": {"main.s.src": {"kind": "table", "id": table_id, "version": version}}}


def test_compacted_source_is_unchanged():
    be = History({3: "MERGE", 4: "OPTIMIZE"})
    assert sources.check(lambda: be, _recorded(3), _call) is None


def test_written_source_is_still_denied():
    be = History({3: "MERGE", 4: "OPTIMIZE", 5: "WRITE"})
    kind, reason = sources.check(lambda: be, _recorded(3), _call)
    assert kind == "deny" and "3 -> 5" in reason


def test_recreated_source_is_denied_even_if_only_compacted():
    be = History({3: "MERGE", 4: "OPTIMIZE"}, table_id="id-new")
    kind, reason = sources.check(lambda: be, _recorded(3), _call)
    assert kind == "deny" and "recreated" in reason


def test_source_snapshots_that_differ_only_by_maintenance():
    be = History({3: "MERGE", 4: "OPTIMIZE"})
    assert sources.only_maintenance(be, _recorded(3), _recorded(4)) is True
    assert sources.only_maintenance(History({3: "MERGE", 4: "DELETE"}), _recorded(3), _recorded(4)) is False
    assert sources.only_maintenance(be, _recorded(3), _recorded(4, table_id="id-new")) is False
    other = {"complete": True, "objects": {"main.s.other": {"kind": "table", "id": "id-1", "version": 4}}}
    assert sources.only_maintenance(be, _recorded(3), other) is False


# ---- the clone itself ------------------------------------------------------------------


class Exec:
    def __init__(self, refuse_props=False):
        self.sql, self.refuse_props = [], refuse_props

    def qualified(self, n):
        return n

    def execute(self, sql):
        if self.refuse_props and "TBLPROPERTIES" in sql:
            raise RuntimeError("TBLPROPERTIES not allowed here")
        self.sql.append(sql)


def test_clone_turns_auto_compaction_off():
    e = Exec()
    DatabricksBackend.clone(e, "main.s.big", "sandbox.big__preview_x")
    assert e.sql == ["CREATE OR REPLACE TABLE sandbox.big__preview_x SHALLOW CLONE main.s.big "
                     "TBLPROPERTIES ('delta.autoOptimize.autoCompact' = 'false')"]


def test_clone_falls_back_when_properties_are_refused():
    e = Exec(refuse_props=True)
    DatabricksBackend.clone(e, "main.s.big", "sandbox.c")
    assert e.sql == ["CREATE OR REPLACE TABLE sandbox.c SHALLOW CLONE main.s.big"]
