"""Plain-English summaries, built from templates (deterministic, no LLM needed).

An agent framework can pass this text to its own LLM if it wants richer prose,
but the verdict never depends on it.
"""

from __future__ import annotations

import re

from bricksentry.measures import is_measure
from bricksentry.models import ImpactNode, TableDiff


def _n(x: int) -> str:
    return f"{x:,}"


def explain_diff(d: TableDiff, measures: list[str] | str | None = None, for_agent: bool = False) -> str:
    """Plain-English summary of a diff. ``for_agent=True`` leaves out every data value
    (totals, segment values, engine text in quotes): counts, columns and percentages only."""
    if d.error:
        err = redact_values(d.error) if for_agent else d.error
        return f"{d.table}: the diff could not run ({err})."
    if d.is_identical:
        scope = f" in a {d.sampled_pct:g}% sample" if d.sampled_pct else ""
        return f"{d.table}: no data or schema changes{scope}."

    parts: list[str] = []
    rc = d.candidate_rows - d.base_rows
    if rc:
        parts.append(f"row count {'+' if rc > 0 else ''}{_n(rc)} ({d.row_count_change_pct:+.2f}%)")
    if d.added_rows:
        parts.append(f"{_n(d.added_rows)} rows added")
    if d.removed_rows:
        parts.append(f"{_n(d.removed_rows)} rows removed ({d.removed_pct:.2f}%)")
    if d.changed_rows:
        parts.append(f"{_n(d.changed_rows)} rows changed ({d.changed_pct:.2f}%)")
    s = f"{d.table}: " + ", ".join(parts) if parts else f"{d.table}: schema-only change"

    sch = []
    if d.schema.removed:
        sch.append("dropped " + ", ".join(d.schema.removed))
    if d.schema.added:
        sch.append("added " + ", ".join(d.schema.added))
    if d.schema.type_changed:
        sch.append("retyped " + ", ".join(f"{k} ({a} -> {b})" for k, (a, b) in d.schema.type_changed.items()))
    if sch:
        s += ". Schema: " + "; ".join(sch)

    top = [c for c in sorted(d.columns, key=lambda c: -c.changed_rows) if c.changed_rows][:3]
    if top:
        s += ". Most changed: " + ", ".join(f"{c.column} ({_n(c.changed_rows)})" for c in top)

    moved = [
        c for c in d.columns
        if (c.sum_moved_from_zero or (c.sum_change_pct is not None and abs(c.sum_change_pct) >= 0.01))
        and is_measure(c.column, d.keys, measures)
    ]
    moved.sort(key=lambda c: (not c.sum_moved_from_zero, -abs(c.sum_change_pct or 0)))
    if moved:
        from bricksentry.policy import _sum_move

        s += ". Totals: " + ", ".join(_sum_move(c, values=not for_agent) for c in moved[:3])

    # Rows moved in opposite directions with the total unchanged: invisible in totals.
    offset = [c for c in d.columns if c.offsetting]
    for c in offset[:3]:
        if for_agent:
            s += (f". {c.column} moved between rows: {_n(c.rows_up)} up, {_n(c.rows_down)} down, "
                  "total unchanged")
        else:
            from bricksentry.policy import _num

            s += (f". {c.column} moved between rows: {_n(c.rows_up)} up (+{_num(c.sum_increase)}), "
                  f"{_n(c.rows_down)} down (-{_num(c.sum_decrease)}), total unchanged")

    nulls = [
        c for c in d.columns
        if c.base_nulls is not None and c.candidate_nulls is not None and c.candidate_nulls > c.base_nulls
    ]
    if nulls:
        s += ". New nulls: " + ", ".join(f"{c.column} +{_n(c.candidate_nulls - c.base_nulls)}" for c in nulls[:3])

    if d.segments:
        by_col: dict[str, list] = {}
        for seg in d.segments:
            by_col.setdefault(seg.column, []).append(seg)
        total = max(d.added_rows + d.removed_rows + d.changed_rows, 1)
        for col, segs in by_col.items():
            lead = segs[0]
            share = lead.affected_rows / total * 100
            if for_agent:
                s += (f". {share:.0f}% of affected rows share one {col} value" if share >= 50
                      else f". Spread across {len(segs)} {col} values")
            elif share >= 50:
                s += f". {share:.0f}% of affected rows are {col} = {lead.value}"
            else:
                s += f". Spread across {col}: " + ", ".join(f"{x.value} ({_n(x.affected_rows)})" for x in segs[:3])

    if d.duplicate_keys_candidate > d.duplicate_keys_base:
        s += f". WARNING: {_n(d.duplicate_keys_candidate)} duplicate key(s) on {', '.join(d.keys)}"
    for col, n in sorted(d.key_column_duplicates.items()):
        s += (f". WARNING: {col} was unique before the change and now repeats ({_n(n)} value(s)); "
              f"check that ({', '.join(d.keys)}) is really the key")
    if d.null_keys_candidate:
        s += f". Note: {_n(d.null_keys_candidate)} row(s) have a NULL key ({', '.join(d.keys)})"
    if d.sampled_pct:
        s += f" (based on a {d.sampled_pct:g}% key sample)"
    if d.sample_note:
        s += f" ({d.sample_note})"
    return s + "."


def explain_impact(table: str, nodes: list[ImpactNode]) -> str:
    if not nodes:
        return f"{table}: nothing downstream found in lineage."
    kinds: dict[str, int] = {}
    for n in nodes:
        kinds[n.kind] = kinds.get(n.kind, 0) + 1
    owners = sorted({n.owner for n in nodes if n.owner})
    s = f"{table} feeds " + ", ".join(f"{v} {k}{'s' if v > 1 else ''}" for k, v in sorted(kinds.items()))
    if owners:
        s += f"; owners: {', '.join(owners[:5])}"
    return s + "."


def explain_columns(cols, note: str | None = None) -> str:
    """One sentence on column-level facts, or "" when there's nothing to say.
    ``cols`` is a policy.ColumnContext."""
    parts = []
    tagged = [f"{c} ({', '.join(cols.tags[c])})" for c in cols.changed if cols.tags.get(c)]
    if tagged:
        parts.append("Tagged columns changed: " + ", ".join(tagged[:5]))
    if cols.downstream:
        shown = ", ".join(f"{d.table}.{d.column}" for d in cols.downstream[:3])
        more = f" and {len(cols.downstream) - 3} more" if len(cols.downstream) > 3 else ""
        parts.append(f"Changed columns feed {len(cols.downstream)} downstream column(s): {shown}{more}")
    if note:
        parts.append(note[:1].upper() + note[1:])
    return (" " + ". ".join(parts) + ".") if parts else ""


_QUOTED = re.compile(r"(?<![A-Za-z])'.*?'(?![A-Za-z])|(?<![A-Za-z])\".*?\"(?![A-Za-z])")


def redact_values(text: str) -> str:
    """Hide quoted literals in engine text, e.g. ``The value '123-45-6789' cannot be cast``
    or DuckDB's ``Casting value "1975308.64"``: engines quote data values in single or
    double quotes. Backticked names stay. Some type names in double quotes go too.
    Apostrophes inside words ("can't") aren't quotes and stay."""
    def hide(m: re.Match) -> str:
        inner = re.sub(r"\\[ntr]", " ", m.group(0)[1:-1])  # escapes like \n count as punctuation
        # Punctuation and whitespace only (e.g. Delta's list of characters a column name
        # can't contain) isn't data and tells the agent how to fix the statement.
        return m.group(0) if inner and not any(ch.isalnum() for ch in inner) else "'…'"

    return _QUOTED.sub(hide, text)
