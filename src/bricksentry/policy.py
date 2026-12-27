"""Policy-as-code. Deterministic: the verdict always comes from these rules,
never from an LLM, so agents and CI get the same answer for the same change.

``policy.yml``::

    default: pass
    notify_owners_on: needs_human
    rules:
      - name: duplicate-keys
        when: {duplicate_keys: true}
        then: block
      - name: key-column-duplicates    # a column of a composite key was unique and now repeats
        when: {key_column_duplicates: true}
        then: needs_human
      - name: new-null-keys
        when: {null_keys: true}
        then: warn
      - name: dropped-column
        when: {column_removed: true}
        then: needs_human
      - name: certified-downstream
        when: {downstream_tag: certified, any_change: true}
        then: needs_human
      - name: big-row-loss
        when: {removed_pct_gt: 1}
        then: needs_human
      - name: revenue-moved
        when: {column: amount, sum_change_pct_gt: 2}
        then: needs_human
      - name: wide-blast-radius
        when: {downstream_count_gt: 25}
        then: warn
      - name: pii-column-changed       # a changed column is tagged pii in Unity Catalog
        when: {changed_column_tag: pii}
        then: needs_human
      - name: certified-column-feed    # a changed column feeds a column tagged certified
        when: {downstream_column_tag: certified}
        then: needs_human

All conditions inside one ``when`` must hold (AND). Use several rules for OR.
"""

from __future__ import annotations

import fnmatch
import hashlib
import json
import warnings
from typing import Any

from bricksentry.measures import is_measure
from bricksentry.models import ColumnImpact, ImpactNode, RuleHit, TableDiff, Verdict

DEFAULT_POLICY: dict[str, Any] = {
    "default": "pass",
    "notify_owners_on": "needs_human",
    "rules": [
        {"name": "diff-failed", "when": {"diff_error": True}, "then": "needs_human"},
        {"name": "lineage-unavailable", "when": {"lineage_error": True}, "then": "warn"},
        {"name": "duplicate-keys", "when": {"duplicate_keys": True}, "then": "block"},
        {"name": "key-column-duplicates", "when": {"key_column_duplicates": True}, "then": "needs_human"},
        {"name": "null-keys", "when": {"null_keys": True}, "then": "warn"},
        {"name": "near-duplicate-keys", "when": {"near_duplicate_keys": True}, "then": "warn"},
        {"name": "dropped-column", "when": {"column_removed": True}, "then": "needs_human"},
        {"name": "type-change", "when": {"column_type_changed": True}, "then": "warn"},
        {"name": "certified-downstream", "when": {"downstream_tag": "certified", "any_change": True}, "then": "needs_human"},
        {"name": "pii-table", "when": {"tag": "pii", "any_change": True}, "then": "needs_human"},
        {"name": "pii-column-changed", "when": {"changed_column_tag": "pii"}, "then": "needs_human"},
        {"name": "row-loss", "when": {"removed_pct_gt": 1}, "then": "needs_human"},
        {"name": "many-rows-changed", "when": {"changed_pct_gt": 10}, "then": "warn"},
        {"name": "numeric-total-moved", "when": {"sum_change_pct_gt": 5}, "then": "warn"},
        {"name": "dashboard-downstream", "when": {"downstream_kind": "dashboard", "any_change": True}, "then": "warn"},
        {"name": "wide-blast-radius", "when": {"downstream_count_gt": 25}, "then": "warn"},
    ],
}

KNOWN_CONDITIONS = {
    "table", "tag", "downstream_tag", "downstream_kind", "downstream_count_gt",
    "removed_pct_gt", "added_pct_gt", "changed_pct_gt", "row_count_change_pct_gt",
    "row_count_drop_pct_gt", "column_removed", "column_type_changed", "column_added",
    "duplicate_keys", "key_column_duplicates", "near_duplicate_keys", "null_keys", "column", "sum_change_pct_gt", "null_increase_gt", "nulls_appeared",
    "any_change", "diff_error", "lineage_error",
    "changed_column", "changed_column_tag", "downstream_column_tag", "offsetting_change",
}


class PolicyError(ValueError):
    pass


class ColumnContext:
    """Column-level facts for one table: which columns the change touched, their
    Unity Catalog tags, and the downstream columns they feed."""

    def __init__(
        self,
        changed: list[str] | None = None,
        tags: dict[str, dict[str, str]] | None = None,
        downstream: list[ColumnImpact] | None = None,
    ):
        self.changed = changed or []
        self.tags = tags or {}
        self.downstream = downstream or []


