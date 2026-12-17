"""Check a change that already happened, using Delta table history.

``check_change`` answers "what did my last pipeline run do to this table?": it finds the
data change in ``DESCRIBE HISTORY``, makes two shallow clones (the version before and the
version after), diffs them, runs lineage and policy, and returns the assessment with the
``RESTORE`` statement that undoes the change. The table itself is only read.
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

from bricksentry import governed

if TYPE_CHECKING:  # pragma: no cover
    from bricksentry.assess import Bricksentry
    from bricksentry.models import Assessment

# Operations that change rows. OPTIMIZE, VACUUM, ZORDER, SET TBLPROPERTIES ... do not.
DATA_OPS = frozenset({
    "WRITE", "MERGE", "UPDATE", "DELETE", "TRUNCATE", "STREAMING UPDATE",
    "CREATE OR REPLACE TABLE AS SELECT", "REPLACE TABLE AS SELECT", "CREATE TABLE AS SELECT",
    "COPY INTO", "RESTORE",
})

# Maintenance that a RESTORE doesn't meaningfully undo. Anything else that isn't a data
# change (RENAME COLUMN, SET TBLPROPERTIES, ADD COLUMNS, constraints ...) is undone by a
# RESTORE too, so the rollback warning lists it.
MAINTENANCE_OPS = frozenset({
    "OPTIMIZE", "VACUUM START", "VACUUM END", "ANALYZE", "COMPUTE STATISTICS", "FSCK", "REORG",
})

_NAME = re.compile(r"[A-Za-z0-9_]+(\.[A-Za-z0-9_]+){1,2}")


class NoChangeError(ValueError):
    """There is no data change to check (nothing in the history window)."""


@dataclass
class Change:
    """The change being checked: ``base_version`` -> ``version``."""

    table: str
    version: int
    base_version: int
    operation: str
    timestamp: str
    versions: list[int]  # every data-changing version folded into this check
    # Data changes committed after ``version``: restoring to ``base_version`` undoes them too.
    newer: list[dict[str, Any]] = field(default_factory=list)
    # Table changes that aren't data (renamed columns, properties, constraints) after ``version``:
    # a RESTORE undoes these too.
    newer_other: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "table": self.table,
            "version": self.version,
            "base_version": self.base_version,
            "operation": self.operation,
            "timestamp": self.timestamp,
            "versions": self.versions,
            "newer_changes": self.newer,
            "newer_table_changes": self.newer_other,
        }


# Table changes known to leave every row as it was. Anything not listed here or in
# MAINTENANCE_OPS counts as a data change, so an operation bricksentry doesn't know (CLONE,
# CREATE OR REPLACE TABLE without AS SELECT, CONVERT, DROP COLUMNS, a new Delta operation...)
# is checked rather than skipped.
METADATA_OPS = frozenset({
    "CREATE TABLE", "SET TBLPROPERTIES", "UNSET TBLPROPERTIES", "ADD CONSTRAINT", "DROP CONSTRAINT",
    "ADD COLUMNS", "CHANGE COLUMN", "RENAME COLUMN", "UPGRADE PROTOCOL", "CLUSTER BY", "ALTER COLUMN",
    "SET COLUMN COMMENT", "ADD FEATURE", "DROP FEATURE", "UPGRADE UNIFORM", "DOMAIN METADATA CLEANUP",
    "ROW TRACKING BACKFILL", "ROW TRACKING UNBACKFILL", "SET TABLE COMMENT", "SET OWNER",
})


def is_data_op(operation: Any) -> bool:
    op = str(operation or "").strip().upper()
    if not op:
        return False
    return op in DATA_OPS or (op not in MAINTENANCE_OPS and op not in METADATA_OPS)


def newer_data_changes(history: list[dict[str, Any]], version: int) -> list[dict[str, Any]]:
    """Data changes committed after ``version``, oldest first (OPTIMIZE, VACUUM ... left out)."""
    out = []
    for h in history:
        v = h.get("version")
        if v is None or int(v) <= version or not is_data_op(h.get("operation")):
            continue
        out.append({"version": int(v), "operation": str(h.get("operation")), "timestamp": str(h.get("timestamp") or "")})
    return sorted(out, key=lambda h: h["version"])


def newer_table_changes(history: list[dict[str, Any]], version: int) -> list[dict[str, Any]]:
    """Changes after ``version`` that aren't data or maintenance, oldest first: RENAME COLUMN,
    SET TBLPROPERTIES, ADD COLUMNS, constraints... A RESTORE undoes these too."""
    out = []
    for h in history:
        v = h.get("version")
        op = str(h.get("operation") or "").strip().upper()
        if v is None or int(v) <= version or is_data_op(op) or op in MAINTENANCE_OPS or not op:
            continue
        out.append({"version": int(v), "operation": str(h.get("operation")), "timestamp": str(h.get("timestamp") or "")})
    return sorted(out, key=lambda h: h["version"])


def vacuum_warning(history: list[dict[str, Any]], base_version: int, table: str = "the table") -> str | None:
    """A warning when VACUUM ran after ``base_version``: it may have deleted the files that
    version needs, and then ``RESTORE ... VERSION AS OF`` fails. None when it didn't run."""
    runs = []
    for h in history or []:
        try:
            v = int(h.get("version"))  # type: ignore[arg-type]
        except Exception:
            continue
        if v > base_version and str(h.get("operation") or "").upper().startswith("VACUUM"):
            runs.append(v)
    if not runs:
        return None
    return (f"VACUUM ran on this table after v{base_version} (v{max(runs)}). If it removed the files of "
            f"v{base_version}, this RESTORE fails; test it with SELECT COUNT(*) FROM {table} VERSION AS OF "
            f"{base_version} before relying on it.")


