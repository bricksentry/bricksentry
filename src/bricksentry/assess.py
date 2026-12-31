"""The ``Bricksentry`` object: one object that the CLI, the MCP server and Python users all share.

``Sentry`` is the same class under its earlier name, kept so existing code keeps working.
"""

from __future__ import annotations

import json
import os
import re
import uuid
from datetime import datetime, timezone
from typing import Any

from bricksentry import governed
from bricksentry.backends.base import Backend, make_backend, no_time_limit
from bricksentry.config import Config
from bricksentry.diff import KeyColumnRemoved, diff_tables
from bricksentry.explain import explain_columns, explain_diff, explain_impact
from bricksentry.lineage import LineageProvider, make_lineage
from bricksentry.models import Assessment, ImpactNode, RuleHit, TableAssessment, TableDiff, Verdict
from bricksentry.policy import ColumnContext, Policy
from bricksentry.preview import rewrite_for_preview, sandbox_name, statement_head


class Bricksentry:
    def __init__(
        self,
        config: Config | None = None,
        backend: Backend | None = None,
        lineage: LineageProvider | None = None,
        policy: Policy | None = None,
    ):
        self.config = config or Config.load()
        self.backend = backend or make_backend(self.config.backend)
        self.lineage = lineage or make_lineage(self.config.lineage, self.backend)
        self.policy = policy or Policy(self.config.policy)
        self._assessments: dict[str, Assessment] = {}
        self._diffs: dict[str, TableDiff] = {}
        self._previewed: set[str] = set()  # assessment ids that came from preview_write
        self._swept: set[str] = set()  # scratch schemas already swept for old clones

    # --- building blocks --------------------------------------------------
    def diff(
        self,
        base: str,
        candidate: str,
        keys: list[str] | None = None,
        table: str | None = None,
        sample_pct: float | None = None,
        base_version: int | None = None,
    ) -> TableDiff:
        spec = self.config.spec(table or base)
        d = diff_tables(
            self.backend,
            base,
            candidate,
            keys or spec.keys,
            table=table or base,
            sample_pct=sample_pct if sample_pct is not None else self.config.sample_pct,
            segment_by=spec.segment_by,
            max_samples=self.config.max_samples,
            sample_guard=self.config.sample_guard,
            float_tolerance=self.config.float_tolerance,
            base_version=base_version,
        )
        if not spec.near_duplicate_keys and d.near_duplicate_keys:
            d.near_duplicate_keys, d.near_duplicate_examples = 0, []
            d.notes.append(f"Look-alike keys aren't flagged for {d.table} (near_duplicate_keys: false).")
        if spec.history and d.key_column_duplicates:
            cols = ", ".join(sorted(d.key_column_duplicates))
            d.key_column_duplicates = {}
            d.notes.append(f"{d.table} is a history table (history: true): {cols} may repeat; the whole key "
                           f"({', '.join(d.keys)}) is still checked for duplicates.")
        self._diffs[d.table] = d
        return d

    def downstream(self, table: str, depth: int | None = None) -> list[ImpactNode]:
        """Downstream lineage with owners and tags read afresh (see ``LineageProvider.refresh``)."""
        self.lineage.refresh()
        return self._downstream(table, depth)

    def _downstream(self, table: str, depth: int | None = None) -> list[ImpactNode]:
        return self.lineage.downstream(table, depth or int(self.config.lineage.get("depth", 3)))

    def rollback_plan(self, table: str) -> str:
        v = self.backend.current_version(table)
        if v is None:
            return (
                f"No Delta history available for {table} on this backend; "
                "take a snapshot (CREATE TABLE ... CLONE) before applying the change."
            )
        return f"RESTORE TABLE {self.backend.qualified(table)} TO VERSION AS OF {v}"

    # --- the main entry point ---------------------------------------------
    def assess(
        self,
        tables: list[str],
        candidates: dict[str, str] | None = None,
        pr: str | None = None,
        diffs: dict[str, TableDiff] | None = None,
        errors: dict[str, Exception] | None = None,
    ) -> Assessment:
        """Assess a change touching ``tables``.

        For each table: diff base vs candidate (unless a diff is supplied),
        walk downstream lineage, evaluate policy and record a rollback plan.
        """
        candidates = candidates or {}
        diffs = diffs or {}
        errors = errors or {}
        # Governance metadata (tags, owners) is read afresh for every check, never reused from an
        # earlier one: in a long-lived process a tag added since would otherwise be missed.
        self.lineage.refresh()
        results: list[TableAssessment] = []
        notify: set[str] = set()
        for table in tables:
            diff: TableDiff | None = diffs.get(table)
            err: str | None = None
            removed_keys: KeyColumnRemoved | None = None
            if table in errors:
                err = str(errors[table])
                removed_keys = errors[table] if isinstance(errors[table], KeyColumnRemoved) else None
            elif diff is None:
                cand = candidates.get(table) or self.config.candidate_for(table, pr)
                try:
                    if not self.backend.table_exists(cand):
                        raise ValueError(f"candidate table {cand} not found (did the CI build run?)")
                    diff = self.diff(table, cand, table=table)
                except Exception as e:  # report, don't crash: an agent needs a verdict
                    err = str(e)
                    removed_keys = e if isinstance(e, KeyColumnRemoved) else None
            lineage_err: str | None = None
            try:
                nodes = self._downstream(table)
            except Exception as e:  # e.g. no SELECT on system.access.table_lineage
                nodes = []
                lineage_err = _first_line(e)
            lineage_note: str | None = None
            if not lineage_err and not nodes and self.lineage.recorded(table) is False:
                days = int(self.config.lineage.get("lookback_days", 90))
                lineage_note = (
                    f"Unity Catalog has no lineage recorded for {table} in the last {days} days, so "
                    "\"nothing downstream\" may just mean nothing was recorded (a new workspace, or a table "
                    "written outside Unity Catalog). If it has dependents, list them under lineage: in "
                    "bricksentry.yml (type: static)."
                )
            owner, tags = self.lineage.owner_and_tags(table)
            measures = self.config.spec(table).measures
            cols, col_note = self._column_context(table, diff)
            verdict, hits = self.policy.evaluate(
                table, diff, nodes, tags, diff_error=err, measures=measures, lineage_error=lineage_err, columns=cols
            )
            unread = []
            if self.lineage.tags_error(table):
                unread.append(f"table tags ({self.lineage.tags_error(table)})")
            if col_note and "column tags unavailable" in col_note:
                unread.append("column tags")
            if unread:
                # A pii or certified tag that can't be read must not count as "no tag".
                hits = hits + [RuleHit(
                    "tags-unavailable", Verdict.NEEDS_HUMAN, table,
                    f"couldn't read the {' and '.join(unread)} of {table}, so rules that depend on tags "
                    "(pii, certified) couldn't be checked")]
                verdict = Verdict.worst([verdict, Verdict.NEEDS_HUMAN])
            if removed_keys is not None:
                hits = [h for h in hits if h.rule != "diff-failed"] + [RuleHit(
                    "key-column-removed", Verdict.BLOCK, table,
                    removed_keys.reason or f"the change removes key column(s) {', '.join(removed_keys.columns)}")]
                verdict = Verdict.worst([h.verdict for h in hits])
            summary = (explain_diff(diff, measures) if diff else f"{table}: diff unavailable ({err}).") + " " + (
                f"{table}: blast radius unknown, lineage lookup failed ({lineage_err})."
                if lineage_err else (lineage_note or explain_impact(table, nodes))
            ) + explain_columns(cols, col_note)
            ta = TableAssessment(
                table=table,
                diff=diff,
                downstream=nodes,
                owner=owner,
                tags=tags,
                rollback=self.rollback_plan(table),
                verdict=verdict,
                hits=hits,
                summary=summary,
                changed_columns=cols.changed,
                column_tags={c: cols.tags[c] for c in cols.changed if cols.tags.get(c)},
                column_downstream=cols.downstream,
                lineage_note=lineage_note,
            )
            results.append(ta)
            if verdict.rank >= self.policy.notify_on.rank:
                if owner:
                    notify.add(owner)
                for n in nodes:
                    if n.owner and n.kind == "table":
                        notify.add(n.owner)
        a = Assessment(
            id=uuid.uuid4().hex[:12],
            tables=results,
            verdict=Verdict.worst([t.verdict for t in results]),
            notify=sorted(notify),
            created_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
            bricksentry_version=_version(),
            policy_sha256=self.policy.sha256,
            triggered_by=_actor(),
        )
        self._remember(a)
        self._save(a)
        return a

    def _column_context(self, table: str, diff: TableDiff | None) -> tuple[ColumnContext, str | None]:
        """Which columns changed, their tags, and the downstream columns they feed.
        Lookups that fail leave that part empty and return a one-line note."""
        changed = changed_columns(diff)
        if not changed:
            return ColumnContext(), None
        notes: list[str] = []
        col_tags: dict[str, dict[str, str]] = {}
        feeds: list = []
        try:
            col_tags = self.lineage.column_tags(table)
        except Exception as e:  # e.g. no access to information_schema.column_tags
            notes.append(f"column tags unavailable ({_first_line(e)})")
        try:
            depth = int(self.config.lineage.get("column_depth", 2))
            if depth > 0:
                feeds = self.lineage.column_downstream(table, changed, depth)
        except Exception as e:  # e.g. no SELECT on system.access.column_lineage
            notes.append(f"column lineage unavailable ({_first_line(e)})")
        return ColumnContext(changed, col_tags, feeds), "; ".join(notes) or None

    # --- saved assessments -------------------------------------------------
    def _save(self, a: Assessment) -> None:
        """Save an assessment as JSON so another Bricksentry (another process, the MCP
        server, a later notebook cell) can look it up by id. Best effort."""
        folder = self.config.store_dir()
        if folder is None:
            return
        try:
            folder.mkdir(parents=True, exist_ok=True)
            (folder / f"{a.id}.json").write_text(json.dumps(a.to_dict(), default=str))
        except OSError:
            pass

    def _load(self, assessment_id: str) -> Assessment | None:
        folder = self.config.store_dir()
        if folder is None or not re.fullmatch(r"[0-9a-f]{1,64}", assessment_id or ""):
            return None
        f = folder / f"{assessment_id}.json"
        try:
            a = Assessment.from_dict(json.loads(f.read_text()))
        except (OSError, ValueError, KeyError, TypeError):
            return None
        self._remember(a)
        return a

    def preview_write(
        self,
        sql: str,
        target: str,
        keys: list[str] | None = None,
        keep: bool = False,
        expect: dict[str, int] | None = None,
    ) -> dict[str, Any]:
        """Run a write against a sandbox clone of ``target`` and return the assessment of its effect.

        ``expect``: the rows you expect the statement to touch, any of ``added``, ``removed``,
        ``changed`` (e.g. ``{"changed": 2}``). When the preview finds a different number, the
        rule ``unexpected-row-count`` fires (needs_human; ``expect_mismatch`` in bricksentry.yml
        sets the verdict). Unlisted counts aren't checked."""
        expect = _check_expect(expect)
        spec = self.config.spec(target)
        keys = keys or spec.keys
        if not keys:
            raise ValueError(f"No keys configured for {target}; pass keys=[...] to preview_write")
        clone = sandbox_name(self.config.sandbox_schema, target)
        rewritten = rewrite_for_preview(sql, target, clone, self.backend.quote)
        what = governed.describe(self.backend, target)
        if what:
            raise ValueError(governed.preview_message(target, what))
        schema = ".".join(clone.split(".")[:-1])
        created = bool(schema and self.backend.ensure_schema(schema))
        if schema and not created:
            self._sweep(schema)
        # Read the target's version (and Delta table id) first, then clone that exact version
        # and compare with it: a commit another job makes while the preview runs must not be
        # mixed into the comparison or recorded as the version that was checked.
        state = self.backend.table_state(target)
        base_version = state.get("version") if state else None
        try:
            if base_version is None:
                self.backend.clone(target, clone)
            else:
                self.backend.clone_version(target, clone, int(base_version))
        except Exception as e:
            what = governed.from_error(e)
            if what:
                raise ValueError(governed.preview_message(target, what)) from None
            raise RuntimeError(
                f"Could not clone {target} to preview the write: {_first_line(e)}. Check the table name "
                f"and that you can create tables in {schema or 'the sandbox schema'}."
            ) from None
        # CREATE OR REPLACE TABLE writes its result into a fresh sandbox table rather than
        # replacing the clone: some engines refuse to replace a shallow clone (serverless
        # applies CLUSTER BY AUTO to new tables, which a clone can't take). The clone stays,
        # for statements that read the target (CREATE OR REPLACE TABLE t AS SELECT ... FROM t).
        result = clone
        head = statement_head(rewritten)
        lead = len(rewritten) - len(head)
        m = _REPLACE_HEAD.match(head)
        if m:
            result = clone + "_out"
            rewritten = rewritten[: lead + m.start("name")] + ".".join(
                self.backend.quote(p) for p in result.split(".")) + rewritten[lead + m.end("name"):]
        before = self._sources(sql, target)
        try:
            try:
                self.backend.execute(rewritten)
            except Exception as e:
                raise RuntimeError(
                    f"The statement failed on the preview clone, so production was not touched: {_first_line(e)}"
                ) from None
            sources = self._sources_settled(before, sql, target)
            try:
                diff = self.diff(target, result, keys=keys, table=target, base_version=base_version)
            except KeyColumnRemoved as e:
                diff = None
                assessment = self.assess([target], errors={target: e})
            else:
                assessment = self.assess([target], diffs={target: diff})
                self._apply_removal_budget(assessment, diff, target, result, keys)
            if expect and diff is not None:
                self._apply_expect(assessment, diff, expect)
                self._remember(assessment)
                self._save(assessment)  # saved again: the copy assess() saved lacks the expectation
        finally:
            if not keep:
                with no_time_limit():  # drop the clone even when the call ran out of time
                    self.backend.drop(clone)
                    if result != clone:
                        try:
                            self.backend.drop(result)
                        except Exception:
                            pass
        self._previewed.add(assessment.id)
        self._record_preview(sql, target, diff, assessment, sources, state)
        out = assessment.to_dict()
        out["preview"] = {"sandbox_table": result if keep else None, "executed_sql": rewritten}
        if expect and diff is not None:
            out["preview"]["expected"] = expect
            out["preview"]["actual"] = {k: getattr(diff, f"{k}_rows") for k in expect}
        if created:
            out["preview"]["created_schema"] = schema
        return out

    def _sources(self, sql: str, target: str) -> dict[str, Any]:
        """The state of every table the statement reads besides its target (bricksentry.sources)."""
        from bricksentry import sources

        dialect = "duckdb" if getattr(self.backend, "name", "") == "duckdb" else "databricks"
        return sources.snapshot(self.backend, sql, target, dialect)

    def _sources_settled(self, before: dict[str, Any], sql: str, target: str) -> dict[str, Any]:
        """The snapshot, taken again after the preview ran: a source that changed while the
        preview read it makes the snapshot incomplete, so the hook asks instead of approving."""
        if not before.get("objects") or not before.get("complete"):
            return before
        after = self._sources(sql, target)
        from bricksentry import sources

        if sources.same_snapshot(before, after):
            return before
        if after.get("complete") and sources.only_maintenance(self.backend, before, after):
            return after  # e.g. auto-compaction on a source mid-preview: same rows, newer version
        return {"complete": False, "reason": "a source changed while the preview ran", "objects": before["objects"]}

    def _apply_removal_budget(self, assessment: Assessment, diff: TableDiff, target: str,
                              result: str | None = None, keys: list[str] | None = None) -> None:
        """Rows lost across several writes: compare the table as it was ``window_hours`` ago with
        the table after this write. Many small deletes that each pass on their own add up here.
        With the result table and its keys, rows whose key is gone count too, so inserts can't
        hide earlier deletes. Needs the table's history (Delta); a table without history isn't
        checked, but a history that can't answer (version vacuumed, too many versions) is said so."""
        budget = self.config.budget_for(target)
        if not budget or diff.error or diff.removed_rows == 0:
            return
        from datetime import timedelta

        from bricksentry.history import _ts, is_data_op

        limit = 1000
        try:
            hist = [h for h in self.backend.history(target, limit) if h.get("version") is not None]
        except Exception as e:
            if (diff.pinned_versions or {}).get("base") is not None:
                # The table has versions (the diff was pinned to one), so its history should
                # answer: a failed read is "unknown", not "nothing removed".
                self._budget_unchecked(assessment, target, budget, f"its history couldn't be read ({_first_line(e)})")
            return  # no history (not Delta): nothing to add up
        if not hist:
            return
        hours = f"{budget['window_hours']:g}"

        def utc(t):
            return t if t is None or t.tzinfo else t.replace(tzinfo=timezone.utc)

        start = datetime.now(timezone.utc) - timedelta(hours=budget["window_hours"])
        try:
            stamped = [(int(h["version"]), utc(_ts(h.get("timestamp")))) for h in hist]
        except (TypeError, ValueError):
            return self._budget_unchecked(assessment, target, budget, "its history has unreadable timestamps")
        before = [v for v, t in stamped if t is not None and t <= start]
        if before:
            base_v = max(before)
        elif len(hist) < limit:
            base_v = min(v for v, _ in stamped)  # the whole history is inside the window
        else:
            return self._budget_unchecked(
                assessment, target, budget, f"it has more than {limit:,} versions in the last {hours} h")
        cur_v = max(v for v, _ in stamped)
        if base_v >= cur_v:
            return  # no earlier write in the window: the single-change rules cover it
        then = self.backend.at_version(target, base_v)
        try:
            rows_then = int(self.backend.scalar(f"SELECT COUNT(*) FROM {then}"))
        except Exception as e:
            return self._budget_unchecked(
                assessment, target, budget,
                f"version {base_v} (the table {hours} h ago) can't be read: {_first_line(e)[:160]}. "
                f"VACUUM may have removed its files")
        if rows_then <= 0:
            return
        rows_after = diff.candidate_rows
        net_pct = 100.0 * (rows_then - rows_after) / rows_then
        gone = None
        if result and keys:
            q = self.backend.quote
            match = " AND ".join(f"c.{q(k)} IS NOT DISTINCT FROM b.{q(k)}" for k in keys)
            try:
                gone = int(self.backend.scalar(
                    f"SELECT COUNT(*) FROM {then} b WHERE NOT EXISTS (SELECT 1 FROM {result} c WHERE {match})"))
            except Exception:
                gone = None  # e.g. a key column renamed since; the net count still applies
        key_pct = 100.0 * gone / rows_then if gone else 0.0
        pct = max(net_pct, key_pct)
        if pct <= budget["max_pct"]:
            return
        writes = sum(1 for h in hist if base_v < int(h["version"]) <= cur_v and is_data_op(h.get("operation")))
        if key_pct > net_pct:
            what = (f"{gone:,} of the {rows_then:,} rows {target} had {hours} h ago (version {base_v}) are gone "
                    f"({key_pct:.1f}%), though rows added since make the row count look "
                    f"{'unchanged' if rows_after >= rows_then else f'{net_pct:.1f}% lower'}")
        else:
            what = (f"with this change {target} has {pct:.1f}% fewer rows than {hours} h ago ({rows_then:,} at "
                    f"version {base_v} -> {rows_after:,})")
        self._budget_hit(assessment, Verdict(budget["verdict"]),
                         f"{what}, over {writes} earlier write(s) and this one; the budget is "
                         f"{budget['max_pct']:g}% (removal_budget in bricksentry.yml)")

    def _budget_unchecked(self, assessment: Assessment, target: str, budget: dict[str, Any], why: str) -> None:
        """The budget applies but the history can't answer: say so rather than pass quietly.
        Never stricter than needs_human, since nothing was found to be wrong."""
        v = Verdict.WARN if budget["verdict"] == "warn" else Verdict.NEEDS_HUMAN
        self._budget_hit(assessment, v,
                         f"couldn't check the removal budget for {target}: {why}. Rows lost across earlier "
                         f"writes in the last {budget['window_hours']:g} h are unknown; check them before approving")

    def _budget_hit(self, assessment: Assessment, v: Verdict, reason: str) -> None:
        t = assessment.tables[0]
        t.hits.append(RuleHit("removal-budget", v, t.table, reason))
        t.verdict = Verdict.worst([t.verdict, v])
        assessment.verdict = Verdict.worst([x.verdict for x in assessment.tables])
        self._remember(assessment)
        self._save(assessment)

    def _record_preview(self, sql: str, target: str, diff: TableDiff | None, assessment: Assessment,
                        sources: dict[str, Any] | None = None, state: dict[str, Any] | None = None) -> None:
        """Note the preview in the ledger the Claude Code hook reads. Never fails the preview."""
        try:
            import time

            from bricksentry import ledger

            dialect = "duckdb" if getattr(self.backend, "name", "") == "duckdb" else "databricks"
            fp = ledger.fingerprint(sql, target, dialect)
            if fp is None:
                return
            ledger.record({
                "ts": time.time(),
                "fingerprint": fp,
                "target": ledger.norm_table(target),
                "base_version": (state or {}).get("version"),
                "base_id": (state or {}).get("id"),
                "verdict": assessment.verdict.value,
                "id": assessment.id,
                "rules": sorted({h.rule for h in assessment.hits}),
                "added": diff.added_rows if diff else "?", "removed": diff.removed_rows if diff else "?",
                "changed": diff.changed_rows if diff else "?",
                "identity": self._identity(),
                "tags": self._tag_names(target),
                "governance": self._governance(target),
                "config": ledger.config_fingerprint(self.config),
                "sources": sources if sources is not None else
                {"complete": False, "reason": "sources weren't recorded", "objects": {}},
            })
        except Exception:
            pass

    def _tag_names(self, table: str) -> list[str] | None:
        """The table's tags and its columns' tags as names (``pii``, ``email:pii``), read afresh;
        None when they can't be read. Names only, never values."""
        try:
            self.lineage.refresh()
            _, tags = self.lineage.owner_and_tags(table)
            if self.lineage.tags_error(table):
                return None
            cols = self.lineage.column_tags(table)
        except Exception:
            return None
        return sorted(set(map(str, tags)) | {f"{c}:{t}" for c, ts in cols.items() for t in ts})

    def _governance(self, target: str) -> dict[str, Any] | None:
        """Tags, masks, row filter and owner of the target, hashed, for the hook to compare before the write.
        None on an engine without them; ``{"unreadable": reason}`` when they couldn't be read."""
        from bricksentry import ledger

        try:
            return ledger.governance_record(self.backend.governance(target))
        except Exception as e:
            return {"unreadable": str(e)[:200] or type(e).__name__}

    def _identity(self) -> dict[str, str] | None:
        """The workspace and user the preview ran as, for the ledger. None if unknown."""
        try:
            return self.backend.identity()
        except Exception:
            return None

    def _apply_expect(self, assessment: Assessment, diff: TableDiff, expect: dict[str, int]) -> None:
        """Compare the rows the caller expected to touch with what the preview found."""
        if diff.error:
            return
        actual = {k: getattr(diff, f"{k}_rows") for k in expect}
        off = {k: (v, actual[k]) for k, v in expect.items() if actual[k] != v}
        if not off:
            return
        what = ", ".join(f"{k}: expected {e:,}, got {a:,}" for k, (e, a) in off.items())
        sampled = f" (counts from a {diff.sampled_pct:g}% sample)" if diff.sampled_pct else ""
        v = Verdict(self.config.expect_mismatch)
        t = assessment.tables[0]
        t.hits.append(RuleHit("unexpected-row-count", v, t.table, f"rows touched differ from what was expected: {what}{sampled}"))
        t.verdict = Verdict.worst([t.verdict, v])
        assessment.verdict = Verdict.worst([x.verdict for x in assessment.tables])

    def was_previewed(self, assessment_id: str) -> bool:
        """True when the assessment came from preview_write (a direct write, not a PR): made
        by this process, or found in the preview ledger (another process, or before a restart)."""
        if assessment_id in self._previewed:
            return True
        from bricksentry import ledger

        return ledger.find_by_id(assessment_id) is not None

    def preview_freshness(self, assessment_id: str) -> str | None:
        """Why a preview can no longer be relied on, or None while it still holds.

        A preview describes the target and the tables the statement reads at the versions it
        ran against. This applies the hook's checks: the preview is no older than
        ``hook.max_age_minutes`` (30), the target has had no data change since (maintenance
        commits such as OPTIMIZE don't count), and no table the statement reads has changed.
        Checks the hook settings turn off are skipped here too. Returns None for an
        assessment that didn't come from preview_write."""
        import time

        from bricksentry import ledger

        entry = ledger.find_by_id(assessment_id)
        if entry is None:
            if assessment_id in self._previewed:  # previewed here, but the ledger couldn't be written
                return ("the preview isn't in the preview ledger (it couldn't be written), so bricksentry can't "
                        "confirm the tables are unchanged since")
            return None
        hook = getattr(self.config, "hook", None) or {}

        def setting(key, default):
            v = hook.get(key, default)
            return default if v is None else v

        max_age = float(setting("max_age_minutes", 30)) * 60
        try:
            age = time.time() - float(entry.get("ts", 0))
        except Exception:
            age = max_age + 1
        if not 0 <= age <= max_age:
            return (f"the preview is {int(age // 60)} minutes old, past the {int(max_age // 60)}-minute limit "
                    "(hook.max_age_minutes)")

        def call(fn, *args):
            try:
                return True, fn(*args)
            except Exception:
                return False, None

        if bool(setting("check_version", True)):
            problem = ledger.check_target(lambda: self.backend, entry, call)
            if problem and problem[0] != "ok":
                return problem[1]
        tags_then = entry.get("tags")
        target = str(entry.get("target") or "")
        if isinstance(tags_then, list) and target:
            ok, tags_now = call(lambda: self._tag_names(target))
            if not ok or tags_now is None:
                return f"couldn't read the tags on {target}, so it can't confirm none were added since the preview"
            added = sorted(set(tags_now) - set(tags_then))
            if added:
                return (f"{target} got new tag(s) since the preview ({', '.join(added)}), which the policy may "
                        "treat differently")
        recorded = entry.get("sources")
        if bool(setting("check_sources", True)) and isinstance(recorded, dict):
            from bricksentry import sources

            problem = sources.check(lambda: self.backend, recorded, call)
            if problem:
                return problem[1]
        return None

    def _sweep(self, schema: str, older_than_hours: float = 2.0) -> None:
        """Once per schema per process: drop preview clones that a killed or aborted run
        left behind (an agent that gives up on a tool call can stop the server mid-preview).
        Only names matching preview_write's own clone pattern, older than two hours, so a
        preview that is still running elsewhere is never touched. Failures are ignored."""
        if schema in self._swept:
            return
        self._swept.add(schema)
        from bricksentry.cleanup import drop_leftovers, find_leftovers

        try:
            old, _ = find_leftovers(self.backend, schema, older_than_hours=older_than_hours)
            old = [t for t in old if "__preview_" in t.split(".")[-1]]
            if old:
                drop_leftovers(self.backend, old)
        except Exception:
            pass

    # --- alerts ---------------------------------------------------------------
    def check_change(
        self,
        table: str,
        keys: list[str] | None = None,
        version: int | None = None,
        since: Any = None,
        sample_pct: float | None = None,
    ):
        """Assess a change that already landed in ``table`` (from its Delta history).

        Returns ``(assessment, change)``. By default the newest data change is checked; pass
        ``version`` for a specific one, or ``since`` (a timestamp) to check everything after it
        as one change. The table is only read; see :mod:`bricksentry.history`.
        """
        from bricksentry.history import check_change

        return check_change(self, table, keys=keys, version=version, since=since, sample_pct=sample_pct)

    def notify(self, assessment: Assessment, pr: str | None = None, force: bool = False) -> list[str]:
        """Send a Slack / Teams alert for ``assessment`` if configured. Never raises."""
        from bricksentry.notify import NotifySettings, send

        try:
            settings = NotifySettings.from_config(self.config.notify)
        except ValueError as e:
            return [f"notify: bad config ({e})"]
        return send(assessment, settings, pr=pr, force=force)

    _MAX_IN_MEMORY = 500  # a long-lived server shouldn't grow forever; older ones reload from the store

    def _remember(self, a: Assessment) -> None:
        self._assessments.pop(a.id, None)
        self._assessments[a.id] = a
        while len(self._assessments) > self._MAX_IN_MEMORY:
            self._assessments.pop(next(iter(self._assessments)))

    # --- lookups for agents -------------------------------------------------
    def get_assessment(self, assessment_id: str) -> Assessment | None:
        return self._assessments.get(assessment_id) or self._load(assessment_id)

    def get_diff(self, table: str) -> TableDiff | None:
        return self._diffs.get(table)


