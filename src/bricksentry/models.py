"""Result types. Every result is a plain dataclass with a stable ``to_dict()``,
so agents can branch on fields and humans get the same data rendered as markdown."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from enum import Enum
from typing import Any


class Verdict(str, Enum):
    """Ordered from safest to most severe."""

    PASS = "pass"
    WARN = "warn"
    NEEDS_HUMAN = "needs_human"
    BLOCK = "block"

    @property
    def rank(self) -> int:
        return [Verdict.PASS, Verdict.WARN, Verdict.NEEDS_HUMAN, Verdict.BLOCK].index(self)

    @property
    def risk_tier(self) -> str:
        return {
            Verdict.PASS: "low",
            Verdict.WARN: "medium",
            Verdict.NEEDS_HUMAN: "high",
            Verdict.BLOCK: "blocked",
        }[self]

    @staticmethod
    def worst(verdicts: list[Verdict]) -> Verdict:
        return max(verdicts, key=lambda v: v.rank, default=Verdict.PASS)


@dataclass
class ColumnChange:
    column: str
    changed_rows: int
    base_nulls: int | None = None
    candidate_nulls: int | None = None
    base_sum: float | None = None
    candidate_sum: float | None = None
    samples: list[dict[str, Any]] = field(default_factory=list)
    # Signed deltas over matched rows whose value changed and is not NULL on either side
    # (numeric columns only): how many rows went up or down, and by how much in total.
    # Moving 10 from one order to another shows rows_up 1, rows_down 1, net_change 0,
    # which totals alone can't show.
    rows_up: int | None = None
    rows_down: int | None = None
    sum_increase: float | None = None  # sum of (candidate - base) where it went up, >= 0
    sum_decrease: float | None = None  # sum of (base - candidate) where it went down, >= 0

    @property
    def net_change(self) -> float | None:
        if self.sum_increase is None or self.sum_decrease is None:
            return None
        return self.sum_increase - self.sum_decrease

    @property
    def offsetting(self) -> bool:
        """Values moved up in some rows and down in others by the same total: the column
        total didn't move, though rows did. Typical of money moved between records."""
        if not self.rows_up or not self.rows_down or self.net_change is None:
            return False
        scale = max(abs(self.sum_increase or 0), abs(self.sum_decrease or 0), 1e-300)
        return abs(self.net_change) <= 1e-9 * scale

    @property
    def sum_change_pct(self) -> float | None:
        if self.base_sum in (None, 0) or self.candidate_sum is None:
            return None
        return (self.candidate_sum - self.base_sum) / abs(self.base_sum) * 100

    @property
    def sum_moved_from_zero(self) -> bool:
        """The total was zero (or had no values) and now isn't. No percentage exists for
        that, so it is reported on its own: a total going from 0 to millions has moved."""
        return self.base_sum in (None, 0) and self.candidate_sum not in (None, 0)


@dataclass
class SchemaChange:
    added: dict[str, str] = field(default_factory=dict)
    removed: dict[str, str] = field(default_factory=dict)
    type_changed: dict[str, tuple[str, str]] = field(default_factory=dict)

    @property
    def is_empty(self) -> bool:
        return not (self.added or self.removed or self.type_changed)


@dataclass
class Segment:
    column: str
    value: Any
    affected_rows: int