def rollback_warning(change: Change, max_listed: int = 3) -> str | None:
    """The warning to show next to the RESTORE when newer changes exist, else None."""
    if not change.newer:
        if not change.newer_other:
            return None
        listed = ", ".join(f"v{h['version']} ({h['operation']})" for h in change.newer_other[-max_listed:][::-1])
        more = len(change.newer_other) - max_listed
        if more > 0:
            listed += f" and {more} more"
        return (f"Newer table changes exist: {listed}. Restoring to v{change.base_version} also undoes "
                f"{'it' if len(change.newer_other) == 1 else 'them'}; re-apply after restoring, or fix forward instead.")
    listed = ", ".join(
        f"v{h['version']} ({h['operation']}{', ' + h['timestamp'] if h['timestamp'] else ''})"
        for h in change.newer[-max_listed:][::-1])
    more = len(change.newer) - max_listed
    if more > 0:
        listed += f" and {more} more"
    n = len(change.newer)
    text = (f"Newer data changes exist: {listed}. Restoring to v{change.base_version} also undoes "
            f"{'it' if n == 1 else 'them'}. Re-run {'that write' if n == 1 else 'those writes'} after "
            "restoring, or fix forward instead.")
    if change.newer_other:
        others = ", ".join(f"v{h['version']} ({h['operation']})" for h in change.newer_other[-max_listed:][::-1])
        text += f" It also undoes these table changes: {others}."
    return text


