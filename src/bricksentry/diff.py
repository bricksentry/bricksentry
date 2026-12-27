"""Key-based data diff, pushed down to the engine as SQL.

Compares a *base* table (what production has now) with a *candidate* table
(what the change produces) on primary-key columns and reports:

* schema changes (added / removed / type-changed columns)
* row counts, added / removed / changed / unchanged rows
* per-column change counts, null counts and numeric sums
* duplicate keys on either side
* sample changed values per column
* segment attribution ("most changes are in region = APAC")

Sampling uses a hash on the keys, so both sides sample the same keys. The hash is
salted with a number chosen for each diff, so which keys fall in the sample can't be
predicted (and a change can't be placed outside it on purpose).
"""

from __future__ import annotations

import math
import re
import secrets
from typing import Any

from bricksentry.backends.base import Backend
from bricksentry.models import ColumnChange, SchemaChange, Segment, TableDiff

MAX_SAMPLE_COLUMNS = 10


class DiffError(ValueError):
    pass


class KeyColumnRemoved(DiffError):
    """The candidate lost a key column the base has: rows can't be matched, and readers that
    join on it break. Assessments turn this into a ``block``."""

    def __init__(self, message: str, columns: list[str], reason: str | None = None):
        super().__init__(message)
        self.columns = columns
        # the rule hit's text; None = "the change removes key column(s) ..."
        self.reason = reason


def _new_sample_salt() -> int | None:
    """A fresh salt for one sampled diff (tests replace this to get a fixed sample)."""
    return secrets.randbelow(2**31 - 1) + 1


def diff_tables(
    backend: Backend,
    base: str,
    candidate: str,
    keys: list[str],
    *,
    table: str | None = None,
    sample_pct: float | None = None,
    segment_by: list[str] | None = None,
    max_samples: int = 5,
    columns: list[str] | None = None,
    sample_guard: bool = True,
    float_tolerance: float | None = None,
    base_version: int | None = None,
) -> TableDiff:
    """Diff ``base`` against ``candidate``.

    ``base_version``: read ``base`` at this Delta version instead of its current one (a
    preview passes the version it cloned, so a commit made meanwhile isn't mixed in).

    With ``sample_pct``, only a hash sample of keys is compared. ``sample_guard``
    (on by default) then checks the whole table: if the sample shows no change but a
    full-table checksum differs, or the full tables have duplicate or NULL keys, or a
    row-count change the sample doesn't account for, the diff re-runs on every row.
    """
    # Pin both tables to the Delta version they have now, and read every query at that
    # version: a table rewritten while the diff runs must not mix two states into one
    # result. Tables without versions (views, DuckDB) are read as they are.
    seen = {base: base_version if base_version is not None else backend.current_version(base),
            candidate: backend.current_version(candidate)}
    # Reading the schema at the pinned version doubles as the "can it time travel?"
    # probe (one query, not two); objects that refuse VERSION AS OF are read unpinned.
    pins: dict[str, int | None] = {}
    known_cols: dict[str, dict[str, str]] = {}
    for t, v in seen.items():
        pins[t] = None
        if v is not None:
            try:
                known_cols[t] = backend.columns_at(t, v, strict=True)
                pins[t] = v
            except Exception:
                if t == base and base_version is not None:
                    raise RuntimeError(f"couldn't read {base} at version {base_version}, the version the preview "
                                       "cloned, so the change can't be compared with it") from None
    # Column masks and row filters (Unity Catalog) change what bricksentry's identity
    # reads: a masked column can look unchanged while every value changed, and a row
    # filter hides rows from the counts. Neither can be verified, so both are reported.
    prot = backend.protections([base, candidate])
    masked = {c: "masked" for p in prot.values() for c in p.get("masked", [])}
    filtered = [role for role, t in (("base", base), ("candidate", candidate)) if prot.get(t, {}).get("row_filter")]
    salt = _new_sample_salt() if sample_pct else None
    d = _diff(backend, base, candidate, keys, table=table, sample_pct=sample_pct,
              segment_by=segment_by, max_samples=max_samples, columns=columns, pins=pins,
              float_tolerance=float_tolerance, masked=masked, known_cols=known_cols, sample_salt=salt)
    if filtered:
        d.row_filtered = filtered
        d.notes.append(
            f"A row filter is set on the {' and '.join(filtered)} table: the diff only sees the rows bricksentry's "
            "identity is allowed to read, so counts may be incomplete. The check asks a human."
        )
    d = _finish(backend, d, base, candidate, keys, pins, table=table, sample_pct=sample_pct,
                segment_by=segment_by, max_samples=max_samples, columns=columns, sample_guard=sample_guard,
                float_tolerance=float_tolerance, masked=masked, known_cols=known_cols)
    _note_moves(backend, d, base, candidate, seen, pins)
    return d




def _finish(backend, d, base, candidate, keys, pins, *, table, sample_pct, segment_by, max_samples, columns,
            sample_guard, float_tolerance, masked=None, known_cols=None):
    # Re-check the whole table whenever the sample shows no row changes, even if the
    # schema changed: a retyped column can still hide changed values outside the sample.
    rows_look_unchanged = d.added_rows == 0 and d.removed_rows == 0 and d.changed_rows == 0
    if not (sample_pct and sample_guard):
        if d.sampled_pct:
            d.notes.append(_sample_counts_note(d))
        return d
    if rows_look_unchanged:
        cols = list(d.keys) + [c.column for c in d.columns]
        try:
            full = _full_fingerprints(backend, base, candidate, cols, pins, (known_cols or {}).get(base))
        except Exception:  # can't checksum the whole table: compare every row instead
            full = ("unknown", "different")
        if full is None or full[0] == full[1]:
            return d
        why = f"The {sample_pct:g}% sample showed no row changes, but the full tables differ"
    else:
        # The sample shows changes. That alone used to end the check, so one change inside
        # the sample hid anything outside it. Check what the sample can't stand in for on
        # the whole table: duplicate and NULL keys, and the change in row count.
        try:
            why = _sample_misses(backend, d, base, candidate, keys, pins, float(sample_pct))
        except Exception as e:  # can't check the whole table cheaply: compare every row instead
            first = str(e).strip().splitlines()[0][:200] if str(e).strip() else type(e).__name__
            why = f"The full-table check of the {sample_pct:g}% sample failed ({first})"
        if why is None:
            d.notes.append(_sample_counts_note(d))
            return d
    full_d = _diff(backend, base, candidate, keys, table=table, sample_pct=None,
                   segment_by=segment_by, max_samples=max_samples, columns=columns, pins=pins,
                   float_tolerance=float_tolerance, masked=masked, known_cols=known_cols)
    full_d.sample_note = f"{why}, so the diff was re-run on all rows."
    return full_d