@dataclass
class TableDiff:
    table: str
    base: str
    candidate: str
    keys: list[str]
    base_rows: int
    candidate_rows: int
    added_rows: int
    removed_rows: int
    changed_rows: int
    unchanged_rows: int
    schema: SchemaChange
    columns: list[ColumnChange] = field(default_factory=list)
    duplicate_keys_base: int = 0
    duplicate_keys_candidate: int = 0
    null_keys_base: int = 0
    null_keys_candidate: int = 0
    segments: list[Segment] = field(default_factory=list)
    sampled_pct: float | None = None
    sample_note: str | None = None
    error: str | None = None
    notes: list[str] = field(default_factory=list)
    pinned_versions: dict[str, int | None] | None = None  # Delta versions every query read
    moved_during_check: list[str] = field(default_factory=list)  # "base" / "candidate"
    not_compared: dict[str, str] = field(default_factory=dict)  # column -> type the engine couldn't compare, or "masked"
    row_filtered: list[str] = field(default_factory=list)  # "base" / "candidate" tables with a row filter
    # With a composite key: a key column that was unique in base and has duplicated values in
    # candidate -> number of duplicated values. Catches a key chosen too wide, e.g. (order_id,
    # region) when order_id alone identifies a row.
    key_column_duplicates: dict[str, int] = field(default_factory=dict)
    # Keys the change added that match an existing key once case, surrounding spaces, invisible
    # characters and Unicode form are ignored ("C001" vs "c001 "), and a few such pairs.
    near_duplicate_keys: int = 0
    near_duplicate_examples: list[dict[str, Any]] = field(default_factory=list)

    def _pct(self, n: int) -> float:
        denom = max(self.base_rows, 1)
        return round(n / denom * 100, 4)

    @property
    def added_pct(self) -> float:
        return self._pct(self.added_rows)

    @property
    def removed_pct(self) -> float:
        return self._pct(self.removed_rows)

    @property
    def changed_pct(self) -> float:
        return self._pct(self.changed_rows)

    @property
    def row_count_change_pct(self) -> float:
        return self._pct(self.candidate_rows - self.base_rows)

    @property
    def is_identical(self) -> bool:
        return (
            self.error is None
            and self.schema.is_empty
            and self.added_rows == 0
            and self.removed_rows == 0
            and self.changed_rows == 0
            and self.base_rows == self.candidate_rows
            and self.duplicate_keys_candidate <= self.duplicate_keys_base
            and not self.key_column_duplicates
            and not self.not_compared
            and not self.row_filtered
        )

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["schema"]["type_changed"] = {
            k: {"base": v[0], "candidate": v[1]} for k, v in self.schema.type_changed.items()
        }
        d["added_pct"] = self.added_pct
        d["removed_pct"] = self.removed_pct
        d["changed_pct"] = self.changed_pct
        d["row_count_change_pct"] = self.row_count_change_pct
        d["is_identical"] = self.is_identical
        for c, cc in zip(d["columns"], self.columns, strict=False):
            c["sum_change_pct"] = cc.sum_change_pct
            c["sum_moved_from_zero"] = cc.sum_moved_from_zero
            c["net_change"] = cc.net_change
            c["offsetting"] = cc.offsetting
        return d

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> TableDiff:
        sc = d.get("schema") or {}
        schema = SchemaChange(
            added=dict(sc.get("added") or {}),
            removed=dict(sc.get("removed") or {}),
            type_changed={
                k: (v["base"], v["candidate"]) if isinstance(v, dict) else tuple(v)
                for k, v in (sc.get("type_changed") or {}).items()
            },
        )
        col_fields = {f for f in ColumnChange.__dataclass_fields__}
        cols = [ColumnChange(**{k: v for k, v in c.items() if k in col_fields}) for c in d.get("columns") or []]
        segs = [Segment(**s) for s in d.get("segments") or []]
        skip = {"schema", "columns", "segments"}
        rest = {k: v for k, v in d.items() if k in cls.__dataclass_fields__ and k not in skip}
        return cls(schema=schema, columns=cols, segments=segs, **rest)


@dataclass
class ImpactNode:
    """Something downstream of a changed table: a table, job, notebook, pipeline, dashboard, query..."""

    kind: str
    name: str
    depth: int
    via: str
    owner: str | None = None
    tags: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ColumnImpact:
    """A downstream column fed by a changed column, from Unity Catalog column lineage."""

    source_column: str  # the changed column in the assessed table
    table: str          # downstream table
    column: str         # downstream column
    depth: int
    tags: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class RuleHit:
    rule: str
    verdict: Verdict
    table: str
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {"rule": self.rule, "verdict": self.verdict.value, "table": self.table, "reason": self.reason}

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> RuleHit:
        return cls(rule=d["rule"], verdict=Verdict(d["verdict"]), table=d["table"], reason=d["reason"])