def _ts(value: Any) -> datetime | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        dt = value
    else:
        s = str(value).strip().replace("Z", "+00:00")
        if s.isdigit():  # epoch millis, as Databricks job dynamic values give
            return datetime.fromtimestamp(int(s) / 1000, tz=timezone.utc)
        try:
            dt = datetime.fromisoformat(s.replace(" ", "T", 1))
        except ValueError:
            raise ValueError(f"not a timestamp: {value!r} (use ISO 8601, e.g. 2026-11-11T09:00:00Z)") from None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def pick_change(
    table: str,
    history: list[dict[str, Any]],
    version: int | None = None,
    since: Any = None,
) -> Change:
    """Choose what to compare from ``DESCRIBE HISTORY`` rows (newest first or any order).

    - ``version``: check exactly that version against the one before it.
    - ``since``: everything after that time, as one change: from the last version committed
      before ``since`` to the newest data change. Use the job's start time to check all a run did.
    - neither: the newest data change against the version before it.
    """
    rows = sorted(
        ({**h, "version": int(h["version"])} for h in history if h.get("version") is not None),
        key=lambda h: h["version"],
        reverse=True,
    )
    if not rows:
        raise NoChangeError(f"{table} has no Delta history.")
    by_version = {h["version"]: h for h in rows}

    if version is not None:
        if version < 1:
            raise NoChangeError("Version 0 is the table's creation; there is nothing before it to compare with.")
        h = by_version.get(version)
        return Change(table, version, version - 1, str((h or {}).get("operation") or "?"),
                      str((h or {}).get("timestamp") or ""), [version])

    data = [h for h in rows if is_data_op(h.get("operation")) and h["version"] > 0]
    if since is not None and since != "":
        start = _ts(since)
        after = [h for h in data if (_ts(h.get("timestamp")) or start) >= start]
        if not after:
            raise NoChangeError(f"No data change to {table} since {since}.")
        newest, oldest = after[0], after[-1]
        ops = sorted({str(h.get("operation")) for h in after})
        return Change(table, newest["version"], oldest["version"] - 1,
                      ops[0] if len(ops) == 1 else " + ".join(ops),
                      str(newest.get("timestamp") or ""), [h["version"] for h in reversed(after)])

    if not data:
        raise NoChangeError(
            f"No data change in the last {len(rows)} versions of {table} "
            "(only maintenance such as OPTIMIZE or VACUUM, or table settings). Pass a version to check a specific one.")
    h = data[0]
    return Change(table, h["version"], h["version"] - 1, str(h.get("operation")),
                  str(h.get("timestamp") or ""), [h["version"]])


def _scratch_name(schema: str, table: str, version: int, run: str) -> str:
    short = re.sub(r"[^A-Za-z0-9_]", "_", table.split(".")[-1])[:40]
    return f"{schema}.bs_check_{short}_v{version}_{run}"


def _missing_catalog(e: Exception) -> bool:
    m = str(e).upper()
    return any(k in m for k in ("NO_SUCH_CATALOG", "CATALOG_NOT_FOUND", "CATALOG DOES NOT EXIST"))


def _ensure_scratch(db: Any, schema: str) -> None:
    try:
        db.ensure_schema(schema)
    except Exception as e:
        if _missing_catalog(e):
            where = f"catalog {schema.split('.')[0]!r}" if "." in schema else "the default catalog"
            raise RuntimeError(
                f"The scratch schema {schema} is in {where}, which doesn't exist in this "
                "workspace or you can't use it. Set the scratch schema (sandbox_schema, or --scratch-schema in a "
                "job) to catalog.schema in a catalog you can create tables in.") from None
        raise


_NOT_FOUND = re.compile(
    r"TABLE_OR_VIEW_NOT_FOUND|cannot be found|does not exist|not found|no such table", re.IGNORECASE)


def _read_history(db: Any, table: str, limit: int) -> list[dict[str, Any]]:
    """DESCRIBE HISTORY, with a one-line message for the common mistakes instead of the
    engine's full error (which echoes the SQL and adds unrelated hints)."""
    try:
        return db.history(table, limit)
    except Exception as e:
        msg = str(e)
        if _NOT_FOUND.search(msg):
            raise ValueError(
                f"Table {table} not found. Check the catalog, schema and table name (they must match "
                "Unity Catalog exactly) and that you have SELECT on it.") from None
        if "PERMISSION_DENIED" in msg or "INSUFFICIENT_PERMISSIONS" in msg:
            raise ValueError(
                f"No permission to read {table}: check-last-change needs SELECT on the table "
                "(and its Delta history).") from None
        first = (msg.strip().splitlines() or [type(e).__name__])[0][:300]
        raise RuntimeError(f"Could not read the history of {table}: {first}") from None


MAX_INTERMEDIATE = 20  # versions in between that get every check
MAX_ROWS_ONLY = 200  # older ones that get the row count and totals (one scan each)