def _key_stats(backend: Backend, table: str, keys: list[str], pin: int | None) -> tuple[int, int, int]:
    """(rows, rows with a NULL key, keys that appear more than once) over the whole table."""
    q = backend.quote
    ref = backend.at_version(table, pin)
    kc = ", ".join(q(k) for k in keys)
    any_null = " OR ".join(f"{q(k)} IS NULL" for k in keys)
    r = backend.query(f"SELECT COUNT(*) AS n, SUM(CASE WHEN {any_null} THEN 1 ELSE 0 END) AS nk FROM {ref}")[0]
    dk = backend.scalar(f"SELECT COUNT(*) AS n FROM (SELECT {kc} FROM {ref} GROUP BY {kc} HAVING COUNT(*) > 1) d")
    return int(r.get("n") or 0), int(r.get("nk") or 0), int(dk or 0)


def _sample_misses(backend: Backend, d: TableDiff, base: str, candidate: str, keys: list[str],
                   pins: dict, pct: float) -> str | None:
    """Why a sampled diff that shows changes can't stand for the whole table, or None if it can."""
    pins = pins or {}
    n_b, nk_b, dk_b = _key_stats(backend, base, keys, pins.get(base))
    n_c, nk_c, dk_c = _key_stats(backend, candidate, keys, pins.get(candidate))
    if dk_c > dk_b and not d.duplicate_keys_candidate > d.duplicate_keys_base:
        return f"The {pct:g}% sample showed no new duplicate keys, but the full candidate table has {dk_c:,}"
    if nk_c > nk_b and not d.null_keys_candidate > d.null_keys_base:
        return f"The {pct:g}% sample showed no new NULL keys, but the full candidate table has {nk_c:,}"
    # The sample's net row change, scaled up, should match the full tables' within sampling
    # error (about 4 standard deviations of a Poisson count, scaled).
    scale = 100.0 / pct if pct > 0 else 1.0
    seen = d.added_rows + d.removed_rows
    expected = (d.added_rows - d.removed_rows) * scale
    allowed = 4.0 * scale * math.sqrt(seen + 1) + 1.0
    actual = n_c - n_b
    if abs(actual - expected) > allowed:
        return (f"The {pct:g}% sample suggests a row-count change of about {round(expected):+,}, but the full tables "
                f"changed by {actual:+,} rows")
    # The sample stands. Its duplicate and NULL-key counts would undercount the whole table
    # ("15 duplicate keys" when there are 200), and the exact counts are already known.
    if (dk_b, dk_c, nk_b, nk_c) != (d.duplicate_keys_base, d.duplicate_keys_candidate,
                                    d.null_keys_base, d.null_keys_candidate):
        d.duplicate_keys_base, d.duplicate_keys_candidate = dk_b, dk_c
        d.null_keys_base, d.null_keys_candidate = nk_b, nk_c
        d.notes.append("Duplicate-key and NULL-key counts are for the whole table, not the sample.")
    return None


def _sample_counts_note(d: TableDiff) -> str:
    """Say plainly that the row counts are the sample's, with a scaled estimate."""
    pct = float(d.sampled_pct or 0)
    if d.added_rows == 0 and d.removed_rows == 0 and d.changed_rows == 0:
        return (f"No row changes in the {pct:g}% key sample. The rest of the table wasn't compared "
                "(sample_guard is off), so changes outside the sample can't be ruled out.")
    scale = 100.0 / pct if pct > 0 else 1.0
    parts = [f"{round(n * scale):,} {what}" for n, what in
             ((d.added_rows, "added"), (d.removed_rows, "removed"), (d.changed_rows, "changed")) if n]
    return (f"Row counts are from a {pct:g}% key sample, not the whole table. Scaled to the whole table that is "
            f"roughly {', '.join(parts)} (an estimate; run without sample_pct for exact counts).")


def _maintenance_only(backend: Backend, table: str, v_from: int, v_to: int) -> bool:
    try:
        return bool(backend.data_unchanged_between(table, v_from, v_to))
    except Exception:
        return False


def _note_moves(backend: Backend, d: TableDiff, base: str, candidate: str, seen: dict, pins: dict) -> None:
    """After the diff: did either table get a new version while it ran? The numbers are
    still right for the pinned versions; a moved candidate means the result may no longer
    describe what will ship, which the policy treats as needs_human."""
    for role, tbl in (("base", base), ("candidate", candidate)):
        v = seen.get(tbl)
        if v is None:
            continue
        if role == "base" and pins.get(tbl) is not None:
            continue  # a pinned base can move freely: every query read its pinned version
        now = backend.current_version(tbl)
        if now is not None and now != v and _maintenance_only(backend, tbl, v, now):
            d.notes.append(
                f"The {role} table {tbl} got maintenance commits (such as OPTIMIZE or auto-compaction) while it "
                f"was being checked (version {v} -> {now}); they don't change any rows, so the results stand."
            )
            continue
        if now is not None and now != v:
            d.moved_during_check.append(role)
            if pins.get(tbl) is not None:
                what = f"These results are for version {v}."
            else:  # couldn't pin: the queries may have read two versions
                what = "It couldn't be pinned to one version, so these results may mix both."
                d.moved_during_check.append("unpinned")  # the numbers themselves may be wrong
            d.notes.append(
                f"The {role} table {tbl} changed while it was being checked (version {v} -> {now}). {what}"
                + (" Re-run the check." if role == "candidate" or pins.get(tbl) is None else "")
            )
    if pins.get(base) is not None or pins.get(candidate) is not None:
        d.pinned_versions = {"base": pins.get(base), "candidate": pins.get(candidate)}