def _verdict(value: Any, where: str) -> Verdict:
    try:
        return Verdict(str(value).strip().lower())
    except ValueError:
        valid = ", ".join(v.value for v in Verdict)
        raise PolicyError(f"Policy {where}: {value!r} is not a verdict. Use one of: {valid}.") from None


def _sum_move(c: Any, values: bool = True) -> str:
    """``sum(col) 0 -> 5`` or ``sum(col) +3.10%``. ``values=False`` never shows a total."""
    if c.sum_moved_from_zero:
        if not values:
            return f"sum({c.column}) moved from 0"
        return f"sum({c.column}) {_num(c.base_sum or 0)} -> {_num(c.candidate_sum)}"
    return f"sum({c.column}) {c.sum_change_pct:+.2f}%"


def _num(v: Any) -> str:
    return f"{v:,.2f}".rstrip("0").rstrip(".") if isinstance(v, float) else f"{v:,}"


def _tag_label(want: Any) -> str:
    if isinstance(want, dict):
        return ", ".join(f"{k}={v}" for k, v in want.items())
    return str(want)


class Policy:
    def __init__(self, spec: dict[str, Any] | None = None):
        spec = spec if spec is not None else DEFAULT_POLICY
        # A fingerprint of the rules, recorded on every assessment so a verdict can be
        # traced to the exact policy that produced it.
        canonical = json.dumps(spec, sort_keys=True, default=str, separators=(",", ":"))
        self.sha256 = hashlib.sha256(canonical.encode()).hexdigest()
        if not isinstance(spec, dict):
            raise PolicyError(f"A policy is a mapping with `rules:`; got {type(spec).__name__}.")
        self.default = _verdict(spec.get("default", "pass"), "default")
        self.notify_on = _verdict(spec.get("notify_owners_on", "needs_human"), "notify_owners_on")
        self.rules = spec.get("rules") or []
        for r in self.rules:
            unknown = set((r.get("when") or {}).keys()) - KNOWN_CONDITIONS
            if unknown:
                raise PolicyError(f"Rule {r.get('name')!r} uses unknown condition(s): {sorted(unknown)}")
            _verdict(r.get("then", "warn"), f"rule {r.get('name')!r}: then")
        if not self.rules and self.default == Verdict.PASS:
            # Most likely an empty or mis-indented policy file. Allowed, but never silently.
            warnings.warn(
                "bricksentry policy has no rules, so every change passes (even a 99% row loss). "
                "Use `policy: builtin:default` for the standard rules.", UserWarning, stacklevel=2)

    def evaluate(
        self,
        table: str,
        diff: TableDiff | None,
        downstream: list[ImpactNode],
        tags: dict[str, str],
        diff_error: str | None = None,
        measures: list[str] | str | None = None,
        lineage_error: str | None = None,
        columns: ColumnContext | None = None,
    ) -> tuple[Verdict, list[RuleHit]]:
        hits: list[RuleHit] = []
        for r in self.rules:
            ok, reason = _match(r.get("when") or {}, table, diff, downstream, tags, diff_error, measures, lineage_error,
                                columns or ColumnContext())
            if ok:
                hits.append(RuleHit(rule=r.get("name", "unnamed"), verdict=_verdict(r.get("then", "warn"), "then"), table=table, reason=reason))
        moved = diff.moved_during_check if diff is not None else []
        if "candidate" in moved or "unpinned" in moved:
            # Built in, not a policy rule: a result about a candidate that has since been
            # replaced, or numbers read across two versions, can't approve what will ship.
            hits.append(RuleHit(
                rule="changed-during-check", verdict=Verdict.NEEDS_HUMAN, table=table,
                reason=("a table changed while it was being checked and couldn't be pinned to one version; re-run"
                        if "unpinned" in moved else
                        "the candidate table got a new version while it was being checked; re-run")))
        if diff is not None and diff.row_filtered:
            hits.append(RuleHit(rule="row-filter", verdict=Verdict.NEEDS_HUMAN, table=table,
                                reason="a row filter hides rows from the diff ("
                                + " and ".join(diff.row_filtered) + "); counts can't be verified"))
        if diff is not None and diff.not_compared:
            hits.append(RuleHit(rule="columns-not-compared", verdict=Verdict.NEEDS_HUMAN, table=table,
                                reason="couldn't compare " + ", ".join(diff.not_compared)
                                + "; changes there can't be seen"))
        verdict = Verdict.worst([self.default] + [h.verdict for h in hits])
        return verdict, hits