INTERMEDIATE_ROW_DROP_PCT = 1.0  # as the default row-loss rule
INTERMEDIATE_TOTAL_MOVE_PCT = 5.0  # as the default numeric-total-moved rule
MAX_INTERMEDIATE_MEASURES = 20


def _version_profile(db, table: str, version: int, measures: list[str]) -> tuple[int, dict[str, float | None]]:
    """(rows, {measure: total}) of ``table`` at ``version``."""
    q = db.quote
    sums = "".join(f", SUM({q(c)}) AS {q('s' + str(i))}" for i, c in enumerate(measures))
    r = db.query(f"SELECT COUNT(*) AS n{sums} FROM {db.at_version(table, version)}")[0]
    out = {}
    for i, c in enumerate(measures):
        v = r.get(f"s{i}")
        out[c] = None if v is None else float(v)
    return int(r.get("n") or 0), out


def _outside(v: float, a: float, b: float, pct: float) -> bool:
    """Is ``v`` further than ``pct`` percent outside the range between ``a`` and ``b``?"""
    lo, hi = min(a, b), max(a, b)
    slack = pct / 100.0 * max(abs(a), abs(b), 1e-9)
    return v < lo - slack or v > hi + slack


def _check_intermediate(db, table: str, keys: list[str], change: Change, a: Assessment,
                        measures_cfg: list[str] | str | None = None) -> None:
    """With ``since``, several versions are compared as one change (first against last), so a bad
    version in between nets out of the result though readers saw it. For each version in between,
    count duplicate and NULL keys, rows and the totals of measure columns, and ask a human if any
    was worse than both ends of the window: more duplicate or NULL keys than before the run, fewer
    rows than either end, or a total outside the range of the two ends.

    The newest ``MAX_INTERMEDIATE`` versions get every check. Older ones get the row count and
    totals (one scan each, no grouping), up to ``MAX_ROWS_ONLY``, so harmless commits added after a
    bad version can't push it out of reach. Versions beyond that aren't read at all: needs_human."""
    from bricksentry.diff import _key_stats
    from bricksentry.measures import is_measure
    from bricksentry.models import RuleHit, Verdict

    between = [v for v in change.versions if v != change.version]
    if not between or not a.tables:
        return
    t = a.tables[0]
    checked, older = between[-MAX_INTERMEDIATE:], between[:-MAX_INTERMEDIATE]
    rows_only, skipped = older[-MAX_ROWS_ONLY:], older[:-MAX_ROWS_ONLY]
    try:
        cols = db.columns_at(table, change.base_version)
        measures = [c for c, ty in cols.items() if db.is_numeric(ty) and is_measure(c, keys, measures_cfg)]
        measures = measures[:MAX_INTERMEDIATE_MEASURES]
        _, nk0, dk0 = _key_stats(db, table, keys, change.base_version)
        n0, s0 = _version_profile(db, table, change.base_version, measures)
        n1, s1 = _version_profile(db, table, change.version, measures)
        bad = []
        for v in rows_only + checked:
            why = []
            if v in checked:
                _, nk, dk = _key_stats(db, table, keys, v)
                if dk > dk0:
                    why.append(f"{dk:,} duplicate key(s)")
                if nk > nk0:
                    why.append(f"{nk:,} NULL-key row(s)")
            n, sv = _version_profile(db, table, v, measures)
            if n < min(n0, n1) - INTERMEDIATE_ROW_DROP_PCT / 100.0 * max(n0, n1, 1):
                why.append(f"{n:,} rows (v{change.base_version} had {n0:,}, v{change.version} has {n1:,})")
            for c in measures:
                x, lo, hi = sv.get(c), s0.get(c), s1.get(c)
                if x is not None and lo is not None and hi is not None and _outside(x, lo, hi, INTERMEDIATE_TOTAL_MOVE_PCT):
                    why.append(f"sum({c}) {x:,.6g} (v{change.base_version} {lo:,.6g}, v{change.version} {hi:,.6g})")
            if why:
                bad.append(f"v{v}: {', '.join(why)}")
    except Exception as e:  # pragma: no cover - a failed read is reported, not hidden
        first = str(e).strip().splitlines()[0][:200] if str(e).strip() else type(e).__name__
        bad, note = [], f"Versions in between ({', '.join(f'v{v}' for v in between)}) couldn't be checked: {first}"
        t.hits.append(RuleHit("intermediate-versions", Verdict.NEEDS_HUMAN, t.table, note))
    else:
        if bad:
            t.hits.append(RuleHit(
                "intermediate-versions", Verdict.NEEDS_HUMAN, t.table,
                f"a version in between was worse than both ends of the window ({'; '.join(bad[:10])}"
                f"{f'; and {len(bad) - 10} more' if len(bad) > 10 else ''}). The final table "
                "may be fine, but readers could have seen these versions."))
        note = (f"Versions in between ({_span(checked)}) were checked for duplicate and NULL "
                "keys, row count and measure totals; other changes in them aren't compared.")
        if rows_only:
            note += f" Older versions ({_span(rows_only)}) were checked for row count and measure totals only."
        if skipped:
            note += f" {len(skipped)} older version(s) in the window weren't checked."
    if t.diff is not None:
        t.diff.notes.append(note)
    if t.hits and t.hits[-1].rule == "intermediate-versions":
        t.verdict = Verdict.worst([t.verdict, Verdict.NEEDS_HUMAN])
    if skipped:
        # Nothing at all was read for these: a bad version can hide there, so a person looks.
        t.hits.append(RuleHit(
            "intermediate-versions-unchecked", Verdict.NEEDS_HUMAN, t.table,
            f"{len(skipped)} of the {len(between)} versions in between ({_span(skipped)}) weren't read; "
            f"only the last {MAX_INTERMEDIATE + MAX_ROWS_ONLY:,} are. Narrow the window with --since to check them."))
        t.verdict = Verdict.worst([t.verdict, Verdict.NEEDS_HUMAN])
    elif rows_only:
        # Not silent: a pass would read as "every check ran on every version".
        t.hits.append(RuleHit(
            "intermediate-versions-unchecked", Verdict.WARN, t.table,
            f"{len(rows_only)} of the {len(between)} versions in between ({_span(rows_only)}) were checked for "
            f"row count and measure totals only, not duplicate or NULL keys; the last {MAX_INTERMEDIATE} get "
            "every check. Narrow the window with --since to check them fully."))
        t.verdict = Verdict.worst([t.verdict, Verdict.WARN])
    a.verdict = Verdict.worst([x.verdict for x in a.tables])