@dataclass
class TableAssessment:
    table: str
    diff: TableDiff | None
    downstream: list[ImpactNode]
    owner: str | None
    tags: dict[str, str]
    rollback: str | None
    verdict: Verdict = Verdict.PASS
    hits: list[RuleHit] = field(default_factory=list)
    summary: str = ""
    changed_columns: list[str] = field(default_factory=list)
    column_tags: dict[str, dict[str, str]] = field(default_factory=dict)  # tags on this table's changed columns
    column_downstream: list[ColumnImpact] = field(default_factory=list)
    rollback_warning: str | None = None  # e.g. newer data changes that the RESTORE would also undo
    lineage_note: str | None = None  # e.g. no lineage recorded at all, so "nothing downstream" proves little

    def to_dict(self) -> dict[str, Any]:
        return {
            "table": self.table,
            "verdict": self.verdict.value,
            "risk_tier": self.verdict.risk_tier,
            "owner": self.owner,
            "tags": self.tags,
            "summary": self.summary,
            "rule_hits": [h.to_dict() for h in self.hits],
            "diff": self.diff.to_dict() if self.diff else None,
            "downstream": [n.to_dict() for n in self.downstream],
            "changed_columns": self.changed_columns,
            "column_tags": self.column_tags,
            "column_downstream": [c.to_dict() for c in self.column_downstream],
            "rollback": self.rollback,
            "rollback_warning": self.rollback_warning,
            "lineage_note": self.lineage_note,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> TableAssessment:
        return cls(
            table=d["table"],
            diff=TableDiff.from_dict(d["diff"]) if d.get("diff") else None,
            downstream=[ImpactNode(**n) for n in d.get("downstream") or []],
            owner=d.get("owner"),
            tags=dict(d.get("tags") or {}),
            rollback=d.get("rollback"),
            verdict=Verdict(d.get("verdict", "pass")),
            hits=[RuleHit.from_dict(h) for h in d.get("rule_hits") or []],
            summary=d.get("summary", ""),
            changed_columns=list(d.get("changed_columns") or []),
            column_tags={k: dict(v) for k, v in (d.get("column_tags") or {}).items()},
            column_downstream=[ColumnImpact(**c) for c in d.get("column_downstream") or []],
            rollback_warning=d.get("rollback_warning"),
            lineage_note=d.get("lineage_note"),
        )


@dataclass
class Assessment:
    id: str
    tables: list[TableAssessment]
    verdict: Verdict
    notify: list[str] = field(default_factory=list)
    # Audit trail: when, with which bricksentry and policy, and who asked.
    created_at: str | None = None  # UTC, ISO 8601
    bricksentry_version: str | None = None
    policy_sha256: str | None = None  # fingerprint of the policy rules that produced the verdict
    triggered_by: str | None = None  # BRICKSENTRY_ACTOR, or the GitHub actor in GitHub Actions

    @property
    def hits(self) -> list[RuleHit]:
        return [h for t in self.tables for h in t.hits]

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "verdict": self.verdict.value,
            "risk_tier": self.verdict.risk_tier,
            "safe_to_ship": self.verdict in (Verdict.PASS, Verdict.WARN),
            "notify": self.notify,
            "created_at": self.created_at,
            "bricksentry_version": self.bricksentry_version,
            "policy_sha256": self.policy_sha256,
            "triggered_by": self.triggered_by,
            "rule_hits": [h.to_dict() for h in self.hits],
            "tables": [t.to_dict() for t in self.tables],
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> Assessment:
        return cls(
            id=d["id"],
            tables=[TableAssessment.from_dict(t) for t in d.get("tables") or []],
            verdict=Verdict(d["verdict"]),
            notify=list(d.get("notify") or []),
            created_at=d.get("created_at"),
            bricksentry_version=d.get("bricksentry_version"),
            policy_sha256=d.get("policy_sha256"),
            triggered_by=d.get("triggered_by"),
        )