def _full_fingerprints(backend: Backend, base: str, candidate: str, cols: list[str], pins: dict | None = None,
                       types: dict[str, str] | None = None):
    """(rows, checksum) for each table over all rows, or None if unsupported."""
    agg = backend.row_checksum(cols, types or backend.columns_at(base, (pins or {}).get(base)))
    if agg is None:
        return None

    def fp(tbl: str):
        r = backend.query(f"SELECT COUNT(*) AS n, {agg} AS h FROM {backend.at_version(tbl, (pins or {}).get(tbl))}")[0]
        return int(r.get("n") or 0), str(r.get("h"))

    return fp(base), fp(candidate)


def _diff(
    backend: Backend,
    base: str,
    candidate: str,
    keys: list[str],
    *,
    table: str | None,
    sample_pct: float | None,
    segment_by: list[str] | None,
    max_samples: int,
    columns: list[str] | None,
    pins: dict | None = None,
    float_tolerance: float | None = None,
    masked: dict[str, str] | None = None,
    known_cols: dict[str, dict[str, str]] | None = None,
    sample_salt: int | None = None,
) -> TableDiff:
    if not keys:
        raise DiffError(
            f"No key columns for {table or base}. Add `keys:` for it in bricksentry.yml "
            "(or pass --key) so rows can be matched."
        )
    q = backend.quote
    pins = pins or {}

    retyped_keys: list[str] = []
    retyped_as: dict[str, str] = {}  # retyped column -> the type both sides are read as

    def ref(tbl: str) -> str:
        if not retyped_keys:
            return backend.at_version(tbl, pins.get(tbl))
        sel = ", ".join(f"{_as_common(backend, q(c), retyped_as[c])} AS {q(c)}" if c in retyped_keys else q(c)
                        for c in (b_cols if tbl == base else c_cols))
        return f"(SELECT {sel} FROM {backend.at_version(tbl, pins.get(tbl))})"

    known_cols = known_cols or {}
    b_cols = known_cols.get(base) or backend.columns_at(base, pins.get(base))
    c_cols = known_cols.get(candidate) or backend.columns_at(candidate, pins.get(candidate))

    keys = [_resolve(k, b_cols) for k in keys]  # `ID` finds `id`, as the engine would
    missing = [k for k in keys if k not in b_cols or _resolve(k, c_cols) not in c_cols]
    removed_keys = [k for k in missing if k in b_cols]
    if removed_keys and len(removed_keys) == len(missing):
        raise KeyColumnRemoved(
            f"The change removes key column(s) {removed_keys} from {table or base}: rows can't be matched, "
            "and anything that joins on them breaks.", removed_keys)
    gone = [k for k in missing if k not in b_cols and _resolve(k, c_cols) not in c_cols]
    if gone and len(gone) == len(missing):
        # On neither side: renamed or dropped before this change (or a key mistyped in
        # bricksentry.yml). Rows still can't be matched, so it gets a verdict, not an error.
        raise KeyColumnRemoved(
            f"Key column(s) {gone} aren't in {table or base}: renamed or dropped earlier, or misnamed in "
            "bricksentry.yml. Rows can't be matched; if the key was renamed on purpose, update its keys.",
            gone, reason=f"key column(s) {', '.join(gone)} aren't in the table (renamed or dropped?)")
    if missing:
        raise DiffError(f"Key column(s) {missing} not present in both {base} and {candidate}")

    schema = SchemaChange(
        added={k: v for k, v in c_cols.items() if k not in b_cols},
        removed={k: v for k, v in b_cols.items() if k not in c_cols},
        type_changed={
            k: (b_cols[k], c_cols[k]) for k in b_cols if k in c_cols and b_cols[k] != c_cols[k]
        },
    )
    # A key column whose type changed (DATE -> STRING, say) can't be joined as it is: the engine
    # casts one side to the other's type and can fail. Both sides read such keys as text (see ref()).
    # Between two number types (DECIMAL(12,2) -> DECIMAL(14,4), DECIMAL -> BIGINT, INT -> DOUBLE) both
    # sides are read as one number type instead, so 1.25 and 1.2500 are the same value, not new text.
    for c in schema.type_changed:
        retyped_as[c] = _common_number_type(b_cols[c], c_cols[c]) or backend.string_type
    retyped_keys.extend(k for k in keys if k in schema.type_changed)

    key_notes: list[str] = []
    as_text = [k for k in retyped_keys if retyped_as[k] == backend.string_type]
    as_number = [k for k in retyped_keys if k not in as_text]
    if as_number:
        key_notes.append(
            "Key column(s) changed number type: " + ", ".join(f"{k} ({b_cols[k]} -> {c_cols[k]})" for k in as_number)
            + ". Keys were compared as numbers, so a key changes only if its value does.")
    if as_text:
        key_notes.append(
            "Key column(s) changed type: " + ", ".join(f"{k} ({b_cols[k]} -> {c_cols[k]})" for k in as_text)
            + ". Keys were compared as text, so a row whose key text changed shows as removed and added.")
    float_keys = [k for k in keys if k not in retyped_keys and _is_float(b_cols.get(k, ""))]
    if float_keys:
        key_notes.append(
            f"Key column(s) {', '.join(float_keys)} are floating-point. Keys are matched exactly, so a rounding-level "
            "change shows as a removed and an added row (float_tolerance applies to other columns, not keys).")
    common = [c for c in b_cols if c in c_cols and c not in keys]
    if columns:
        common = [c for c in common if c in columns]

    def cmp(col: str) -> str:
        bc, cc = f"b.{q(col)}", f"c.{q(col)}"
        if col in schema.type_changed:
            st = retyped_as[col]
            return f"{_as_common(backend, bc, st)} IS DISTINCT FROM {_as_common(backend, cc, st)}"
        t = b_cols[col]
        bc, cc = backend.canon(bc, t), backend.canon(cc, t)
        if float_tolerance and _is_float(t):
            # Opt-in: two finite floats within a relative tolerance count as equal
            # (x - x = 0 only for finite x, so NaN and infinity still compare exactly).
            close = (f"{bc} - {bc} = 0 AND {cc} - {cc} = 0 AND "
                     f"abs({bc} - {cc}) <= {float(float_tolerance)!r} * greatest(abs({bc}), abs({cc}))")
            return f"({bc} IS DISTINCT FROM {cc}) AND NOT COALESCE({close}, FALSE)"
        return f"{bc} IS DISTINCT FROM {cc}"

    # Columns the engine can't compare (a type it rejects even after canon()) are left
    # out with a note instead of failing the whole diff. Only nested types are probed,
    # and only at plan time (LIMIT 0), so ordinary tables pay nothing.
    masked_lc = {c.lower() for c in (masked or {})}
    not_compared: dict[str, str] = {c: "masked" for c in common if c.lower() in masked_lc}
    common = [c for c in common if c not in not_compared]
    complex_cols = [c for c in common if _is_complex(b_cols[c]) or _is_complex(c_cols[c])]
    if complex_cols:
        on_keys = " AND ".join(f"b.{q(k)} IS NOT DISTINCT FROM c.{q(k)}" for k in keys)

        def probe(cols: list[str]) -> bool:
            exprs = ", ".join(f"({cmp(c)}) AS p{i}" for i, c in enumerate(cols))
            try:
                backend.query(f"SELECT {exprs} FROM {ref(base)} b JOIN {ref(candidate)} c ON {on_keys} LIMIT 0")
                return True
            except Exception:
                return False

        if not probe(complex_cols):
            for c in complex_cols:
                if not probe([c]):
                    not_compared[c] = b_cols[c]
            common = [c for c in common if c not in not_compared]
    # Columns the row hash may use (it only orders copies of duplicated keys and checks
    # a sample against the whole table, so leaving a column out is safe).
    hash_cols = [c for c in b_cols if c in c_cols and c not in schema.type_changed and c not in not_compared]
    if complex_cols and hash_cols:
        h_try = backend.row_hash(hash_cols, b_cols)
        if h_try is not None:
            try:
                backend.query(f"SELECT {h_try} AS h FROM {ref(base)} LIMIT 0")
            except Exception:
                hash_cols = [c for c in hash_cols if c not in complex_cols]

    # A marker column says whether a joined row exists on each side. Testing the key
    # for NULL instead would count a NULL-key row as both added and removed.
    present = q("__bs_present")
    occ = q("__bs_occ")
    kc = ", ".join(q(k) for k in keys)

    def sample_where() -> str:
        return f" WHERE {backend.sample_predicate(keys, sample_pct, salt=sample_salt)}" if sample_pct else ""

    def raw_cte(tbl: str, alias: str) -> str:
        return f"{alias} AS (SELECT *, 1 AS {present} FROM {ref(tbl)}{sample_where()})"

    # Duplicate keys first: a key that appears more than once (including many NULL
    # keys, which match each other) would multiply rows in the key join.
    raw_ctes = f"WITH {raw_cte(base, 'b_src')}, {raw_cte(candidate, 'c_src')}"

    def dupes(tbl_cte: str) -> int:
        sql = (
            f"{raw_ctes} SELECT COUNT(*) AS n FROM "
            f"(SELECT {kc} FROM {tbl_cte} GROUP BY {kc} HAVING COUNT(*) > 1) d"
        )
        return int(backend.scalar(sql) or 0)

    dup_b, dup_c = dupes("b_src"), dupes("c_src")

    # A composite key can hide duplicates: with (order_id, region) as the key, a second row for
    # an existing order_id looks like a new row. So each key column that was unique in base is
    # checked again in candidate. The candidate side runs first; base only when it finds copies.
    def col_dupes(col: str, tbl_cte: str) -> int:
        sql = (f"{raw_ctes} SELECT COUNT(*) AS n FROM "
               f"(SELECT {q(col)} FROM {tbl_cte} GROUP BY {q(col)} HAVING COUNT(*) > 1) d")
        return int(backend.scalar(sql) or 0)

    key_col_dups: dict[str, int] = {}
    if len(keys) > 1:
        for k in keys:
            if k in b_cols and k in c_cols:
                n = col_dupes(k, "c_src")
                if n and col_dupes(k, "b_src") == 0:
                    key_col_dups[k] = n
    notes: list[str] = list(key_notes)
    if key_col_dups and sample_pct:
        notes.append("Key columns that stopped being unique were checked on the sample only.")
    pair_copies = bool(dup_b or dup_c)
    if pair_copies:
        notes.append(
            "Some keys appear more than once. Identical copies of a key were matched first, then the "
            "remaining copies paired one to one (an extra copy counts as added or removed)."
        )
        st = backend.string_type
        h = backend.row_hash(hash_cols, b_cols) if hash_cols else None
        # Only rows whose key is duplicated on either side need pairing. Numbering every
        # row of both tables made one duplicate key cost a sort of the whole table (a
        # 10-billion-row full comparison ran past its time limit), so the keys with copies
        # are found first and every other row passes straight through with a fixed marker.
        dkf = q("__bs_dk")
        raw2 = f"{raw_cte(base, 'b_raw')}, {raw_cte(candidate, 'c_raw')}"
        dk = (f"dk AS (SELECT {kc} FROM b_raw GROUP BY {kc} HAVING COUNT(*) > 1 "
              f"UNION SELECT {kc} FROM c_raw GROUP BY {kc} HAVING COUNT(*) > 1)")
        dk_on = " AND ".join(f"d.{q(k)} IS NOT DISTINCT FROM r.{q(k)}" for k in keys)

        def flagged(raw: str, alias: str) -> str:
            return (f"{alias} AS (SELECT r.*, CASE WHEN d.{dkf} IS NULL THEN 0 ELSE 1 END AS {dkf} "
                    f"FROM {raw} r LEFT JOIN (SELECT {kc}, 1 AS {dkf} FROM dk) d ON {dk_on})")

        def dup_rows(flag: str, alias: str) -> str:
            return f"{alias} AS (SELECT * FROM {flag} WHERE {dkf} = 1)"

        def joined(paired_cte: str, flag: str, cols: dict, alias: str) -> str:
            sel = ", ".join(q(c) for c in cols)
            return (f"{alias} AS (SELECT {sel}, {present}, {occ} FROM {paired_cte} UNION ALL "
                    f"SELECT {sel}, {present}, CAST('k' AS {st}) AS {occ} FROM {flag} WHERE {dkf} = 0)")

        head = [raw2, dk, flagged("b_raw", "b_f"), flagged("c_raw", "c_f"),
                dup_rows("b_f", "b_d"), dup_rows("c_f", "c_d")]
        if h is None:  # no row hash: number the copies of each key in no particular order
            def side(src: str, alias: str) -> str:
                return (f"{alias} AS (SELECT *, CAST(ROW_NUMBER() OVER (PARTITION BY {kc} "
                        f"ORDER BY {kc}) AS {st}) AS {occ} FROM {src})")

            ctes = "WITH " + ", ".join(head + [
                side("b_d", "b_p"), side("c_d", "c_p"),
                joined("b_p", "b_f", b_cols, "b_src"), joined("c_p", "c_f", c_cols, "c_src"),
            ])
        else:
            # Two steps, so one changed copy can't shift the pairing of the others:
            # 1. identical copies match each other (same key, same row hash, numbered
            #    within that hash);
            # 2. only the copies left over on each side are paired, by rank within the key.
            hh, hn, hm = q("__bs_h"), q("__bs_hn"), q("__bs_m")

            def hashed(src: str, alias: str) -> str:
                return (f"{alias} AS (SELECT *, {h} AS {hh}, ROW_NUMBER() OVER "
                        f"(PARTITION BY {kc}, {h} ORDER BY {kc}) AS {hn} FROM {src})")

            def marked(src: str, other: str, alias: str) -> str:
                on = " AND ".join(f"o.{q(k)} IS NOT DISTINCT FROM s.{q(k)}" for k in keys)
                return (f"{alias} AS (SELECT s.*, CASE WHEN o.{hh} IS NULL THEN 0 ELSE 1 END AS {hm} "
                        f"FROM {src} s LEFT JOIN (SELECT {kc}, {hh}, {hn} FROM {other}) o "
                        f"ON {on} AND o.{hh} = s.{hh} AND o.{hn} = s.{hn})")

            def paired(src: str, alias: str) -> str:
                return (f"{alias} AS (SELECT *, CASE WHEN {hm} = 1 "
                        f"THEN CONCAT('m', CAST({hh} AS {st}), '_', CAST({hn} AS {st})) "
                        f"ELSE CONCAT('u', CAST(ROW_NUMBER() OVER (PARTITION BY {kc}, {hm} ORDER BY {hh}) AS {st})) "
                        f"END AS {occ} FROM {src})")

            ctes = "WITH " + ", ".join(head + [
                hashed("b_d", "b_h"), hashed("c_d", "c_h"),
                marked("b_h", "c_h", "b_m"), marked("c_h", "b_h", "c_m"),
                paired("b_m", "b_p"), paired("c_m", "c_p"),
                joined("b_p", "b_f", b_cols, "b_src"), joined("c_p", "c_f", c_cols, "c_src"),
            ])
    else:
        ctes = raw_ctes
    # Null-safe key match: a NULL key in production matches a NULL key in the candidate.
    join_on = " AND ".join(f"b.{q(k)} IS NOT DISTINCT FROM c.{q(k)}" for k in keys)
    if pair_copies:
        join_on += f" AND b.{occ} = c.{occ}"
    in_b, in_c = f"b.{present} IS NOT NULL", f"c.{present} IS NOT NULL"

    both = f"{in_b} AND {in_c}"
    any_diff = " OR ".join(f"({cmp(c)})" for c in common) or "FALSE"

    selects = [
        f"SUM(CASE WHEN NOT ({in_b}) THEN 1 ELSE 0 END) AS added_rows",
        f"SUM(CASE WHEN NOT ({in_c}) THEN 1 ELSE 0 END) AS removed_rows",
        f"SUM(CASE WHEN {both} AND ({any_diff}) THEN 1 ELSE 0 END) AS changed_rows",
        f"SUM(CASE WHEN {both} AND NOT ({any_diff}) THEN 1 ELSE 0 END) AS unchanged_rows",
    ]
    for i, col in enumerate(common):
        selects.append(f"SUM(CASE WHEN {both} AND ({cmp(col)}) THEN 1 ELSE 0 END) AS chg_{i}")

    join_sql = (
        f"{ctes} SELECT {', '.join(selects)} "
        f"FROM b_src b FULL OUTER JOIN c_src c ON {join_on}"
    )
    j = backend.query(join_sql)[0]

    # Row counts, nulls, numeric sums per side. Sums are exact for decimals and integers.
    def profile(tbl_cte: str, cols: dict[str, str], sums: str = "exact") -> dict:
        any_null_key = " OR ".join(f"{q(k)} IS NULL" for k in keys)
        parts = ["COUNT(*) AS n_rows", f"SUM(CASE WHEN {any_null_key} THEN 1 ELSE 0 END) AS null_keys"]
        for i, col in enumerate(common):
            parts.append(f"SUM(CASE WHEN {q(col)} IS NULL THEN 1 ELSE 0 END) AS nul_{i}")
            if backend.is_numeric(cols[col]):
                if sums == "exact":
                    parts.append(f"{backend.exact_sum(q(col), cols[col])} AS sum_{i}")
                elif sums == "double":
                    parts.append(f"SUM(CAST({q(col)} AS DOUBLE)) AS sum_{i}")
        return backend.query(f"{raw_ctes} SELECT {', '.join(parts)} FROM {tbl_cte}")[0]

    def safe_profile(tbl_cte: str, cols: dict[str, str]) -> dict:
        # An exact DECIMAL(38) total can overflow on huge values. Don't lose the whole
        # diff over it: fall back to approximate totals, then to no totals.
        try:
            return profile(tbl_cte, cols)
        except Exception as e:
            first = str(e).strip().splitlines()[0][:200] if str(e).strip() else type(e).__name__
            try:
                r = profile(tbl_cte, cols, "double")
                msg = ("Exact totals overflowed, so column totals are approximate (added as DOUBLE). "
                       f"Engine said: {first}")
            except Exception:
                r = profile(tbl_cte, cols, "none")
                msg = f"Column totals could not be computed, so total-based rules can't fire. Engine said: {first}"
            if msg not in notes:
                notes.append(msg)
            return r

    pb = safe_profile("b_src", b_cols)
    pc = safe_profile("c_src", c_cols)

    col_changes: list[ColumnChange] = []
    for i, col in enumerate(common):
        changed = int(j.get(f"chg_{i}") or 0)
        cc = ColumnChange(
            column=col,
            changed_rows=changed,
            base_nulls=_int(pb.get(f"nul_{i}")),
            candidate_nulls=_int(pc.get(f"nul_{i}")),
            base_sum=_float(pb.get(f"sum_{i}")),
            candidate_sum=_float(pc.get(f"sum_{i}")),
        )
        col_changes.append(cc)

    # Signed deltas for numeric columns that changed: rows up / down and by how much.
    # Their own query, so an overflow here can't cost the rest of the diff.
    num = [(i, col) for i, col in enumerate(common)
           if col_changes[i].changed_rows and backend.is_numeric(b_cols[col]) and backend.is_numeric(c_cols[col])]
    if num:
        parts = []
        for i, col in num:
            moved = f"{both} AND ({cmp(col)}) AND b.{q(col)} IS NOT NULL AND c.{q(col)} IS NOT NULL"
            up, down = f"{moved} AND c.{q(col)} > b.{q(col)}", f"{moved} AND c.{q(col)} < b.{q(col)}"
            parts += [
                f"SUM(CASE WHEN {up} THEN 1 ELSE 0 END) AS up_n_{i}",
                f"SUM(CASE WHEN {down} THEN 1 ELSE 0 END) AS down_n_{i}",
                backend.exact_sum(f"CASE WHEN {up} THEN c.{q(col)} - b.{q(col)} ELSE 0 END", b_cols[col]) + f" AS up_s_{i}",
                backend.exact_sum(f"CASE WHEN {down} THEN b.{q(col)} - c.{q(col)} ELSE 0 END", b_cols[col]) + f" AS down_s_{i}",
            ]
        try:
            r = backend.query(f"{ctes} SELECT {', '.join(parts)} FROM b_src b FULL OUTER JOIN c_src c ON {join_on}")[0]
            for i, _col in num:
                cc = col_changes[i]
                cc.rows_up, cc.rows_down = _int(r.get(f"up_n_{i}")) or 0, _int(r.get(f"down_n_{i}")) or 0
                cc.sum_increase = _float(r.get(f"up_s_{i}")) or 0.0
                cc.sum_decrease = _float(r.get(f"down_s_{i}")) or 0.0
        except Exception as e:
            first = str(e).strip().splitlines()[0][:200] if str(e).strip() else type(e).__name__
            notes.append(f"Signed changes per column could not be computed. Engine said: {first}")

    masked_cols = [c for c, t in not_compared.items() if t == "masked"]
    other = {c: t for c, t in not_compared.items() if t != "masked"}
    if masked_cols:
        notes.append(f"Not compared (column mask): {', '.join(masked_cols)}. A mask can hide real changes from "
                     "bricksentry's identity, so the check asks a human.")
    if other:
        notes.append("Not compared (the engine can't compare these types): "
                     + ", ".join(f"{c} ({t})" for c, t in other.items())
                     + ". Changes in these columns can't be seen, so the check asks a human.")
    if not float_tolerance:
        noisy = [cc.column for cc in col_changes if cc.changed_rows and _is_float(b_cols.get(cc.column, ""))
                 and cc.base_sum is not None and cc.candidate_sum is not None
                 and abs(cc.candidate_sum - cc.base_sum) <= 1e-9 * max(abs(cc.base_sum), abs(cc.candidate_sum), 1e-300)]
        if noisy:
            notes.append(f"Changes in {', '.join(noisy)} leave the column total the same to 9 significant digits: "
                         "likely floating-point rounding. Set `float_tolerance: 1e-9` in bricksentry.yml to "
                         "compare floats within a tolerance.")

    # Samples for the most-changed columns.
    key_sel = ", ".join(f"COALESCE(b.{q(k)}, c.{q(k)}) AS {q(k)}" for k in keys)
    for cc in sorted(col_changes, key=lambda c: -c.changed_rows)[:MAX_SAMPLE_COLUMNS]:
        if cc.changed_rows == 0 or max_samples <= 0:
            continue
        col = cc.column
        sql = (
            f"{ctes} SELECT {key_sel}, b.{q(col)} AS base_value, c.{q(col)} AS candidate_value "
            f"FROM b_src b JOIN c_src c ON {join_on} WHERE {cmp(col)} "
            f"ORDER BY {', '.join(f'b.{q(k)}' for k in keys)} LIMIT {int(max_samples)}"
        )
        cc.samples = [_jsonable(r) for r in backend.query(sql)]

    # Segment attribution over added + removed + changed rows.
    segments: list[Segment] = []
    for seg in segment_by or []:
        if seg not in b_cols and seg not in c_cols:
            continue
        b_seg = f"b.{q(seg)}" if seg in b_cols else "NULL"
        c_seg = f"c.{q(seg)}" if seg in c_cols else "NULL"
        affected = f"(NOT ({in_b}) OR NOT ({in_c}) OR ({any_diff}))"
        sql = (
            f"{ctes} SELECT COALESCE({c_seg}, {b_seg}) AS seg_value, COUNT(*) AS n "
            f"FROM b_src b FULL OUTER JOIN c_src c ON {join_on} WHERE {affected} "
            f"GROUP BY 1 ORDER BY n DESC LIMIT 5"
        )
        for r in backend.query(sql):
            segments.append(Segment(column=seg, value=_jsonable_value(r["seg_value"]), affected_rows=int(r["n"])))

    near_n, near_examples = 0, []
    if int(j.get("added_rows") or 0) and any(_is_string(b_cols[k]) for k in keys):
        try:
            if sample_pct:
                # The sample would count only its own share of look-alike keys (18 of 200), so
                # they're counted on the whole table, as duplicate and NULL keys are.
                full_ctes = (f"WITH b_src AS (SELECT *, 1 AS {present} FROM {ref(base)}), "
                             f"c_src AS (SELECT *, 1 AS {present} FROM {ref(candidate)})")
                near_n, near_examples = _near_duplicates(backend, keys, b_cols, full_ctes, ref(base), max_samples)
                if near_n:
                    notes.append("Near-duplicate keys were counted on the whole table, not the sample.")
            else:
                near_n, near_examples = _near_duplicates(backend, keys, b_cols, raw_ctes, ref(base), max_samples)
        except Exception as e:  # a note, never a failed diff
            first = str(e).strip().splitlines()[0][:200] if str(e).strip() else type(e).__name__
            notes.append(f"Near-duplicate keys could not be checked. Engine said: {first}")

    return TableDiff(
        table=table or base,
        base=base,
        candidate=candidate,
        keys=list(keys),
        base_rows=int(pb.get("n_rows") or 0),
        candidate_rows=int(pc.get("n_rows") or 0),
        added_rows=int(j.get("added_rows") or 0),
        removed_rows=int(j.get("removed_rows") or 0),
        changed_rows=int(j.get("changed_rows") or 0),
        unchanged_rows=int(j.get("unchanged_rows") or 0),
        schema=schema,
        columns=col_changes,
        duplicate_keys_base=dup_b,
        duplicate_keys_candidate=dup_c,
        key_column_duplicates=key_col_dups,
        null_keys_base=int(pb.get("null_keys") or 0),
        null_keys_candidate=int(pc.get("null_keys") or 0),
        segments=segments,
        sampled_pct=sample_pct,
        notes=notes,
        not_compared=not_compared,
        near_duplicate_keys=near_n,
        near_duplicate_examples=near_examples,
    )


