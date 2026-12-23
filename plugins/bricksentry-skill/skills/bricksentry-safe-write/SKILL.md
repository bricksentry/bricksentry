---
name: bricksentry-safe-write
description: Preview a data change with bricksentry before it runs. Use whenever you are about to run MERGE INTO, UPDATE, DELETE, INSERT INTO or CREATE OR REPLACE TABLE on an existing Delta table in Unity Catalog or Databricks, in any schema, and when asked whether a data change is safe to ship or how to undo one. Use it alongside general SQL-writing guidance, before the write runs.
license: Apache-2.0
---

# Safe writes with bricksentry

bricksentry runs a write on a disposable clone of the table, diffs the result against
production, checks Unity Catalog lineage for what reads the table, and applies the team's
policy. It returns one verdict: `pass`, `warn`, `needs_human` or `block`. Rules decide the
verdict, not a model, so follow it exactly.

How to reach bricksentry depends on where you run: MCP tools, Python in a Databricks
notebook, or the `bricksentry` CLI. See [references/setup.md](references/setup.md). The steps
below use the MCP tool names; the Python functions in `bricksentry.agent_tools` have the same
names and arguments.

## The loop, for every write to a production table

1. **Plan.** `whats_downstream(table)` before you edit. Note the owners and any downstream
   assets tagged `certified` or `pii`. Pass `columns=[...]` when you will change specific columns.
   An empty list doesn't always mean nothing reads the table: Unity Catalog can take 10 to 15
   minutes to record lineage for new tables and jobs. For a table created recently, say so.
2. **Keep the undo.** `rollback_plan(table)` and keep the returned `rollback_sql` in your reply,
   the PR or the job log. Do this before anything is applied.
3. **Preview.** `preview_write(sql, target)` for a single statement that has not run yet.
   Write `{{target}}` where the table name goes, or the full three-part name. For a pipeline
   change already built into candidate (dev or PR) tables, use `assess_change(tables)` instead.

   **Say how many rows you mean to touch.** When you know (fix 2 orders, delete 10 test rows),
   pass `expect={"changed": 2}` (any of `added`, `removed`, `changed`). If the preview finds a
   different number, `unexpected-row-count` fires: stop and explain the difference, don't widen
   the expectation to match.

   **Get the key right; the verdict depends on it.** The key is the column or columns that
   identify one row in the table *as it is now* (usually its business id, such as `order_id`).
   If it's in `bricksentry.yml` under `tables:`, use that; otherwise pass `keys=[...]`.
   - It is **not** the MERGE's `ON` columns. A MERGE that matches on `order_id AND region` can
     insert a second row for an existing `order_id`; with `region` in the key, that duplicate is
     invisible and the change looks like clean new rows.
   - A key from `bricksentry.yml` was chosen by the team: use it as is. If you choose the key
     yourself, check it: `SELECT COUNT(*), COUNT(DISTINCT order_id) FROM <table>` must give equal
     counts, using the smallest set of columns that passes. If you can't run SQL yourself (a
     sandboxed shell often can't use the user's Databricks sign-in), preview with the key you
     think is right and read `duplicate_keys_base` in the result: above 0 means the key doesn't
     identify one row in the current table, so ask the user. If no column is unique, or you're
     unsure, ask the user. Never guess: a wrong key hides duplicates or makes every row look changed.
   - Say which key you used when you report the verdict. If the result has a
     `key-column-duplicates` hit, a column you included in the key was unique and now repeats:
     the key was too wide, so treat it like duplicate keys.
4. **Decide.** `safe_to_ship(id)` with the `id` from step 3, then do exactly what `next_step` says:
   - `pass`: go ahead.
   - `warn`: go ahead, and put every warning in your reply or the PR description.
   - `needs_human`: do not apply it. Show the user the report and the reviewers listed in the
     result's `notify` field (it's a field, not a tool), and wait for a person to approve.
   - `block`: do not apply it. Fix the causes in `rule_hits`, then preview again.
   - A full refresh (rewriting the whole table) gets `needs_human` under `builtin:agent-safe`
     by design, from `many-rows-changed`. Tell the user. A job that refreshes on purpose should
     use its own policy (for example `builtin:default`); that is the user's choice, not yours.
5. **Apply** only after `pass` or `warn`, the same statement you previewed, unchanged. If you
   change the statement, preview it again. If you have no way to run SQL on the workspace, give
   the user that exact statement to run.
6. **Report** the verdict, the row counts (added, removed, changed), what is downstream, and
   the `rollback_sql`. `explain_diff(assessment_id)` turns the diff into plain sentences for a
   PR description or a reviewer.

## Never

- Never run a write on production before its preview verdict is `pass` or `warn`.
- Never treat an error, a refusal or a missing verdict as `pass`. If bricksentry can't check a
  change, a person decides. Say so plainly.
- Never work around a verdict: don't edit `policy.yml`, `bricksentry.yml` or `agent_tables`,
  split a statement, rename the target or switch tables to get a better answer.
- Never run a `RESTORE` without showing the user what it also undoes. `check-last-change`
  warns when newer writes landed after the change.
- Never copy row values from production into your reply. bricksentry gives agents counts,
  columns and verdicts on purpose.

## When a tool returns an error

- **The SQL warehouse is stopped, starting or busy:** tell the user, and retry once after it shows
  Running. Don't apply the write in the meantime.
- **"No bricksentry.yml found":** the agent was started outside the project folder. Ask the user
  to start it from the folder with `bricksentry.yml`, or to set `BRICKSENTRY_CONFIG`.
- **A time limit was reached:** nothing was decided. Retry once; for a very large table, suggest
  `sample_pct` in `bricksentry.yml`.
- **A tool call is denied with "bricksentry: no preview of this exact statement" (Claude Code
  hook):** call `preview_write` with that exact SQL and target, follow the verdict, then run the
  statement unchanged. "changed since the preview" means preview again. "ran on a different
  workspace" means the preview was for another workspace: preview it in this one. Don't reword the
  statement or run it another way to get past the hook.

## What bricksentry refuses, and what to do instead

- **DROP, TRUNCATE, ALTER, GRANT, or more than one statement:** preview one statement at a time.
  Schema and permission changes need a person.
- **A write wrapped in a CTE (`WITH ... INSERT`):** move the CTE into the statement's `SELECT`
  (`INSERT INTO t WITH x AS (...) SELECT ...`).
- **A table outside `agent_tables`:** you aren't allowed to check it. Ask the user; don't edit the list.
- **Tables with column masks or row filters:** Databricks can't clone them, so they can't be
  previewed. Tell the user and suggest previewing on the table that feeds it, or a dev copy.

## After a pipeline has run

To check a change that already landed, for example after a scheduled MERGE, run
`bricksentry check-last-change <table>`. It compares the table before and after its latest data
change and prints the verdict and the `RESTORE` to undo it.

## Reading the CLI's exit code

`bricksentry preview` exits 1 only at `--fail-on` (default `block`), so a `needs_human` verdict
exits 0. Pass `--fail-on needs_human` in scripts, or read the verdict from `--format json`;
don't rely on the exit code alone.