def _span(versions: list[int]) -> str:
    if len(versions) <= 3:
        return ", ".join(f"v{v}" for v in versions)
    return f"v{versions[0]}..v{versions[-1]}"


# Schema operations that can take a column away under its old name.
_COLUMN_GONE_OPS = ("RENAME COLUMN", "CHANGE COLUMN", "DROP COLUMNS", "REPLACE COLUMNS")


def _check_key_still_there(db, table: str, keys: list[str], history: list[dict[str, Any]], change: Change,
                           a: Assessment) -> None:
    """A key column renamed or dropped by a schema change (RENAME COLUMN counts as a setting, not
    a data change, so the diff never sees it) breaks every join on the key: block, as a CTAS
    that drops the key does."""
    from bricksentry.models import RuleHit, Verdict

    if not a.tables or any(h.rule == "key-column-removed" for h in a.tables[0].hits):
        return
    try:
        cols = {c.lower() for c in db.columns_at(table, None)}
    except Exception:
        return
    gone = [k for k in keys if k.lower() not in cols]
    if not gone:
        return
    ops = [f"v{h.get('version')} {str(h.get('operation') or '').upper()}" for h in history
           if str(h.get("operation") or "").upper() in _COLUMN_GONE_OPS]
    where = f" ({', '.join(ops[:3])})" if ops else ""
    t = a.tables[0]
    t.hits.append(RuleHit(
        "key-column-removed", Verdict.BLOCK, t.table,
        f"key column(s) {', '.join(gone)} are no longer in {table}{where}: rows can't be matched on them, and "
        "anything that joins on them breaks. If the rename was intended, update the keys in bricksentry.yml."))
    t.verdict = Verdict.BLOCK
    a.verdict = Verdict.worst([x.verdict for x in a.tables])