# Characters that don't show but make two keys differ: zero-width space, non-joiner, joiner,
# word joiner, byte-order mark, soft hyphen and the Mongolian vowel separator. Tabs, line
# breaks and the no-break space count as spaces.
_INVISIBLE = ("\u200b", "\u200c", "\u200d", "\u2060", "\ufeff", "\u00ad", "\u180e")
_AS_SPACE = ("\t", "\r", "\n", "\u00a0")


def _norm_key_sql(expr: str, type_name: str) -> str:
    if not _is_string(type_name):
        return expr
    for ch in _INVISIBLE:
        expr = f"replace({expr}, '{ch}', '')"
    for ch in _AS_SPACE:
        expr = f"replace({expr}, '{ch}', ' ')"
    return f"upper(trim({expr}))"


def _norm_key_py(v: Any) -> Any:
    if not isinstance(v, str):
        return v
    for ch in _INVISIBLE:
        v = v.replace(ch, "")
    for ch in _AS_SPACE:
        v = v.replace(ch, " ")
    return v.strip(" ").upper()


def _near_duplicates(backend: Backend, keys: list[str], b_cols: dict[str, str], raw_ctes: str, base_ref: str,
                     max_examples: int) -> tuple[int, list[dict]]:
    """Keys the change added that equal an existing key, or another added key, once case,
    surrounding whitespace, invisible characters and Unicode form are ignored. Added keys come
    from the (possibly sampled) candidate; existing keys from the whole base table."""
    q = backend.quote
    kc = ", ".join(q(k) for k in keys)
    exact = " AND ".join(f"b.{q(k)} IS NOT DISTINCT FROM n.{q(k)}" for k in keys)
    # An anti-join written as a LEFT JOIN, which every engine plans well (no correlated subquery).
    mark = q("__bs_m")
    added = (f"{raw_ctes}, nk AS (SELECT DISTINCT {', '.join(f'n.{q(k)}' for k in keys)} FROM c_src n "
             f"LEFT JOIN (SELECT DISTINCT {kc}, 1 AS {mark} FROM {base_ref}) b ON {exact} WHERE b.{mark} IS NULL)")

    def near(a: str, b: str) -> str:
        return " AND ".join(f"{_norm_key_sql(f'{a}.{q(k)}', b_cols[k])} = {_norm_key_sql(f'{b}.{q(k)}', b_cols[k])}"
                            for k in keys)

    new_sel = ", ".join(f"n.{q(k)} AS {q(k)}" for k in keys)
    old_sel = ", ".join(f"b.{q(k)} AS {q('existing_' + k)}" for k in keys)
    other_sel = ", ".join(f"m.{q(k)} AS {q('also_added_' + k)}" for k in keys)
    same = " AND ".join(f"n.{q(k)} IS NOT DISTINCT FROM m.{q(k)}" for k in keys)
    pairs_old = f"SELECT {new_sel}, {old_sel} FROM nk n JOIN {base_ref} b ON {near('b', 'n')}"
    pairs_new = f"SELECT {new_sel}, {other_sel} FROM nk n JOIN nk m ON {near('m', 'n')} AND NOT ({same})"
    n = int(backend.scalar(f"{added} SELECT COUNT(*) AS n FROM (SELECT {kc} FROM ({pairs_old}) p "
                           f"UNION SELECT {kc} FROM ({pairs_new}) p2) x") or 0)
    examples: list[dict] = []
    if n and max_examples > 0:
        lim = max(int(max_examples), 0)
        examples = [_jsonable(r) for r in backend.query(f"{added} {pairs_old} LIMIT {lim}")]
        if len(examples) < lim:
            examples += [_jsonable(r) for r in backend.query(f"{added} {pairs_new} LIMIT {lim - len(examples)}")]

    # Unicode form (NFC, NFD, and NFKC for look-alikes such as full-width letters) isn't something
    # SQL engines normalise, so it's checked here, on up to 1,000 added keys, for a single text key.
    if len(keys) == 1 and _is_string(b_cols[keys[0]]):
        import unicodedata

        k = keys[0]
        found = {str(e.get(k)) for e in examples}
        if n:  # every key SQL already counted, so none is counted twice
            found |= {str(r[k]) for r in backend.query(
                f"{added} SELECT {q(k)} FROM ({pairs_old}) p UNION SELECT {q(k)} FROM ({pairs_new}) p2 LIMIT 100000")}
        added_keys = [r[k] for r in backend.query(f"{added} SELECT {q(k)} FROM nk LIMIT 1000")]
        forms: dict[str, Any] = {}
        groups: dict[str, list[str]] = {}
        for v in added_keys:
            if not isinstance(v, str):
                continue
            base_form = _norm_key_py(v)
            groups.setdefault(_norm_key_py(unicodedata.normalize("NFKC", base_form)), []).append(v)
            if v.isascii() or v in found:
                continue
            for f in ("NFC", "NFD", "NFKC"):
                other = _norm_key_py(unicodedata.normalize(f, base_form))
                if other != base_form:
                    forms.setdefault(other, v)
        extra: list[tuple[str, str, str]] = []  # (new key, other key, kind)
        if forms:
            lits = ", ".join("'" + f.replace("'", "''") + "'" for f in list(forms)[:1000])
            rows = backend.query(f"SELECT {q(k)} AS existing FROM {base_ref} b "
                                 f"WHERE {_norm_key_sql(f'b.{q(k)}', b_cols[k])} IN ({lits})")
            for r in rows:
                new = forms.get(_norm_key_py(r["existing"]))
                if new is not None:
                    extra.append((new, r["existing"], "existing"))
        for members in groups.values():  # added keys that only match each other once normalised
            if len(set(members)) > 1:
                for v in members:
                    other = next(m for m in members if m != v)
                    extra.append((v, other, "also_added"))
        for new, other, kind in extra:
            if new in found:
                continue
            found.add(new)
            n += 1
            if len(examples) < max_examples:
                examples.append(_jsonable({k: new, f"{kind}_{k}": other}))
    return n, examples