def _version() -> str:
    from bricksentry import __version__  # imported late: bricksentry/__init__ imports this module

    return __version__


def _actor() -> str | None:
    """Who asked for the check: BRICKSENTRY_ACTOR if set, else the GitHub actor in
    GitHub Actions. Nothing is read from the machine itself."""
    if os.environ.get("BRICKSENTRY_ACTOR"):
        return os.environ["BRICKSENTRY_ACTOR"].strip()[:200]
    if os.environ.get("GITHUB_ACTOR"):
        return "github:" + os.environ["GITHUB_ACTOR"].strip()[:200]
    return None


def _first_line(e: Exception, limit: int = 200) -> str:
    """A short, single-line error for verdict reasons and alerts."""
    text = (str(e).strip().splitlines() or [type(e).__name__])[0]
    return text if len(text) <= limit else text[: limit - 1] + "…"


def changed_columns(diff: TableDiff | None) -> list[str]:
    """Columns a change touched: changed values, dropped or retyped, or new NULLs."""
    if diff is None or diff.error:
        return []
    out: list[str] = []
    for c in diff.columns:
        if c.changed_rows or (
            c.base_nulls is not None and c.candidate_nulls is not None and c.candidate_nulls > c.base_nulls
        ):
            out.append(c.column)
    out += list(diff.schema.removed) + list(diff.schema.type_changed)
    return list(dict.fromkeys(out))