def check_change(
    sentry: Bricksentry,
    table: str,
    keys: list[str] | None = None,
    version: int | None = None,
    since: Any = None,
    sample_pct: float | None = None,
    history_limit: int = 50,
) -> tuple[Assessment, Change]:
    """Assess a change that already landed in ``table``. See the module docstring."""
    db = sentry.backend
    if not db.supports_time_travel:
        raise NotImplementedError(
            f"check-last-change needs Delta table history; the {db.name} backend has none. "
            "Use the databricks backend.")
    if not _NAME.fullmatch(table):
        raise ValueError(f"table must be schema.table or catalog.schema.table; got {table!r}")

    what = governed.describe(db, table)
    if what:
        raise ValueError(governed.check_message(table, what))
    history = _read_history(db, table, history_limit)
    change = pick_change(table, history, version=version, since=since)
    keys = keys or sentry.config.spec(table).keys or db.primary_key(table)
    if not keys:
        raise ValueError(
            f"No key columns for {table}: set tables.{table}.keys in bricksentry.yml, pass --key, "
            "or add a PRIMARY KEY constraint to the table.")

    scratch = sentry.config.sandbox_schema
    # Unique per check, so two checks of the same table at the same time (two jobs, or a job
    # and a notebook) never drop each other's clones.
    run = uuid.uuid4().hex[:8]
    base = _scratch_name(scratch, table, change.base_version, run)
    cand = _scratch_name(scratch, table, change.version, run)
    _ensure_scratch(db, scratch)
    try:
        for target, v in ((base, change.base_version), (cand, change.version)):
            try:
                db.clone_version(table, target, v)
            except Exception as e:
                what = governed.from_error(e)
                if what:
                    raise ValueError(governed.check_message(table, what)) from None
                raise RuntimeError(
                    f"Could not read version {v} of {table}: its files may have been removed by VACUUM, "
                    f"or you may lack CREATE TABLE on {scratch}. ({str(e).strip()[:300]})") from None
        from bricksentry.diff import KeyColumnRemoved

        try:
            d = sentry.diff(base, cand, keys=list(keys), table=table, sample_pct=sample_pct)
        except KeyColumnRemoved as e:
            a = sentry.assess([table], errors={table: e})
        else:
            a = sentry.assess([table], diffs={table: d})
            _check_intermediate(db, table, list(keys), change, a, sentry.config.spec(table).measures)
        _check_key_still_there(db, table, list(keys), history, change, a)
    finally:
        for t in (base, cand):
            try:
                db.drop(t)
            except Exception:  # pragma: no cover - best effort cleanup
                pass

    # The change already happened, so undoing it means going back to the version before it.
    # That also undoes anything written after it, so read the history again (writes may have
    # landed while the check ran) and warn about newer data changes next to the RESTORE.
    try:
        latest = db.history(table, history_limit)
    except Exception:  # pragma: no cover - keep the first read if a second one fails
        latest = history
    change.newer = newer_data_changes(latest, change.version)
    change.newer_other = newer_table_changes(latest, change.version)
    warning = rollback_warning(change)
    vacuum = vacuum_warning(latest, change.base_version, db.qualified(table))
    if vacuum:
        warning = f"{warning} {vacuum}" if warning else vacuum
    undo = f"RESTORE TABLE {db.qualified(table)} TO VERSION AS OF {change.base_version}"
    for t in a.tables:
        t.rollback = undo
        t.rollback_warning = warning
        t.summary = f"v{change.base_version} -> v{change.version} ({change.operation}): {t.summary}"
    sentry._save(a)
    return a, change