def _int(v):
    return None if v is None else int(v)


def _float(v):
    return None if v is None else float(v)


def _jsonable_value(v):
    if v is None or isinstance(v, (str, int, float, bool)):
        return v
    return str(v)


def _jsonable(row: dict) -> dict:
    return {k: _jsonable_value(v) for k, v in row.items()}


def _is_complex(type_name: str) -> bool:
    """Nested or semi-structured types, the ones an engine may refuse to compare."""
    t = type_name.lower().strip()
    return (t.startswith(("map", "struct", "array", "list", "variant", "union", "object", "json"))
            or "<" in t or t.endswith("]"))


def _is_string(type_name: str) -> bool:
    t = type_name.lower().strip()
    return t in ("string", "text") or t.startswith(("varchar", "char", "nvarchar"))


_EXACT_INT = {"tinyint": 0, "smallint": 0, "int": 0, "integer": 0, "bigint": 0, "long": 0, "short": 0, "byte": 0,
              "int1": 0, "int2": 0, "int4": 0, "int8": 0, "utinyint": 0, "usmallint": 0, "uinteger": 0,
              "ubigint": 0, "hugeint": 0}
# digits before the point each integer type can hold
_INT_DIGITS = {"tinyint": 3, "byte": 3, "int1": 3, "utinyint": 3, "smallint": 5, "short": 5, "int2": 5,
               "usmallint": 5, "int": 10, "integer": 10, "int4": 10, "uinteger": 10, "bigint": 19, "long": 19,
               "int8": 19, "ubigint": 20, "hugeint": 39}