def _has_tag(tags: dict[str, str], want: Any) -> bool:
    if isinstance(want, dict):
        return all(str(tags.get(k, "")).lower() == str(v).lower() for k, v in want.items())
    want = str(want).lower()
    for k, v in tags.items():
        if k.lower() == want and str(v).lower() not in ("false", "no", "0"):
            return True
        if str(v).lower() == want:
            return True
    return False


def _match(
    when: dict[str, Any],
    table: str,
    diff: TableDiff | None,
    downstream: list[ImpactNode],
    tags: dict[str, str],
    diff_error: str | None,
    measures: list[str] | str | None = None,
    lineage_error: str | None = None,
    columns: ColumnContext | None = None,
) -> tuple[bool, str]:
    columns = columns or ColumnContext()
    reasons: list[str] = []
    for cond, val in when.items():
        if cond == "column":
            continue  # modifier for sum_change_pct_gt / null_increase_gt
        if cond == "diff_error":
            if bool(diff_error) != bool(val):
                return False, ""
            reasons.append(f"diff could not run: {diff_error}")
            continue
        if cond == "lineage_error":
            if bool(lineage_error) != bool(val):
                return False, ""
            reasons.append(f"blast radius unknown, lineage lookup failed: {lineage_error}")
            continue
        if cond == "table":
            if not fnmatch.fnmatch(table.lower(), str(val).lower()):
                return False, ""
            continue
        if cond == "tag":
            if not _has_tag(tags, val):
                return False, ""
            reasons.append(f"table is tagged {val}")
            continue
        if cond == "downstream_tag":
            m = [n.name for n in downstream if _has_tag(n.tags, val)]
            if not m:
                return False, ""
            reasons.append(f"{len(m)} downstream asset(s) tagged {val}: {', '.join(m[:3])}")
            continue
        if cond == "downstream_kind":
            m = [n.name for n in downstream if n.kind == str(val).lower()]
            if not m:
                return False, ""
            reasons.append(f"{len(m)} downstream {val}(s): {', '.join(m[:3])}")
            continue
        if cond == "changed_column":
            pats = [str(v).lower() for v in (val if isinstance(val, list) else [val])]
            m = [c for c in columns.changed if any(fnmatch.fnmatch(c.lower(), p) for p in pats)]
            if not m:
                return False, ""
            reasons.append(f"changed column(s): {', '.join(m[:5])}")
            continue
        if cond == "changed_column_tag":
            m = [c for c in columns.changed if _has_tag(columns.tags.get(c, {}), val)]
            if not m:
                return False, ""
            reasons.append(f"changed column(s) tagged {_tag_label(val)}: {', '.join(m[:5])}")
            continue
        if cond == "downstream_column_tag":
            m = [c for c in columns.downstream if _has_tag(c.tags, val)]
            if not m:
                return False, ""
            shown = ", ".join(f"{c.table}.{c.column} (from {c.source_column})" for c in m[:3])
            reasons.append(f"{len(m)} downstream column(s) tagged {_tag_label(val)}: {shown}")
            continue
        if cond == "downstream_count_gt":
            if len(downstream) <= float(val):
                return False, ""
            reasons.append(f"{len(downstream)} downstream assets")
            continue

        if cond == "any_change":
            # No diff (it failed or never ran) can't prove nothing changed, so it counts
            # as a change: a gate with any_change never passes silently on a missing diff.
            changed = True if diff is None else not diff.is_identical
            if changed != bool(val):
                return False, ""
            if diff is None:
                reasons.append("no diff, so a change can't be ruled out")
            continue
        # Everything below needs a diff.
        if diff is None:
            return False, ""
        if cond == "offsetting_change":
            # Values moved up in some rows and down in others with the total unchanged.
            # true: any column; a name or list of patterns: only those columns.
            pats = None if isinstance(val, bool) else [str(v).lower() for v in (val if isinstance(val, list) else [val])]
            m = [c for c in diff.columns if c.offsetting
                 and (pats is None or any(fnmatch.fnmatch(c.column.lower(), p) for p in pats))]
            if bool(m) != bool(val):
                return False, ""
            if m:
                reasons.append(", ".join(f"{c.column} moved between rows ({c.rows_up} up, {c.rows_down} down), "
                                         "total unchanged" for c in m[:3]))
            continue
        if cond == "duplicate_keys":
            dup = diff.duplicate_keys_candidate > diff.duplicate_keys_base
            if dup != bool(val):
                return False, ""
            reasons.append(f"{diff.duplicate_keys_candidate} duplicate key(s) in candidate (base had {diff.duplicate_keys_base})")
            continue
        if cond == "key_column_duplicates":
            hit = bool(diff.key_column_duplicates)
            if hit != bool(val):
                return False, ""
            if hit:
                cols = ", ".join(f"{c} ({n} duplicated value(s))" for c, n in sorted(diff.key_column_duplicates.items()))
                reasons.append(f"key column(s) unique before the change now repeat: {cols}; "
                               f"the key given was ({', '.join(diff.keys)})")
            continue
        if cond == "near_duplicate_keys":
            hit = diff.near_duplicate_keys > 0
            if hit != bool(val):
                return False, ""
            if hit:
                ex = diff.near_duplicate_examples[:3]
                shown = "; ".join(", ".join(f"{k}={v!r}" for k, v in e.items()) for e in ex)
                reasons.append(f"{diff.near_duplicate_keys} added key(s) match an existing key apart from case, "
                               f"spaces, invisible characters or Unicode form" + (f" ({shown})" if shown else ""))
            continue
        if cond == "null_keys":
            new_nulls = diff.null_keys_candidate > diff.null_keys_base
            if new_nulls != bool(val):
                return False, ""
            reasons.append(f"{diff.null_keys_candidate} row(s) with a NULL key in candidate (base had {diff.null_keys_base})")
            continue
        if cond == "column_removed":
            if bool(diff.schema.removed) != bool(val):
                return False, ""
            reasons.append(f"columns removed: {', '.join(diff.schema.removed)}")
            continue
        if cond == "column_added":
            if bool(diff.schema.added) != bool(val):
                return False, ""
            reasons.append(f"columns added: {', '.join(diff.schema.added)}")
            continue
        if cond == "column_type_changed":
            if bool(diff.schema.type_changed) != bool(val):
                return False, ""
            reasons.append(
                "type changes: " + ", ".join(f"{k} {a}->{b}" for k, (a, b) in diff.schema.type_changed.items())
            )
            continue
        if cond in ("removed_pct_gt", "added_pct_gt", "changed_pct_gt"):
            attr = cond.replace("_gt", "")
            pct = getattr(diff, attr)
            if pct <= float(val):
                return False, ""
            reasons.append(f"{attr.replace('_pct', '')} {pct:.2f}% of rows (> {val}%)")
            continue
        if cond == "row_count_change_pct_gt":
            if abs(diff.row_count_change_pct) <= float(val):
                return False, ""
            reasons.append(f"row count changed {diff.row_count_change_pct:+.2f}%")
            continue
        if cond == "row_count_drop_pct_gt":
            if -diff.row_count_change_pct <= float(val):
                return False, ""
            reasons.append(f"row count dropped {-diff.row_count_change_pct:.2f}%")
            continue
        if cond == "sum_change_pct_gt":
            col = when.get("column")
            cols = [
                c for c in diff.columns
                if (c.sum_change_pct is not None or c.sum_moved_from_zero)
                and (c.column == col if col is not None else is_measure(c.column, diff.keys, measures))
            ]
            # A total that moves away from zero has no percentage, but it has moved.
            m = [c for c in cols if c.sum_moved_from_zero or abs(c.sum_change_pct) > float(val)]
            if not m:
                return False, ""
            reasons.append(", ".join(_sum_move(c, values=False) for c in m[:3]))
            continue
        if cond == "nulls_appeared":
            col = when.get("column")
            m = [
                c for c in diff.columns
                if (col is None or c.column == col)
                and c.base_nulls == 0 and (c.candidate_nulls or 0) > 0
            ]
            if bool(m) != bool(val):
                return False, ""
            if m:
                reasons.append("column(s) with no NULLs before now have some: " + ", ".join(
                    f"{c.column} ({c.candidate_nulls:,} NULL)" for c in m[:3]) + (f" and {len(m) - 3} more" if len(m) > 3 else ""))
            continue
        if cond == "null_increase_gt":
            col = when.get("column")
            m = [
                c for c in diff.columns
                if (col is None or c.column == col)
                and c.base_nulls is not None and c.candidate_nulls is not None
                and (c.candidate_nulls - c.base_nulls) > float(val)
            ]
            if not m:
                return False, ""
            reasons.append(", ".join(f"{c.column} nulls +{c.candidate_nulls - c.base_nulls}" for c in m[:3]))
            continue
    return True, "; ".join(reasons) or "matched"