_REPLACE_HEAD = re.compile(
    r"^\s*(?:CREATE\s+OR\s+REPLACE\s+TABLE|REPLACE\s+TABLE)\s+(?P<name>(?:`[^`]+`|\"[^\"]+\"|[\w\-]+)"
    r"(?:\.(?:`[^`]+`|\"[^\"]+\"|[\w\-]+))*)",
    re.IGNORECASE,
)


def _first_line(e: BaseException) -> str:
    """The useful part of an engine error: its first line, trimmed."""
    text = str(e).strip()
    line = text.splitlines()[0] if text else type(e).__name__
    return line if len(line) <= 300 else line[:297] + "..."


# The class's earlier name. Kept as an alias so code written for 0.1.37 and earlier keeps working.
Sentry = Bricksentry


_EXPECT_KEYS = ("added", "removed", "changed")


def _check_expect(expect: dict[str, Any] | None) -> dict[str, int] | None:
    """Validate ``expect``: counts of added, removed and/or changed rows, each a whole number >= 0."""
    if not expect:
        return None
    if not isinstance(expect, dict):
        raise ValueError("expect must be a mapping such as {\"changed\": 2}")
    out: dict[str, int] = {}
    for k, v in expect.items():
        k = str(k).lower().removesuffix("_rows")
        if k not in _EXPECT_KEYS:
            raise ValueError(f"expect: unknown count {k!r}; use added, removed or changed")
        if isinstance(v, bool) or not isinstance(v, int) or v < 0:
            try:
                v = int(str(v))
            except ValueError:
                raise ValueError(f"expect: {k} must be a whole number >= 0, got {v!r}") from None
            if v < 0:
                raise ValueError(f"expect: {k} must be a whole number >= 0, got {v!r}")
        out[k] = v
    return out