def _int_digits(type_name: str) -> int | None:
    """Digits before the point for an exact number type, None if it isn't one."""
    t = type_name.lower().strip()
    if t in _INT_DIGITS:
        return _INT_DIGITS[t]
    m = re.match(r"^(?:decimal|numeric|dec)\s*(?:\(\s*(\d+)\s*(?:,\s*(\d+)\s*)?\))?$", t)
    if m:
        if not m.group(1):
            return 15  # DuckDB's bare DECIMAL is (18,3)
        return int(m.group(1)) - int(m.group(2) or 0)
    return None


def _number_scale(type_name: str) -> int | None:
    """Digits after the point for an exact number type (0 for integers), None if it isn't one."""
    t = type_name.lower().strip()
    if t in _EXACT_INT:
        return 0
    m = re.match(r"^(?:decimal|numeric|dec)\s*(?:\(\s*\d+\s*(?:,\s*(\d+)\s*)?\))?$", t)
    if m:
        return int(m.group(1) or 0) if "(" in t else 3  # DuckDB's bare DECIMAL is (18,3)
    return None


# Read a retyped number column as its value written out: text with trailing zeros after the
# point removed, so 1.50 and 1.5000 match but 9007199254740993 and 9007199254740992 don't.
NUMBER_TEXT = "__number_text__"


def _common_number_type(a: str, b: str) -> str | None:
    """How both sides of a column retyped between number types are compared: one type that
    holds every value of both exactly, ``NUMBER_TEXT`` when no such type exists, or None
    when either isn't a number."""
    sa, sb = _number_scale(a), _number_scale(b)
    fa, fb = _is_float(a), _is_float(b)
    if sa is not None and sb is not None:
        # DECIMAL holds 38 digits in all: every digit before the point and the larger scale
        # must fit, or values would round (scale) or overflow (whole digits).
        scale = max(sa, sb)
        whole = max(_int_digits(a) or 0, _int_digits(b) or 0)
        if whole + scale > 38:
            return NUMBER_TEXT
        return f"DECIMAL(38,{scale})"
    if fa and fb:
        return "DOUBLE"
    if (sa is not None or fa) and (sb is not None or fb):
        # A DOUBLE holds about 15 significant digits exactly. A wider exact type read as DOUBLE
        # rounds on both sides alike (BIGINT 2^53 + 1 and 2^53 + 2 become the same DOUBLE),
        # hiding the change, so wide values are compared by their written-out value instead.
        exact = a if sa is not None else b
        if (_int_digits(exact) or 0) + (_number_scale(exact) or 0) <= 15:
            return "DOUBLE"
        return NUMBER_TEXT
    return None


def _number_text(backend: Backend, expr: str) -> str:
    """``expr`` (a number) as text with trailing zeros after the point removed."""
    t = f"CAST({expr} AS {backend.string_type})"
    return f"(CASE WHEN {t} LIKE '%.%' THEN TRIM(TRAILING '.' FROM TRIM(TRAILING '0' FROM {t})) ELSE {t} END)"


def _as_common(backend: Backend, expr: str, how: str) -> str:
    return _number_text(backend, expr) if how == NUMBER_TEXT else f"CAST({expr} AS {how})"


def _is_float(type_name: str) -> bool:
    return type_name.lower() in ("float", "double", "real", "float4", "float8", "double precision")


def _resolve(name: str, cols: dict[str, str]) -> str:
    """The column's real name, matching case-insensitively when there's exactly one match."""
    if name in cols:
        return name
    hits = [c for c in cols if c.lower() == name.lower()]
    return hits[0] if len(hits) == 1 else name
