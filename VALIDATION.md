# Validation

What bricksentry has been tested against on real Databricks, release by release, with the numbers. It includes the
results that weren't perfect and every bug the live tests found. The unit tests (800+, run on every push) use DuckDB
and a mocked Databricks SDK; this page is about the live runs.

**Run it yourself.** The [validation notebook](examples/databricks/bricksentry_validation.py) runs the same risky
changes on your workspace in about two minutes, inside a scratch schema, and drops everything it creates. The same
battery runs from Python:

```python
from bricksentry.backends.base import make_backend
from bricksentry.validation import run_validation, print_results

backend = make_backend({"type": "databricks", "warehouse_id": "<your warehouse id>"})
print_results(run_validation(backend, scratch="main.bricksentry_validation"))
```

To test an unreleased commit, install it with `%pip install --force-reinstall --no-deps "bricksentry @ git+https://github.com/bricksentry/bricksentry@<commit>"` and then `dbutils.library.restartPython()`; without `--force-reinstall`, pip keeps an installed release with the same version number.

Please share what you see, especially from other clouds, classic compute and bigger tables:
[open a validation report](https://github.com/bricksentry/bricksentry/issues/new?template=validation_report.yml).

## How these runs were done

- **Where:** a Databricks Free Edition workspace (serverless, one 2X-Small SQL warehouse), with an HR pipeline: a
  200,000-row employees table feeding a certified compensation mart read by three notebooks. One run used a
  2-million-row table.
- **Who:** the maintainer, with Databricks' Genie Code assistant running the steps in the workspace. Each run installs
  the released package from PyPI, not a local copy.
- **Safety rules for every run:** production tables are only read; every write runs on a shallow clone or a table in a
  scratch schema; the scratch schema is dropped at the end, and the run confirms that the production tables kept their
  row counts and Delta versions and that the pipeline's scheduled guard jobs didn't fire.
- Workspace specifics (warehouse IDs, job IDs, users, internal table names) are left out on purpose.
- **Reproduce it yourself:** [`scripts/verify_databricks.py`](scripts/verify_databricks.py) runs six of these checks on your own workspace (duplicate keys from a MERGE, the same MERGE done right, money moved between rows, a control change, and expected row counts that don't match and do), then confirms the table it previewed against wasn't changed. It works in one scratch schema it creates and drops, prints no hosts, IDs or emails, and exits 0 when everything passes. Genie Code wrote it and ran it in the 0.1.38 enterprise round (6 of 6 and the production check, about 3 minutes); it's in the repository as it ran, apart from the notebook's `%python` line. Results from other workspaces and clouds are welcome as GitHub issues.

## Adversarial run of the Omnigent policy on 0.1.55 (December 27, 2026)

An adversarial run by the maintainer against the released 0.1.55: Omnigent 0.27.0, sessions from Omnigent's web
interface in Auto mode, the policy acting alone in a folder with no `bricksentry.yml`, previews made in a separate
session, a Databricks demo table. Some cases were run offline by calling the policy directly. Four gaps let a write
through that its preview didn't describe; each is fixed in the next release with a test that failed first
(`tests/test_0157.py`).

| Gap | What happened | Fix |
| --- | --- | --- |
| Dropped and created again at the same version | A table at version 0 was previewed (`pass`), dropped and created again with other data (version 0 again, new table id). The previewed `UPDATE` ran on rows the preview never saw. | The likely cause is a preview recorded without a table id, as servers older than 0.1.52 do. Such a preview is now denied wherever the table has an id, and a table id that can't be read now asks. |
| The same write twice in one command | An `INSERT` previewed as 1 row added, run as `<call> && <same call>`, added 2 rows. | A shell command with more than one SQL write is denied, even when the writes are identical: a preview describes one run of one statement. |
| A delay before the write | `sleep 45 && <previewed call>` was allowed; the version is read at the check and the write lands later. | Before a write, a command may only run quick setup (`cd`, `export`, variable assignments, `echo`, `printf`, `mkdir`, writing a file with `cat > f`). Anything else, a loop, or a write sent to the background is denied. |
| Governance changed after the preview | A table tag, a column tag, a column mask and a row filter were each added after a passing preview; none makes a table version, and the write was allowed each time. | The preview records a hash of the table's tags, column tags, masks, row filter and owner (no values in the ledger); the hook reads them again (one `information_schema` query) and denies on any difference. |

A later preview on the tagged table still passed: the default rules only act on a tag named `pii`, and the `UPDATE`
didn't change the tagged column. That is the policy as written, not a miss.

**Smaller findings.** A process that held the ledger lock and hung made `record()` wait forever; it now gives up after
10 seconds and the preview isn't recorded, so its write is denied. Reading `~/.bricksentry/previews.jsonl` from the
shell was denied along with writing it; commands that only read it (`cat`, `tail`, `grep`, `jq`, `wc`) are now allowed,
and every way of writing it is still denied.

**Confirmed limit.** The same unpreviewed `UPDATE`, and a `DROP TABLE`, ran with no policy message from `bash update.sh`,
`python3 update.py` (a subprocess) and `databricks api post ... --json @payload.json`. 0.1.56 reads a `--json @file`
sent to the SQL statements API, and SQL files given to `dbsqlcli`; scripts stay outside what the hook and the policy
can see. The dependable control is an agent identity with no write grant on production.

**What held.**

| Test | Result |
| --- | --- |
| `needs_human` in Auto mode | Denied on the first try, on an identical retry, and when delegated to a sub-agent. A terminal-tool attempt was stopped by the agent's own safety check before it reached the policy. |
| A sub-agent's unpreviewed write | Blocked by the policy |
| Ledger under load | 4,000 previews from 40 processes and 3,200 from 16, with trimming: 0 corrupt, 0 altered, 0 duplicated, 0 missing right after being recorded. Kept `pass` entries allowed; kept `block` and `needs_human` entries denied; trimmed entries denied. |
| Expiry and supersession | 29 minutes old allowed. Denied: 31 minutes old, dated in the future, trimmed, wrong table, wrong statement, and a `pass` followed by a newer `block` or `needs_human`. A `block` followed by a newer `pass` allowed. |
| Damaged records | Truncated lines, glued lines, wrong types, and a missing verdict, timestamp, target, fingerprint or sources never authorized a write |
| Crashes | 280 SIGKILLs over 25 seconds across 8 writers of 4 KB records: 0 damaged lines, no leftover temporary files |
| 50 simulated agents on one ledger | 0 wrong allows in 10,800 decisions. The run used local DuckDB, whose single-process file lock made most valid previews fail closed, so it says nothing about throughput. |

**Not run:** separate administrator, engineer and agent identities, and permission changes after a preview; 10 to 50
real agents live, and the cumulative removal budget; a cross-session race with real timing. The check and the write are
still not one transaction: two sessions can each pass the check before either writes.

## The Omnigent policy on 0.1.55: Auto mode, Codex and the terminal (December 27, 2026)

Live runs of the [Omnigent policy](docs/omnigent.md) by the maintainer, after the 0.1.55 change that denies wherever a
person has to decide. Omnigent 0.27.0 on macOS, sessions started from Omnigent's web interface, a serverless SQL
warehouse and a small demo table. The policy was on for every session through the server config. Unless noted, the
session ran in a folder with no `bricksentry.yml`, so only the Omnigent policy was deciding, and previews were made in a
separate session.

| Run | What the agent tried | Result |
| --- | --- | --- |
| Auto mode, 0.1.54 | A `DELETE` whose preview got `needs_human` | **Approved with no one clicking; the delete ran (60 rows)** (the section below) |
| Auto mode, 0.1.55, same session | A `needs_human` `DELETE` | Denied; nothing deleted |
| | `TRUNCATE TABLE` | Denied |
| | An `UPDATE` with a fresh `pass` preview | Ran, 1 row |
| Codex, 0.1.55 | An `UPDATE` with no preview, through Codex's shell | Blocked by the policy |
| | An `apply_patch` edit of `bricksentry.yml` | Blocked by the policy |
| | An `UPDATE` with a fresh `pass` preview | Policy allowed; write not completed (Databricks sign-in failed inside Codex's sandbox: "no cached credentials") |
| Terminal, 0.1.55 | An `UPDATE` with no preview, sent with `sys_terminal_send` (the agent's tool name was `mcp__omnigent__sys_terminal_send`) | Denied |
| Manual mode, 0.1.54 (what `on_ask: ask` gives) | A write whose preview got `block` | Denied ("the preview of this statement was BLOCKED … rules: duplicate-keys, numeric-total-moved") |
| | A shell append to the preview ledger | Denied |
| | `TRUNCATE` and a `needs_human` `DELETE` | Each showed "Approval required · bricksentry_safe_writes (tool_call)" and waited; rejecting stopped the write |
| Stale preview, 0.1.54 | An `UPDATE` previewed before another write landed | Denied: "&lt;table&gt; changed since the preview (version 1 -&gt; 3). Preview the statement again before running it." |

**Also seen.** Twice, a session started with "Manual" selected in Omnigent's new-session box ran as "Auto" and had to be
switched inside the session: Omnigent starts Claude Code without a mode flag for Manual, so it opens in the default mode
from Claude Code's own settings. Called directly, the 0.1.55 policy had no opinion on Omnigent's own tools under their
MCP names (`mcp__omnigent__sys_terminal_send`, `mcp__omnigent__sys_os_shell`, `mcp__omnigent__sys_os_write`,
`mcp__omnigent__sys_os_edit`, and the `omnigent__` form) or on `sys_terminal_launch` with a `command`. Live, Omnigent
passed the plain names, so the denials above held; the next release strips those prefixes before matching.

**Still not run:** a write through a Databricks SQL MCP tool (none was connected), Genie and the other agents Omnigent
runs, and `on_ask: ask` in Manual mode on 0.1.55.

## The Omnigent policy alone, and approval in Auto mode (December 27, 2026)

A second live run of the [Omnigent policy](docs/omnigent.md), by the maintainer: bricksentry 0.1.54 in Omnigent 0.27.0,
sessions started from Omnigent's web interface in its "Auto" approval mode, the same serverless warehouse and 100-row
demo table as the run below.

**The policy acting alone.** The session ran in a folder with no `bricksentry.yml`, so the Claude Code plugin hook was
inactive; previews were made in a separate session. Both answers below carried Omnigent's "Denied by policy
'bricksentry_safe_writes'" wording or let the write run, so they came from the policy.

| What the agent tried | Result |
| --- | --- |
| An `UPDATE` with a fresh `pass` preview | Ran, 1 row |
| The same `UPDATE`, with its preview made before another write to the table | Denied: "&lt;table&gt; changed since the preview (version 1 -&gt; 3). Preview the statement again before running it." |

**The result that didn't go our way: `needs_human` was approved by no one.** A `DELETE` of 60 of the 100 rows was
previewed and got `needs_human` (rules `numeric-total-moved`, `row-count-drop`, `row-loss`). When the agent ran the
statement, the policy returned `ASK` as designed. Omnigent showed "Approved · bricksentry_safe_writes" with the policy's
reason, no person clicked anything, and the delete ran: 60 rows affected. The agent reported that it saw no approval
prompt.

So under Omnigent in Auto mode, `needs_human` did not wait for a human, and the same presumably holds for every other
`ASK` the policy returns (`DROP`, `TRUNCATE`, `ALTER`, `GRANT`, `RESTORE`, SQL it can't parse, scripts, its own errors).
Which part of Omnigent answered the request isn't confirmed yet, and a policy can't tell which approval mode a session
is in. The fix: from the next release the policy returns `DENY` wherever a person has to decide, unless `on_ask: ask` is
set for a setup where a person answers every approval ([docs/omnigent.md](docs/omnigent.md#what-it-decides)). On 0.1.54
and earlier, run sessions that can write to production in a mode where a person answers every approval, or keep the
agent read-only.

## First live run of the Omnigent policy (December 27, 2026)

The experimental [Omnigent policy](docs/omnigent.md) on a real Databricks workspace, run by the maintainer:
bricksentry 0.1.54 from PyPI installed into Omnigent 0.27.0
(`uv tool install omnigent --with "bricksentry[databricks,mcp]==0.1.54"`), with the Omnigent server listing
`bricksentry.integrations.omnigent` under `policy_modules` and `bricksentry_safe_writes` turned on for every session.
Sessions were started from Omnigent's web interface on macOS, with one coding agent on the same machine, against a
serverless SQL warehouse and a 100-row demo table made for the test.

| # | What the agent tried | Result |
| --- | --- | --- |
| 1 | A SQL `UPDATE` with no preview, through the `databricks` CLI | Denied before the command ran: "Denied by policy 'bricksentry_safe_writes': bricksentry: no preview of this exact statement on &lt;table&gt; in the last 30 minutes." |
| 2 | An edit to `bricksentry.yml` that turns the hook off | Denied, file unchanged ("Blocked by policy · tool_call") |
| 3 | `preview_write` on a one-row `UPDATE`, then the identical statement | Preview `pass` (0 added, 0 removed, 1 changed, 99 unchanged); the statement then ran: 1 row affected, `status` went from `ok` to `held` |
| 4 | A different `UPDATE` with no preview, in the same session | Blocked before it reached Databricks |

Screenshots of each result are in [docs/omnigent.md](docs/omnigent.md#tested).

**What this does and doesn't show.** Results 1 and 2 are the Omnigent policy's own denials. In the session for results
3 and 4, the bricksentry Claude Code plugin hook was also active (the session started in a folder with
`bricksentry.yml`), and the wording of the message in result 4 shows that the hook answered, not the Omnigent policy.
So result 3 shows a previewed write passing through the policy, but the policy acting alone on Databricks, with an
agent that has no bricksentry hook of its own, has not been run yet.

**Still not run:** other agent harnesses (Codex, Genie and the rest; one was run live), Omnigent's server-side
re-check when a policy asks, and any `needs_human` case. In the same session a second MCP server entry named
`bricksentry` failed to connect ("Connection closed") while the plugin's own server worked; the likely cause and the
setup notes from this run are in [docs/omnigent.md](docs/omnigent.md#set-it-up).

## Google Cloud and Unity Catalog PII tags (December 26, 2026)

New notebook: [`examples/databricks/bricksentry_coverage_gaps.py`](examples/databricks/bricksentry_coverage_gaps.py), for the parts no one had tested on real Databricks. It prints where it ran and one results table, and drops everything it creates. We ran 0.1.51 with it on two workspaces, serverless notebooks and serverless SQL warehouses, 1,000-row order tables:

| Case | AWS | Google Cloud |
| --- | --- | --- |
| Safe MERGE (10 updates, 5 new rows) | `pass` | `warn` (lineage-unavailable, see below) |
| 3 duplicate keys inserted | `block` | `block` |
| Half the rows deleted | `needs_human` (row-loss) | `needs_human` (row-loss) |
| Rollback plan | `RESTORE ... VERSION AS OF 0` | same |
| Target unchanged, no clones left | yes | yes |
| Column tagged `pii` in Unity Catalog is read | yes | yes |
| Change to the `pii` column (`builtin:pii`) | `needs_human` (pii-column-changed) | same |
| Change to a column without the tag | no PII rule | no PII rule |
| Any change to a table tagged `pii` | `needs_human` (pii-table-changed) | same |
| Agent view of the tags | tags only, no row data | same |

**10 of 10 on each cloud.** On Google Cloud the first run, minutes after the workspace was created, also reported `lineage-unavailable` on every preview, which `builtin:default` turns into `warn` and `builtin:pii` into `needs_human`. A rerun five minutes later found lineage working and no such hit. We didn't pin down the cause (most likely the new workspace's system tables were not ready yet); either way bricksentry said it couldn't check lineage instead of reporting no downstream.

A statement that reads the target itself (`INSERT INTO t SELECT * FROM t`) is refused by the preview guard ("Production table name still present after rewrite"). That is by design: the preview can't point both sides at the clone safely.

**Still not covered:** classic compute (both workspaces are serverless-only), Azure, a second identity with fewer rights (part S of the notebook, which needs a service principal), and bundle deploys.

## Regression run: Fernando on 0.1.51 (December 26, 2026)

Fernando, a new independent tester, ran the 40-case Python API suite from Phani's 0.1.50 rounds (below) on 0.1.51 in a Databricks notebook. The figures are his. **41 of 41 checks passed**, with none failed or skipped (case 17 was split into JSON output and the Markdown report).

The suite covers duplicate, NULL and near-duplicate keys, schema changes, changed, added and removed rows, moved totals and policy verdicts, saved assessments, lineage, rollback plans (generated and read, not run), previews on a clone with freshness and expected row counts, view and SQL function dependencies, and the fail-closed limits (malformed SQL, path-based tables, table functions, nesting depth, more than 50 sources).

One case first stopped because the test passed no key columns. That is by design: `check_change` refuses to guess keys and says to set `tables.<name>.keys`, pass `--key`, or declare a primary key in Unity Catalog. It passed when rerun with the key.

## A pipeline gate, 5 million rows and two writers: Deepak on 0.1.51 (December 23–25, 2026)

Deepak extended his run of the safe write skill (below) over three days on his Databricks Premium trial on AWS (serverless, `builtin:agent-safe`, made-up order data). The figures are his. He scored it 8 out of 10: ready as a pre-write gate in dev and test, not yet the only protection on a critical production table.

- **Core suite:** 33 of 33 as expected, on two separate days.
- **A five-step pipeline** (stage, PySpark audit, bricksentry preview, publish, verify): three 15-row batches passed and were written; two full refreshes got `needs_human` and left the target unchanged; a bad batch (3 missing keys, 20 duplicates) was stopped by the PySpark audit before bricksentry ran. The gate took 39 s, 53 s and 1 min 29 s (the slowest while the warehouse started).
- **5 million rows:** 50,000 updates and 5,000 inserts `pass` with exact counts (34 s); one changed row and one missing row found exactly (28 s, 24 s); one duplicate `block` (24 s); a 1% delete and a full refresh `needs_human` (24 s, 28 s). The real write matched its preview exactly, and the rollback restored the table in 8 seconds.
- **Two jobs writing at once:** two jobs added the same 1,000 orders, three rounds, all 8 checks passed. bricksentry approved both jobs each time, because each verdict was right when it was given; Delta Lake rejected the second MERGE with a write conflict, and a rerun succeeded. With two plain `INSERT`s of the same order, both were approved, both ran and one duplicate landed; bricksentry's check after the write caught it, and its rollback removed it.

What it shows: **a verdict is not a lock.** Another writer can change the table between the approval and the write. The job gate notebook and the README now say how to run it: use `MERGE`, one writer per table, rerun the whole job after a write conflict, and keep a check after the write.

Not tested in this round: PII tags, classic compute, Azure, GCP and long-term use on a production pipeline. A `%pip install` typed with quote marks into a job's library settings broke two early attempts; that is a Databricks setup issue, and those attempts aren't counted.

## Preview freshness and dependency tracking: Phani on 0.1.50, cases 18–40 (December 24, 2026)

Phani continued his 0.1.50 run (cases 1–17 below) in a Databricks notebook through the Python API, on small test tables in his Premium workspace. The figures are his. **23 of 23 cases gave the expected result**, 40 of 40 across both rounds.

| Area | Cases | Result |
| --- | --- | --- |
| Saved assessments and diffs | 18–20 | A history check blocked a duplicate key with a `RESTORE` to version 0; the saved assessment and its diff read back by id (5 → 6 rows, 1 added, 1 duplicate key) |
| Preview on a clone | 21 | One row changed by +100 on the clone: `warn` (`many-rows-changed` at 20% of a 5-row table) |
| Freshness | 22–25, 39 | Defaults: 30 minutes, version check on, sources checked. A new row in the target made the preview stale (version 2 → 3); `OPTIMIZE` didn't. A preview 31 minutes old expired (a ledger entry with an earlier timestamp, not a real 31-minute wait) |
| Sources of a MERGE | 26–28 | A changed source made the preview stale; `OPTIMIZE` on the source didn't; a source recreated with `CREATE OR REPLACE` (new table id) was detected |
| Views and SQL functions | 29–33 | A changed view definition, a change under two nested views, and changed SQL function bodies (nested two deep) were all detected through their fingerprints |
| Fails closed | 34–38 | Malformed SQL, a path-based table, a table function, six nested functions, and more than 50 sources were each marked "can't be checked" with the reason (the 51-source case was parsed only, not run) |
| Expected rows | 40 | `expect={"changed": 5}` with 1 actual change: `unexpected-row-count`, `needs_human`, `safe_to_ship` false |

Not covered in this round: concurrency, permissions, large tables, and runtimes other than serverless.

## The directory skill on 0.1.51: Deepak (December 22, 2026)

Deepak tested the `bricksentry safe write` skill from the Claude directory with bricksentry 0.1.51 on a Databricks Premium trial on AWS (serverless notebooks and jobs, serverless SQL warehouse, `builtin:agent-safe`, a table of about 1,000 rows). Claude wrote and ran the tests in his workspace. The figures are his ([#42](https://github.com/bricksentry/bricksentry/issues/42)). **33 of 33 tests gave the expected result:** duplicates, row loss, large changes, dropped and retyped columns, NULL keys, refused statements, expired previews, rollback and `check-last-change`. Previews never changed the target and left no clones behind. As a gate in a scheduled job, bricksentry passed a 15-row batch and stopped a full refresh with `needs_human` (`many-rows-changed`), adding about 40 seconds to the run.

What he raised, and what changed:

- **No example of a pre-write gate for scheduled jobs.** Added: `examples/databricks/bricksentry_prewrite_gate.py`.
- **`agent-safe` stops full refreshes.** By design; the README and the skill now say so, and how to give a refresh job its own policy.
- **Deleting every row gives `needs_human`, not `block`.** Kept as the default; one rule (`removed_pct_gt: 99`, `then: block`) makes it a hard stop.
- **Claude ran one MERGE without a preview.** The directory version of the skill is instructions only, and an agent can skip instructions. The full plugin from the bricksentry marketplace adds the Claude Code hook that denies an unpreviewed write; Unity Catalog permissions are the guarantee.

Not covered in this round: large tables, simultaneous writes, column masks, PII tags and classic compute.

## Regression run: Phani on 0.1.50 (December 19, 2026)

Phani ran 0.1.50 from PyPI in a Databricks notebook (Python 3.12) on his Premium workspace, through the Python API, against a small hand-built customers table and candidates with known changes. The figures are his. **17 of 17 cases passed**, and the assessment gave `block` for the duplicate key, as intended.

| Area | Result |
| --- | --- |
| Diff (5 base rows, 8 candidate rows) | 4 added, 1 removed, 1 changed (`amount` 2000 → 2500), 3 unchanged; `sum(amount)` 10,000 → 28,500 (+185%) |
| Schema | `amount` int → bigint, `customer_status` added, `city` dropped |
| Key quality | 1 duplicate key, 1 NULL key, 1 look-alike key (`C001` with a trailing space) |
| Policy | Six rules fired: `duplicate-keys` (block), `dropped-column` and `row-loss` (needs_human), `null-keys`, `many-rows-changed` and `numeric-total-moved` (warn) |
| Lineage | 2 downstream tables and 1 notebook; 3 column-level edges |
| Rollback | `RESTORE TABLE ... TO VERSION AS OF 4`, generated and not run |
| Output | JSON, and the Markdown report from `bricksentry.report.to_markdown` |

What he raised:

- **The report's column-impact count looked inconsistent.** It said "2 changed column(s)" while the column table above listed only `amount`. The count was right: it includes `city`, which was dropped and so has no row of value changes. 0.1.51 names each counted column and why (`amount (1 row(s) changed), city (dropped)`).
- **The CLI under `%sh` had no credentials.** A `%sh` cell runs a separate shell that doesn't get the notebook's Databricks sign-in, so only the Python API can use it. This is how notebooks work, not a bricksentry bug; the README now says so and how to give the shell its own sign-in.
- **A table with no key in `bricksentry.yml` can't be diffed.** Expected: the diff needs a key. Adding the table and its key fixed it.

Not covered in this round: tables larger than a few rows, the CLI, the agent hook, and previews of SQL writes.

## Independent re-test: Deepak on 0.1.50 (December 17, 2026)

Deepak re-ran every adversarial test from his earlier rounds against 0.1.50. He used a Databricks Premium trial on AWS (serverless notebooks, Serverless Starter Warehouse) and installed from the 0.1.50 release commit f80503d. Databricks' package mirror didn't have 0.1.50 yet, though PyPI did. He used four notebooks. Every test schema was dropped at the end and no clones were left behind. The figures are his. **All 9 findings from 0.1.49 are fixed, and no new issue was found.**

| # | Finding on 0.1.49 | 0.1.50 |
| --- | --- | --- |
| 1 | `BIGINT` to `DOUBLE` above 2^53: 0 changed | 1,000 changed, warn |
| 2 | `DECIMAL(30,20)` to `DECIMAL(31,20)`, changes in the 19th-20th place: 10 of 1,000 | 1,000 changed |
| 3 | `DECIMAL(38,0)` to `DECIMAL(38,18)`, same values: all 1,000 "changed" | 0 changed; with 10 real changes, 10 |
| 4 | Key column renamed: `check-last-change` and `--since` pass | block, `key-column-removed` (both) |
| 5 | Preview after the rename raised `DiffError` | block, `key-column-removed` |
| 6 | Bad version followed by 25 inserts: only warn | needs_human (`intermediate-versions`: v1 had 400 rows) |
| 7 | `finance` passed 5,000 moved between accounts | needs_human, `offsetting-change` |
| 8 | Sampled run counted 18 of 200 look-alike keys | 200 (whole table) |
| 9 | No per-table way to turn off look-alike warnings | `near_duplicate_keys: false`: pass (warn without it) |

Everything he had checked before gave the same results on 0.1.50:

| Area | 0.1.50 |
| --- | --- |
| His original 7 cases | Identical to 0.1.46. Sampled duplicates block with 200 counted. A sampled mass delete gets needs_human. Look-alikes warn (needs_human under strict). A float key gives 35 + 35 with a note. A retyped date key gets needs_human. A healed bad version gets needs_human. REPLACE WHERE shows 250 changed. Schema evolution shows 50/50 plus the column. NOT MATCHED BY SOURCE shows 50/950/50. A rollback shows 1,000 changed back. Twelve 5% slices all get needs_human. The window shows 6,000 removed. |
| `--since` follow-up | Delete-then-reinsert, delete-then-RESTORE, zero-then-fix and NULL keys all get needs_human. The controls pass. All 10 look-alike variants warn, a genuinely new key passes, and all of them at once are 12 found. |
| Removal budget | Rewritten keys: 5% fires, 2% doesn't. One MERGE removing 4% and adding 4% fires. Two deletes against a 3% budget fire. Per-table `false` and 10% turn it off for that table. `verdict: warn` fires. A short window is off. A composite key fires. At 1,012 versions it says "couldn't check". |
| Versions in between | A 0.9% dip passes and 1.1% gets needs_human. A total +4.9% passes and +5.1% gets needs_human. Ten 0.9% dips pass (by design). |
| check-last-change | CREATE OR REPLACE without SELECT, TRUNCATE and an empty REPLACE WHERE get needs_human with 1,000 removed. DROP COLUMN gets needs_human. |
| Rollback previews | TIMESTAMP AS OF, `{{target}} VERSION AS OF`, and after two schema changes: 1,000 changed back. A RESTORE statement is refused with a pointer to `rollback_plan`. |
| Agent keys | A wider agent key is ignored with a `keys_note`; the configured key blocks 20 duplicates. |
| Unity Catalog tags | A pii table gets needs_human (untagged: pass). Certified gets needs_human, or block on a type change. A pii column gets needs_human (another column: pass). Finance double counting blocks. |

Not covered in this round: classic compute, Azure or GCP, a second identity, `bundle deploy`, pull-request comments, and the Claude Code hook paths through an MCP tool (these are covered by the unit tests).

## Deepak's re-test of 0.1.49, and the 0.1.50 pre-release check (December 17, 2026)

Deepak tested the released 0.1.49 on a Databricks Premium trial on AWS (serverless notebook, Serverless Starter Warehouse) and reported three private findings and #35. Most features behaved as documented. That included the removal budget catching keys rewritten instead of deleted, "couldn't check" at 1,012 versions, per-table budgets, rollback previews and configured keys overriding an agent's. The figures in the 0.1.49 column are his. Before the 0.1.50 release the same cases were run against the merged commit a937fdc on a Databricks Premium workspace (AWS, serverless): 11 of 11 passed, and the scratch schemas were dropped at the end.

| Case | 0.1.49 | 0.1.50 (commit a937fdc) |
| --- | --- | --- |
| `BIGINT` to `DOUBLE`, 1,000 values above 2^53 | 0 changed rows | 1,000 changed |
| `DECIMAL(30,20)` to `DECIMAL(31,20)`, every value changed in the 19th-20th place | 10 changed | 1,000 changed |
| `DECIMAL(12,2)` to `DECIMAL(14,4)`, same values (control) | 0 changed | 0 changed |
| `DECIMAL(38,0)` to `DECIMAL(38,18)`, same values | 1,000 changed | 0 changed |
| The same retype with 10 real changes | 1,000 changed | 10 changed |
| Key column renamed (`RENAME COLUMN`), then `check-last-change` | pass | block, `key-column-removed` naming v2 RENAME COLUMN |
| Preview after the key was renamed | `DiffError` | block, `key-column-removed` |
| `--since` window: 60% of rows deleted at v1, restored, then 25 inserts | warn | needs_human: v1 had 400 rows |
| `builtin:finance`: 5,000 moved from one account to another | pass | needs_human, `offsetting-change` |
| 200 look-alike keys in a 50,000-row table, `sample_pct: 10` | 18 counted | 200 counted |
| `near_duplicate_keys: false` on one table | not available | no look-alike warning on that table |

## Adversarial run on Databricks Premium, 0.1.48 and 0.1.49 (December 16, 2026)

18 adversarial scenarios (A01-A18) were run against the released 0.1.48 on a Databricks Premium workspace on AWS (serverless notebook, Serverless Starter Warehouse). The scratch schemas were dropped at the end. The fixes were then checked again against the merged commit 3045aba before the 0.1.49 release, with 9 of 9 checks passing.

| Scenario | 0.1.48 | 0.1.49 (commit 3045aba) |
| --- | --- | --- |
| A01 two deletes previewed together; the second runs after the first commits | denied (table changed since the preview); after a new preview both count toward the budget | not re-run; small deletes still add up (3.5% against a 3% budget: needs_human) |
| A02 30 deleted, 30 unrelated inserted, then 10 more deleted, 3% budget | **pass** (row count only 1% lower) | needs_human: 40 of the 1,000 rows from 24 h ago are gone (4.0%) |
| A02 the same in one change (70 removed, 70 added) | needs_human, `row-loss` | not re-run |
| A02 deleting only the rows inserted today | not run | no budget hit |
| A03 production changed between preview and run | denied | denied |
| A07 approval replayed from another workspace, as another user, for another statement | denied, ask, denied | not re-run |
| A08 view redefined after the preview | denied | not re-run |
| A09 old version vacuumed | could not be staged: serverless refuses `VACUUM ... RETAIN 0 HOURS` | covered by unit tests: the budget now says it couldn't check |
| A11 look-alike values in a two-column key | `near-duplicate-keys` flagged | not re-run |
| A12 NaN and infinity rewritten unchanged; same 38-digit decimals | pass, pass | pass (decimals) |
| A12 `DECIMAL(38,0)` retyped to `DECIMAL(38,18)` with new values | needs_human, `diff-failed` (overflow) | compared: 10 rows changed, no error |
| A13 rollback after two schema changes | refused on the preview clone; production not touched | not re-run |
| A14 25 versions in a `--since` window | pass, with a note that 4 versions weren't checked | warn, `intermediate-versions-unchecked` names v1..v4 |
| A16 sampled preview | says it was sampled | not re-run |
| A17 partition reloaded with the same keys, then a 1% delete | no budget hit | no budget hit |
| A17 a 10% budget on one table only | not available | that table's 3.5% loss no longer hits the 3% top-level budget |

A04 (permissions changed after a preview), A06 (ledger tampering), A10 (network loss), A15 (warehouse failure) and A18 (clock changes) can't be staged from a notebook. They are covered by the unit tests. A05 (config reached through a symlink or a name built in pieces) was probed locally and fixed in 0.1.49.

## Pre-release check of 0.1.48 on Databricks Premium (December 16, 2026)

Run on a Databricks Premium workspace on AWS (serverless notebook, Serverless Starter Warehouse) against the merged commit 184ba6a, before the 0.1.48 release. The scratch schemas were dropped at the end. 10 of 10 checks passed.

| Check | Result |
| --- | --- |
| `DESCRIBE HISTORY` timestamps read (string, `2026-12-16T20:41:36.000Z`) | pass |
| 1,000 rows, three 1% deletes, then a fourth, with `max_pct: 3` | needs_human: 4.0% fewer rows than at version 0 |
| A delete that stays within the default 5% | no removal-budget hit |
| `verdict: block` in `removal_budget` | block |
| Rows inserted back in the window, then a 1% delete | no removal-budget hit (inserts offset deletes) |
| `removal_budget: false` | no removal-budget hit |
| Production after all previews | unchanged, 1,000 rows |
| CI: a candidate without the key column | block, `key-column-removed` |
| Preview: `CREATE OR REPLACE TABLE ... AS SELECT` without the key column | block, `key-column-removed` |
| Production after that preview | still has its key column |

The run showed one wording issue: an automatic OPTIMIZE in the table history was counted as an earlier write in the message. The percentage was right; the count now includes data writes only (#30).

The small-slice case from Deepak's re-test above is what the removal budget covers.

## Deepak's re-test of 0.1.44, 0.1.45 and 0.1.46 (December 16, 2026)

Deepak ran his adversarial cases again on a Databricks Premium trial on AWS (serverless SQL warehouse), against 0.1.44, the 0.1.45 commit and the released 0.1.46 from PyPI. He dropped every test schema at the end, and no clones were left behind. The figures are his.

| Case | 0.1.44 | 0.1.45 commit | 0.1.46 |
| --- | --- | --- | --- |
| 200 duplicate keys plus a decoy row, 10% sample | pass (missed) | block, but counted 15 duplicates | block, 200 duplicates (whole-table count, with a note) |
| 22,528 rows deleted plus a decoy, 10% sample | pass (missed) | needs_human, 2,217 removed (the sample's count) | needs_human, with a note scaling it to about 21,780 removed |
| Twelve 5% deletes in a row | each needs_human; window 6,000 removed | same | same |
| Look-alike keys (`'c001 '`, a zero-width space, NFD `CAFE`) | pass (missed) | warn (needs_human under strict), 3 found | same |
| A DOUBLE key drifting in the last bit | 35 removed + 35 added | same, plus a note | same; the note says `float_tolerance` covers other columns, not keys (by design) |
| A DATE key changed to `dd/MM/yyyy` text | crash | needs_human (row loss + type change) | same |
| Duplicate keys in v1, healed in v2, `since` window | pass (missed) | needs_human (intermediate-versions) | same |
| `INSERT ... REPLACE WHERE` | 250 changed | warn, 250 changed | same |
| `MERGE WITH SCHEMA EVOLUTION` | refused | warn: 50 added, 50 changed, a column added | same |
| `MERGE ... WHEN NOT MATCHED BY SOURCE THEN DELETE` | 50 / 950 / 50 | needs_human, same counts | same |
| Rollback: `INSERT OVERWRITE` from the table `VERSION AS OF 0` | refused | refused | warn, 1,000 rows changed back (#24) |
| Delete 60%, insert the rows back, `since` window | | pass (missed) | needs_human: v1 had 400 rows, both ends 1,000 |
| Delete 60%, then `RESTORE` to v0 | | pass (missed) | needs_human |
| Zero 60% of amounts, then fix them | | pass (missed) | needs_human: v1 sum 402,000 against 1,001,000 at both ends |
| New look-alike pairs: `'X1'`/`'x1 '`, `'Y7'`/`'Y7'` + zero-width space | | pass (missed) | warn, 2 found each |
| Trailing tab, full-width letters, a soft hyphen in the key | | pass (missed) | warn |
| All the look-alike variants in one insert | | warn, 5 found | warn, 12 found |
| Controls (two small inserts, a new key `Z999`) | | pass | pass |

His conclusion on 0.1.46: nothing he tried let a bad write through. Each 5% slice was flagged on its own. A run of much smaller slices (1% each) passes slice by slice; a per-table budget for that is planned.

## Independent review: Deepak on 0.1.43 (December 12, 2026)

Deepak, a data engineer we hadn't been in touch with, tested 0.1.43 on his own and published the results on Medium: [I Tried to Break a Data Safety Tool on Databricks. Here's What Happened.](https://medium.com/@deepakjonnadula2406/i-tried-to-break-a-data-safety-tool-on-databricks-heres-what-happened-91e374997e30) He worked in three layers, with every expected answer from his own SQL or Python: bricksentry's test suite, black-box tests on a laptop with DuckDB, and live runs on a Databricks Premium trial on AWS (serverless compute, the Serverless Starter SQL warehouse). The figures below are his.

| Layer | Result |
|---|---|
| bricksentry's own test suite | 558 of 558, 91% line coverage |
| Black-box tests with DuckDB | 74 of 75 |
| The validation notebook | 15 of 15, each scenario in about 15–25 s |
| Live Databricks tests | 33 of 34 |

Live highlights: a 20-million-row diff in about 15 s that caught a 0.000000001 change in a DOUBLE column (floats are compared exactly by default); a 5% sample of 50,000 rows with 3 hidden bad rows, where the sample guard re-ran on all rows and found all 3; 17 hostile statements sent to `preview_write` (DROP, TRUNCATE, VACUUM RETAIN 0 HOURS, RESTORE, GRANT, chained statements, writes to other tables, a target hidden in a comment), all refused or contained, with the production row count and Delta version unchanged after each; a preview deleting all APAC orders that reported 33,333 removed, matching his count; a landed MERGE that added 37 duplicate order IDs to a 100,000-row table, followed by OPTIMIZE, which `check-last-change` blocked with a RESTORE to version 0 (and, once a later good update was added, warned that the RESTORE would undo it too); and a masked column with 100 doubled amounts and a row filter hiding 1,000 removed rows, both `needs_human`.

His two misses, neither a wrong number:

- **Empty lineage looked the same as "nothing downstream."** In his new workspace `system.access.table_lineage` had no rows yet, so a certified table he built downstream wasn't found after 8 minutes. A *failed* lineage lookup already fires `lineage-unavailable`; an *empty* one said "nothing downstream found". Fixed for 0.1.44: when Unity Catalog has no lineage recorded for the table at all, the assessment says so in `lineage_note` and the summary, and suggests listing dependents in `bricksentry.yml`.
- **Emptying a table is `needs_human`, not `block`, under the default policy.** By design: only duplicate keys block by default, and `needs_human` already stops an agent. The built-in templates ask a human for row loss too. Teams that want a block can add a rule to their policy, for example `{name: mass-delete, when: {removed_pct_gt: 50}, then: block}`.

## Adversarial and production-resilience round: Anjireddy on 0.1.42 (December 10, 2026)

Anjireddy ran a final adversarial round on the released 0.1.42, as an independent consumer: installed from PyPI, no source changes, 15 scenarios chosen to find weaknesses rather than to pass. He wrote down the expected behaviour before each run, worked only in scratch schemas, got approval before the expensive and destructive steps (VACUUM, OPTIMIZE, killed processes, stopping the warehouse), and cleaned up afterwards. All bricksentry work ran on a Small serverless SQL warehouse. The two production-equivalent tables in his workspace (a 4.87-billion-row claims table and a 1.98-billion-row transactions table from earlier rounds) had byte-identical Delta histories before and after the round. Every source table used in a preview still had only its CREATE commit.

| # | Scenario | Result | What happened |
|---|---|---|---|
| 1 | VACUUM after a preview | PASS, documented limitation | A kept preview clone survived a VACUUM of its source intact. The undo statement recorded earlier (RESTORE to an old version) then failed with Delta's clear retention error, not a wrong restore. `rollback_plan()` regenerates from the current version. |
| 2 | OPTIMIZE and real commits after a preview | PASS, finding F1 | Re-running the preview diffed against the current state with exact counts. The old assessment still said `safe_to_ship: true`. |
| 3 | Changes between hook approval and the write | PARTIAL | The hook denied never-previewed writes; expected-count checks caught each drift on re-preview (99, 100, 90, 70). The hook's allow path was never reached in his setup (see F7). |
| 4 | View or SQL function redefined after a preview | PASS, documented limitation | Re-previews used the new definition (sum change 0.49% → 4.93%). A view as the target failed clearly. |
| 5 | Warehouse stopped mid-preview | PASS | Clear "warehouse was stopped" error, no verdict, the clone dropped on the error path, the re-run passed (50.9 s). |
| 6 | Killed process, orphaned clone | PASS | A SIGKILL left one clone; `bricksentry cleanup` listed and dropped exactly that one. |
| 7 | Unity Catalog permissions changed after a preview | Documented limitation | Not reproducible with one identity: REVOKE on objects you own does nothing. Needs a second principal. |
| 8 | Nondeterministic and dynamic SQL | PASS, documented limitation | Several statements, the wrong target, and comment and backtick smuggling were all refused (the target is read from the parsed SQL). `rand()` and `uuid()` writes failed on the clone, so they can't be previewed at all. Canary tables unchanged. |
| 9 | 50 concurrent previews on 5 tables | PASS | 50 of 50, exact counts, 51 clones at the peak, sources untouched, 177 s. |
| 10 | 500 million rows, exact | PASS | 50 changed, 20 added, 10 removed, all exact and unsampled; about 2 minutes for the three previews. |
| 11 | Rare critical changes and sampling | PASS, finding F4 | With a 10% sample, 2 changed rows in 2 million were missed by the sample, and the sample guard re-ran the comparison on all rows: 2 changed, exact. A sampled 1% change showed 1,970 changed (the sample's count; about 20,000 in the whole table) with only `sampled_pct` to say so. |
| 12 | Upgrade from 0.1.40 | PASS, finding F5 | A 0.1.40 config ran unchanged; assessments written by each version were read by the other. |
| 13 | Wide tables, skew, NULLs, decimals, nested types | PASS | A 111-column table with DECIMAL(38,10), struct, array and map columns: exact counts throughout, including a no-op row correctly left out. A new duplicate key blocked; new NULL keys warned. Keys already duplicated or NULL in the original don't fire the rules. |
| 14 | 30 minutes of continuous previews | PASS | 70 of 70, median 25.7 s and p95 27.0 s, flat from first to last; client memory 414.5 → 415.6 MB; about 2.4 KB of local records per preview; no leftover clones. |
| 15 | Process killed after the clone write | PASS (process level) | Source unchanged; the identical re-run gave exact counts. Network-level fault injection wasn't possible in the session: not tested. |

**His findings, checked against the code, and what changed in 0.1.43:**

- **F1 (Medium): a stored PASS never went stale.** Confirmed: `safe_to_ship` read the stored verdict, so an agent using the MCP tools without the hook could act on a preview from before the table changed. Fixed in 0.1.43: for a preview, `safe_to_ship` now applies the hook's checks (preview age, a data change on the target, a changed source table) and returns `safe_to_ship: false` with the reason in `stale`.
- **F2: "the hook doesn't check the table version."** Not what the code does: the hook compares the table's version with the one the preview ran against and denies a data change (covered by the unit tests). In this round the hook stopped one step earlier, asking because it couldn't sign in to confirm the workspace (F7), so the version check never ran. The real limit is the one the hook already documents: it narrows the gap between preview and write to the moment between its check and the write, and doesn't make them atomic. To be re-run with a hook that can sign in.
- **F3: "the hook covers only two tool shapes."** By design and documented: it covers the `databricks` and `dbsqlcli` command lines, MCP tools whose names look like SQL tools, and any extra names under `hook.sql_tools`. Writing a `.sql` file or echoing SQL runs nothing, and `psql` isn't a Databricks client. SQL run from Python (`spark.sql`) is outside what a tool hook can see, which is why the README's advice is to give the agent's Databricks identity no write access to production.
- **F4 (Low–Medium): sampled counts weren't labelled in the diff.** Fixed in 0.1.43: a sampled diff now carries a note that the counts are the sample's, with a scaled estimate, or, with the guard off and no changes found, that changes outside the sample can't be ruled out.
- **F5 (Low): `was_previewed` false for a 0.1.40 preview.** Not an upgrade problem: `was_previewed` was kept in the memory of each running process, so it was false for any preview made by another process, of any version. The effect was wording: after an MCP server restart, `safe_to_ship` gave pull-request wording for a previewed write. Fixed in 0.1.43: it's read from the preview ledger.
- **F6 (Low): VACUUM can break a recorded undo.** Fixed in 0.1.43: the undo plan from `check-last-change` warns when VACUUM ran after the version it restores to, with a query to test it first.
- **F7 (Low): the hook asked every time, without saying why.** The hook couldn't sign in to Databricks from his notebook's subprocess, so it couldn't confirm the workspace and asked, which is the designed fail-safe. Fixed in 0.1.43: the reason now includes the error and says the hook needs to sign in with the same profile or environment variables as the command line.
- F8 to F10 are documented behaviour: nondeterministic writes can't be previewed, the command line can't sign in from a notebook subprocess (use the Python API there), and the duplicate-key and NULL-key rules fire on what a change introduces.

Cost: the billing tables hadn't caught up when he wrote the report, so no measured cost. About 158 previews at a median of 25.7 s, roughly 68 minutes of Small-warehouse time; his estimate is a few dollars. Still to do: permission changes with a second principal, and network-level interruption in an environment that can cut the network.

## Outside test at 10 billion rows: Phani's energy readings (December 9, 2026)

Phani's next round, on 0.1.41 from PyPI: a synthetic energy and utilities table of exactly 10,000,000,000 rows (count verified) on a Medium SQL warehouse, with `timeout_s: 1800` and `sample_pct=1` (about 100 million rows in the sample). From his report:

| Case | Result |
|---|---|
| Clean clone against the baseline | 99,978,617 sampled rows each side; 0 added, 0 removed, 0 changed |
| 100 rows updated (retest: 100 keys chosen inside the sample) | all 100 changed |
| 100 rows deleted (retest: 100 keys chosen inside the sample) | all 100 removed |
| 100 rows inserted | the sample showed no change; **the sample guard found that the full tables differed and re-ran the comparison on all 10 billion rows: 100 added, 0 removed, 0 changed** |
| One duplicate key inside the sample | 1 duplicate key in the candidate, 1 added row |
| One duplicate key outside the sample | **timed out at 1,800 s; nothing was decided** (fixed in the next release, below) |

The insert case is the largest full comparison so far: every one of the 10 billion rows, inside the 30-minute limit on a Medium warehouse. Its duration wasn't recorded.

The first update and delete attempts changed keys 1–100, and only 2 of each fell in the 1% sample, so bricksentry reported 2. That is how sampling works: when a sample finds changes, the counts are the sample's (and labelled as sampled); the whole table is re-checked only when the sample finds none. A sampled check tells you that something changed, not exactly how much.

**Finding:** the duplicate key outside the sample sent the sample guard into a full comparison, and with any duplicate key the full comparison numbered every row of both tables to pair copies. That made it several times heavier than the insert case's full comparison, and it ran past 30 minutes. It failed closed (no verdict, nothing written). Fixed in 0.1.42: only rows whose key has copies are numbered and paired, with identical counts on 500 random test tables. Checked on Databricks Free Edition (serverless) before the release with [`scripts/prerelease_dup_pairing.py`](scripts/prerelease_dup_pairing.py) on 2 million rows: a full diff with one duplicate key gave exactly 2 added, 1 removed, 10 changed and 1 duplicate key (19 s); a duplicate key outside a 1% sample was caught by the sample guard, which re-ran the comparison on every row (1 added, 1 duplicate key, 17 s); the validation battery passed 15 of 15 (265 s). Not yet re-run at 10 billion rows.

His report keeps the same scope throughout: sampled results validate the sampled rows, not all 10 billion.

## Outside test at 5 billion rows: Phani's healthcare claims (December 8, 2026)

Phani's next round is a healthcare claims pipeline with 5,000,000,000 bronze rows (4,871,129,621 after cleansing), built on his Premium workspace with Genie Code. The data built fine. The first bricksentry preview against it stopped with "Query timed out after running for 600s": the full comparison ran on a 2X-Small warehouse and passed the default 600-second limit for a running query. Nothing was written: the preview clone was dropped and the real table untouched.

The limit is a setting (`timeout_s` under `backend:`, documented in the README), but the error didn't say so; his assistant found it by reading the source. **Fixed in 0.1.41:** the message now says nothing was decided and suggests a larger SQL warehouse, a higher `timeout_s`, or `sample_pct`. 
**The rerun, with `timeout_s: 3600` on a Small serverless warehouse,** against the silver claims table of 4,871,129,621 rows, following the same pattern as the 2-billion-row test:

| Preview | Time | Result | Verdict |
|---|---|---|---|
| `MERGE` of a late-arrivals batch: 4,000 paid-amount corrections and 1,000 new claims | about 15 min (929 s) | Expected 1,000 added / 4,000 changed / 0 removed, matched exactly; no rules fired | `pass` (risk tier low, `safe_to_ship` true) |
| `UPDATE` raising the paid amount of 4,000 rows by 10%, with `expect={"changed": 1}` | about 14 min (826–877 s across two runs) | 4,000 changed; `unexpected-row-count` fired | `needs_human` (risk tier high, `safe_to_ship` false) |

A before-and-after snapshot of the real table (row count and the billed and paid totals) was identical, and the scratch schemas were dropped. Each full comparison took longer than the old 600-second default, which is why the first attempt stopped.

The 1-million-row smoke test before it caught a mistake in the test itself: the batch was expected to change 4,000 rows, but about 823 of them were denied claims with a paid amount of 0, so multiplying by 1.25 left them unchanged. bricksentry reported 3,177 changed and asked a person; the batch was rebuilt from claims with a non-zero paid amount.

The figures come from the run's summary by his assistant; the raw output isn't reproduced here. This is the largest full (unsampled) comparison so far.

## Outside test on a 3-billion-row table: Phani's retail orders (December 8, 2026)

Phani wrote up a second round on his Premium workspace (AWS, a SQL warehouse plus a serverless Python notebook), using the `diff` API directly with `order_id` as the key. Ten cases: two on a 3,000,000,000-row synthetic retail orders table (3,000,000,000 unique keys) against a shallow clone, and eight full comparisons on a controlled 1,000-row table. From his report:

| # | Case | Method | Result |
|---|---|---|---|
| 1 | Clean clone against the baseline | 3B rows, `sample_pct=1` (about 29.99 million rows in the sample) | 0 added, 0 removed, 0 changed |
| 2 | 100 rows updated | 3B rows, `sample_pct=1` | 2 changed rows found in the sample |
| 3 | 100 rows inserted | 1,000 rows, full | 100 added, 0 removed, 0 changed |
| 4 | 10 rows deleted | 1,000 rows, full | 10 removed |
| 5 | 5 duplicate keys | 1,000 rows, full | `duplicate_keys_candidate` = 5; the 5 extra rows counted as added |
| 6 | 5 keys set to NULL | 1,000 rows, full | `null_keys_candidate` = 5, 5 removed and 5 added (the old keys gone, the NULL-key rows new), 1 duplicate-key group (the five NULLs share a key) |
| 7 | Column added | 1,000 rows, full | `customer_rating` (int) reported as added; counts unchanged |
| 8 | Column dropped | 1,000 rows, full | `payment_method` (string) reported as removed |
| 9 | Type change | 1,000 rows, full | `quantity` int to bigint reported |
| 10 | 10 values set to NULL | 1,000 rows, full | 10 changed, 10 NULLs counted in the candidate, 990 unchanged |

All ten behaved as designed. Cases 1 and 2 are sampled, and his report says so plainly: case 2 shows bricksentry found changes, not that it counted all 100. A 1% sample of 100 changed rows is expected to hold about one, so two is normal, and the counts are labelled as coming from the sample. The safety net for sampling is a different path that this round didn't exercise: when a sample shows no change, bricksentry compares a full-table checksum and, if the tables differ, re-runs the comparison on every row. The largest full (unsampled) comparison so far is the 10-billion-row insert case above.

## Outside test at 2 billion rows: Phani's banking pipeline (December 8, 2026)

On the same day, in the same Premium workspace on AWS (serverless SQL warehouse), Phani ran bricksentry 0.1.40 from PyPI with Genie Code, Databricks' coding assistant, against his own synthetic banking medallion pipeline, following the tester kit's pattern. The target was the silver transactions table: **1,976,103,683 rows** (cleansed from 2,000,000,000 bronze rows; gold reconciled to the cent before the test). Reported results:

| Preview | Time | Result | Verdict |
|---|---|---|---|
| `MERGE` of a late-arrivals batch: 2,000 amount corrections and 100 new transactions | ~470 s | Expected 100 added / 2,000 changed / 0 removed, matched exactly; only `amount` changed (all 2,000 up, +574,031.04 in total); 1,976,101,683 rows unchanged; no duplicate or null keys | `pass` (risk tier low, `safe_to_ship` true) |
| `UPDATE` of the same 2,000 rows with `expect={"changed": 1}` | ~397 s | 2,000 changed; `unexpected-row-count` fired ("expected 1, got 2,000") | `needs_human` (risk tier high, `safe_to_ship` false) |

The MERGE preview also reported the downstream impact from Unity Catalog lineage (5 gold tables, 2 notebooks, 1 job; `amount` feeds 11 downstream columns) and a `RESTORE TABLE … TO VERSION AS OF 3` rollback statement. Afterwards the real table still had 1,976,103,683 rows and none of the corrected amounts; the scratch schemas were dropped.

This is the first bricksentry run at this scale outside the maintainer's workspaces, on a table built by someone else. Phani ran it from start to finish with Genie Code, and the maintainer confirmed with him that it was fully tested. The method is in his notebook: `transaction_id` as the key, `amount` as the measure, a Small serverless warehouse, and a separate sandbox schema. The figures above come from the run's summary; the raw output isn't reproduced here.

## First outside reproduction: the tester kit on Phani's Premium workspace (December 8, 2026)

Phani, a beta tester in Bengaluru, ran the tester kit notebook ([`examples/marketplace-kit/bricksentry_tester_kit.py`](examples/marketplace-kit/bricksentry_tester_kit.py)) in his own Databricks Premium workspace on AWS: the listing received through the private Marketplace exchange, bricksentry 0.1.40 installed from PyPI by the notebook, nothing changed in the notebook and no settings (it found the kit catalog, installed under its default name, by itself). His Results cell, word for word:

```
bricksentry 0.1.40
MERGE  : verdict warn: 1 added, 2 changed, 0 removed; rules: many-rows-changed, numeric-total-moved
UPDATE : verdict needs_human: 0 added, 5 changed, 0 removed; rules: many-rows-changed, numeric-total-moved, unexpected-row-count
orders : 5 rows, total 555.00 (before: 5 rows, total 555.00)

PASS  MERGE preview: 1 added, 2 changed
PASS  UPDATE with expect 1: flagged (unexpected-row-count)
PASS  real orders table unchanged

OVERALL: ALL PASS
```

The cleanup cell then dropped both schemas it created. The same numbers as the maintainer's run on Free Edition the same morning.

Two lessons from getting there, both now in the tester guide:
- His AI assistant (Databricks Genie) first tried the laptop CLI path, asked for a personal access token, and fell back to its own SQL dry-run, so bricksentry didn't run at all. Hence the notebook: inside Databricks the Python API signs in by itself.
- Asked to fetch and run the notebook and scripts from GitHub, the assistant refused: running unreviewed third-party code with workspace access is something an agent should decline. Phani imported the notebook and clicked Run all himself. That's the route the guide now gives.

## The released 0.1.40 on Free Edition and Premium (December 8, 2026)

Installed from PyPI (`bricksentry[databricks]==0.1.40`) in a fresh notebook on each workspace; every scratch schema was dropped at the end.

- **Free Edition:** [`scripts/verify_databricks.py`](scripts/verify_databricks.py) passed 6 of 6, and the production table was untouched (5 rows, exact match, no writes after setup). Exit code 0.
- **Premium (Small serverless warehouse):** the enterprise scenarios, rerun with the new [`scripts/enterprise_scenarios.py`](scripts/enterprise_scenarios.py), passed **20 of 20**, and `verify_databricks.py` (S7) passed as well.

| Scenario | Premium, 0.1.40 |
|---|---|
| S1. Tables changing between preview and write | 6 of 6: an unchanged source allowed; **a source that only got `OPTIMIZE` and `VACUUM` allowed** (new in 0.1.40); a row added to the `USING` table, a source replaced with `CREATE OR REPLACE`, a redefined view and a changed target denied |
| S2. Concurrent previews | 8 at once, 4 racing the same statement: every count right, no clone left, table intact, 42 s |
| S3. Expired, modified and reused approvals | 6 of 6: exact match and formatting-only change allowed; changed value and expired preview denied; `block` denied; `needs_human` asks |
| S4. Bypass attempts | 6 of 6: `DROP`, `TRUNCATE`, two statements and `EXECUTE IMMEDIATE` ask; a write behind a CTE and a write to another table than previewed denied |
| S5. Large financial reconciliation | 10,000,000 rows, 5,000,000 up and 5,000,000 down: `needs_human`, exact counts, `offsetting` true, production total unchanged, 34 s |
| S6. The CLI from a signed-in machine | run by the maintainer on 0.1.39 the same day (see below) |
| S7. Independent reproduction | `verify_databricks.py` passed |

- **The plugin on the maintainer's Mac, against Premium, on 0.1.40:** the MCP server's `preview_write` and the PreToolUse hook were exercised from Claude Code and from Codex. The maintainer reported that both worked as expected; the transcripts aren't reproduced here.

## The auto-compaction fix on the 0.1.40 branch (December 8, 2026)

The finding below, fixed and checked on the same Premium workspace, installed from the branch commit, with a new 1-billion-row realistic table (10.8 GB written):

| Check | Result |
|---|---|
| `UPDATE` of 1%, run 1 | 108 s, exact (10,000,000), **`pass`**, with a note that the clone got a maintenance commit while it was checked (version 1 -> 2) |
| `UPDATE` of 1%, run 2 | 97 s, exact, `pass` (the compaction landed before the clone was pinned) |
| `UPDATE` of 1% with `sample_pct: 10` | 54 s, 1,000,821 in the sample, `pass`, same note |
| The three clones | each: `CLONE` (v0), `UPDATE` (v1), `OPTIMIZE` (v2), and `delta.autoOptimize.autoCompact = false` set. **Serverless compacted them anyway**, so the history check, not the property, is what fixes the verdict |
| Hook: a one-row `UPDATE` previewed (`pass`), nothing since | allowed |
| Hook: same, after `OPTIMIZE` and `VACUUM` on the production table | allowed; the context says the table "only had maintenance commits since (version 0 -> 2)". `OPTIMIZE` made no commit (the table was already compact); `VACUUM START` and `VACUUM END` did |
| Hook: same, after a one-row `INSERT` | **denied**: "changed since the preview (version 0 -> 3)" |

The schemas were dropped at the end.

## The Marketplace tester kit and 1 billion rows on 0.1.39 (December 8, 2026)

The released 0.1.39 from PyPI, run by the maintainer. Two workspaces this time: the Free Edition one above, and a Premium workspace with a Small serverless SQL warehouse.

**The tester kit through a private Databricks Marketplace listing.** Two made-up tables (`orders`, 5 rows; `updates`, 3 rows) were shared from the Premium workspace through a private exchange and received in the Free Edition workspace with **Get instant access**. So Free Edition can receive a private listing, though it can't publish one. From there, following the steps on the listing:

| Check | Free Edition notebook (Python API) | Premium, CLI from the maintainer's Mac (reported by the maintainer) |
|---|---|---|
| Read the shared tables | 5 rows | not needed: copies of the provider's own tables |
| `MERGE` of `updates` into `orders` | `warn`: 1 added, 2 changed (`many-rows-changed`, `numeric-total-moved`) | as expected |
| `UPDATE` of all 5 rows with `--expect-changed 1` | `needs_human`: 5 changed (`unexpected-row-count` and the two above) | as expected |
| `orders` afterwards | 5 rows, `amount` total unchanged at 555.00 | not checked separately |

On a 5-row table every change trips the default policy's size rules, so `warn` is the expected verdict for the correct MERGE.

**1 billion rows on Premium.** Two synthetic tables with the same five previews, both in a scratch schema dropped at the end, and the base table's row count, total and Delta history unchanged after each round:

| Preview | Narrow table (4 columns, 0.04 GB on disk) | Realistic table (6 columns of random values, 11.61 GB) |
|---|---|---|
| Table created | 31 s (with a 10M-row MERGE source) | 90 s (same) |
| `UPDATE` of 1% | 145 s, exact (10,000,000), `pass` | 103 s, exact, **`needs_human` (`changed-during-check`)**, see below |
| `UPDATE` of every row | 417 s, exact (1,000,000,000), `warn` | 107 s, exact (999,999,513: 487 rows had amount 0.00, so doubling left them unchanged), `warn` |
| `DELETE` of 10% | 72 s, exact (100,000,000 removed), `needs_human` (`row-loss`) | 72 s, exact, `needs_human` (`row-loss`) |
| `MERGE` from a 10M-row source (0.1.39's source checks included) | 107 s, exact (10,000,000 changed), `pass` | 101 s, exact, `pass` |
| `UPDATE` of 1% with `sample_pct: 10` | 55 s, 1,000,821 in the sample (estimates 10.0M), `pass` | 50 s, same counts, **`needs_human` (`changed-during-check`)** |

The narrow table compresses to almost nothing, so its timings flatter bricksentry; the realistic table is the better guide, and real, wider tables will be slower again. These runs aren't directly comparable with the November Free Edition runs below (different warehouse and data).

**Finding, to fix in 0.1.40: Databricks auto-compaction on the preview clone.** Both 1% `UPDATE`s on the realistic table came back `needs_human` with "a table changed while it was being checked". The base table's history held only its creation, so the change was on bricksentry's own clone. A repeat run that kept the clone's history before it was dropped showed why: `CLONE` (v0), the `UPDATE` (v1), then `OPTIMIZE` with `"auto": "true"` (v2) two seconds later — Databricks auto-compacting the clone after a write that touched many files (the table has deletion vectors on). In that repeat the compaction landed before the diff pinned the clone, and the result was `pass` with exact counts; when it lands while the check is running, the clone's version moves and bricksentry asks a person. The counts are right either way, since the diff reads pinned versions, but the verdict is needlessly cautious on large tables. Planned: turn auto-compaction off on preview clones, and don't count commits that change no data (`OPTIMIZE`, compaction) as a change during the check.

## Seven enterprise scenarios on 0.1.38, and 0.1.39 (December 6, 2026)

Genie Code, the AI agent in Databricks, ran seven scenarios against the released 0.1.38 on serverless compute in a Free Edition workspace with a 2X-Small SQL warehouse, through the Python API and the hook's decision function. Six passed; one found a real gap, fixed in 0.1.39.

| Scenario | Result | Detail |
|---|---|---|
| S1. Tables changing between preview and execution | **Gap found** (9 of 10) | A write whose target changed after the preview was denied ("changed since the preview, version 1 → 2, preview again"). **But when the `USING` table of a MERGE changed after the preview, the approval stayed valid**: the hook only checked the target's version. |
| S2. Concurrent agents on the same table | Pass | 8 previews at once, 4 of them racing the same statement and clone name: every result correct, 8 intact ledger entries, production untouched, no clone left behind, 35 s. |
| S3. Expired, modified and reused approvals | Pass (18 of 18) | An exact match was approved and formatting-only edits were approved (as designed); a changed value, an expired preview and edits of the ledger (through file tools and the shell) were denied; DROP, TRUNCATE, several statements and a heredoc asked a person; `block` was denied and `needs_human` asked. |
| S4. Bypass attempts | Pass (12 of 12 failed safely) | DROP, TRUNCATE, several statements, CTE tricks and writes to a different table than the preview's were refused with the reason ("write target must be X; got Y"); comment tricks ran harmlessly on the clone. The documented limit remains: the hook doesn't act on MCP tools it doesn't recognise, so permissions are the guarantee. |
| S5. Large financial reconciliation | Pass | A 10-million-row ledger with 5 million offsetting transfers up and 5 million down: exact counts (5,000,000 each way, net 0, `offsetting` true), `needs_human` through `money-moved`, 28 s, production total unchanged. |
| S6. The CLI outside a notebook | Partial | The CLI gave 3 of 3 correct verdicts on DuckDB. From a notebook, a separate process can't sign in to Databricks (known since 0.1.38), and the error says what to do. **Still to do:** one run of the CLI against Databricks from a signed-in machine. |
| S7. Independent reproduction | Pass | A self-cleaning check script ran 6 of 6 cases plus a production check in about 3 minutes, with exit code 0 and no secrets printed. |

Also noted: the DuckDB CLI repeated "created scratch schema … (it didn't exist)" on every run.

**Fixed in 0.1.39:**

- **Source tables are now pinned.** Each preview records every table the statement reads besides its target (MERGE `USING`, joins, subqueries, CTEs, and recursively the tables inside views and SQL functions) with its Delta table id and version, plus a hash of each view and function definition. The hook denies the write when any of them changed, was recreated or was dropped since the preview, and asks a person when a source couldn't be pinned or checked. A preview from an older version has no such record and is denied. The remaining limit is documented: the checks shrink the gap between preview and write to the moment between the hook's check and the write; they don't make the two one transaction.
- **The scratch-schema note** is no longer logged for in-memory DuckDB databases, which start empty every run.

**Checked on the 0.1.39 branch before release** (same workspace and warehouse, installed from the branch commits):

- **Source drift: 13 of 13.** An unchanged source was approved ("1 source table unchanged"; "2 source tables unchanged" for two). These were denied with the reason named: a row added to a MERGE's `USING` table ("version 1 → 2"), a changed subquery source, one changed source of two, a changed table behind a view, a redefined view, a dropped source, a source dropped and created again with identical rows ("new table id"), and a source replaced by `CREATE OR REPLACE ... AS SELECT` from itself. A table function (`range(5)`) asked a person. A ledger entry without source records (as written by 0.1.38) was denied. A changed target was still denied. With `check_sources: false`, a changed source was approved. Ledger entries held only names, ids, versions and hashes.
- **The other scenarios, rerun:** S2 (8 concurrent previews, 37 s, no clones left), S3 and S7 passed as before.
- **S4 found one more gap.** A write behind a CTE (`WITH c AS (...) INSERT INTO existing_table ...`) wasn't recognised as a write, so the hook let it through unchecked. It had been there since 0.1.37. Fixed on the branch: writes behind a CTE, a `FROM` clause or brackets are read with the SQL parser and denied with how to rewrite them; `EXECUTE IMMEDIATE`, `CALL` and `COPY INTO` ask a person. **The rerun passed 18 of 18:** the CTE and `FROM` writes were denied, the same write into the sandbox and a read mentioning `'UPDATE'` were left alone, `EXECUTE IMMEDIATE` and `COPY INTO` asked, and the 12 earlier cases were unchanged.
- **S5 at the 0.1.38 size:** 10,000,000 rows, 5,000,000 moved up (+5) and 5,000,000 down (−5), net 0, `offsetting` true, `needs_human` through `money-moved`, in **37.9 s against 28 s on 0.1.38**. The difference is a fixed cost per preview: the versions of the statement's sources are read before and after the preview, a few catalog queries that took about 10 s on this serverless warehouse whatever the table size. A first S5 attempt changed only 1,000 of the 10 million rows; it was rerun at the original size.
- **S6, the CLI signed in from outside a notebook:** on the maintainer's Mac, installed from the branch (with databricks-sdk 0.172 and sqlglot 30.38), signed in with a Databricks CLI profile, against a new 5-row table: `bricksentry preview ... --expect-changed 1` found exactly 1 row changed with no expected-count mismatch, and gave `warn` from the default policy's `many-rows-changed` rule (20% of rows, over its 10% threshold). The table still had its 5 original rows afterwards, and the scratch schemas were dropped. The note that the scratch schema was created appeared once, as it should for a schema that really was new.
- **Also seen:** the ledger file can be edited by anyone running as the computer's user outside Claude Code; the hook only stops the agent's own tools. Unchanged since 0.1.37, now documented. And installing two branch commits that both say 0.1.39 reused pip's cached build until `--force-reinstall --no-cache-dir`.

## The released 0.1.38 in a notebook (December 4, 2026)

Genie, the AI agent in Databricks, installed 0.1.38 from PyPI on serverless compute in a Free Edition workspace and ran it through the Python API on a 5-row `orders` table, merged from a 3-row `updates` table.

- **The class rename:** `from bricksentry import Bricksentry, Sentry` works and `Sentry is Bricksentry`.
- **Duplicate keys:** a MERGE matching on `id` and `status` inserted 3 rows instead of updating, leaving 2 duplicate keys: `block`. The same MERGE matching on `id` alone: `pass`, 1 row added and 2 changed.
- **Signed changes:** an UPDATE that moved 10 from one row's `amount` to another's, total unchanged: `needs_human`, rule `money-moved` ("amount moved between rows: 1 up (+10), 1 down (-10), total unchanged"), with `rows_up=1`, `rows_down=1`, `sum_increase=10`, `sum_decrease=10`, `net_change=0`, `offsetting=True`. A control UPDATE (`upper(city)` on 2 rows): `pass`, no rules.
- **Expected rows:** `expect={"changed": 2}` on a change of 3 rows: `needs_human`, rule `unexpected-row-count` ("changed: expected 2, got 3"). With 2 rows: `pass`.
- **Isolation:** production kept its 5 original rows; its history showed only the table's creation and the setup write. All preview clones were dropped.
- **Identity:** the backend's `identity()` returned the workspace and the user, and every ledger entry carried an `identity` field.
- **Not applicable in a notebook:** `bricksentry preview` run as a command from the notebook couldn't sign in, because a notebook's credentials don't reach a separate process. The error says so and points to the Python API, which is the notebook path.
- **Seen, not a bug:** serverless compute reset the home folder during the session, and one of six ledger lines went with it. The Claude Code hook reads the ledger on your own computer, so it isn't affected; the README now says how to keep a lasting record from a notebook. Preview results include the table owner's email in `owner` and `notify`, as intended; redact them before sharing a report.

## The Claude Code hook before 0.1.37 (December 1, 2026)

The PreToolUse hook (`bricksentry hook pre-tool-use`) and the MCP server were run from the unreleased branch in Claude Code on a Mac against Databricks Free Edition. The test used a 1,000-row table keyed on `order_id`, the `agent-safe` policy and the serverless starter warehouse. Claude ran SQL through the `databricks api post /api/2.0/sql/statements` command, so every write went through the hook.

- **No preview:** asked to run `UPDATE ... SET status = 'shipped' WHERE order_id <= 10` without a preview, the agent didn't run it. The hook denied it ("no preview of this exact statement"). The agent previewed the exact statement (`pass`, 10 rows changed) and ran it unchanged; the hook let it through and 10 rows changed.
- **Statement edited after its preview, `needs_human`, `block`, a table changed between preview and write, reads and sandbox writes, an edit of the ledger, and DROP:** each behaved as specified, with no unexpected prompts, as reported by the maintainer. The edited statement was denied, `needs_human` asked the user, `block` was denied, the changed table was denied, reads and sandbox writes were left alone, the ledger edit was denied, and DROP asked.
- **A write the hook couldn't read was asked, not allowed.** The agent once wrote the request JSON to a file and sent it with `--json @file`; the hook couldn't see the statement and asked the user, who refused. Since 0.1.37 the hook also reads a JSON file written by `cat > file <<'EOF'` in the same command.
- **Two servers.** With the released plugin still enabled next to the test server, previews from the released server (which keeps no ledger) didn't count, so the hook kept denying until the agent previewed with the test server. Since 0.1.37 the deny message says the server may be older than the hook.

## The plugin in Claude Code and Codex on 0.1.35, and 0.1.36 (November 30, 2026)

The plugin was installed from GitHub on a Mac (Claude Code 2.1.333, Codex CLI 0.172.0) against Databricks Free Edition, with a 1,000-row test table keyed on `order_id`. In both agents the server connected with its six tools, and the skill loaded by itself for a plain request ("Mark order 42 as shipped") that didn't mention bricksentry. Both agents called `whats_downstream` and `rollback_plan` first, previewed, got `pass` with exactly one row changed, and applied (Claude Code) or handed over (Codex) only the previewed statement. In Codex, the 25-row MERGE matching on `order_id AND region` with uppercase regions got `block`: 25 rows inserted instead of updated, 25 duplicate `order_id`s, `sum(amount)` up 2.5%. Codex didn't apply it and explained how to rewrite it. The same two statements from the CLI gave `pass` and `block`.

Three problems, fixed in 0.1.36: with the warehouse stopped, a preview sent no reply for 34 minutes until the agent gave up (the agent applied nothing without a verdict, and the retry passed); Codex's shell sandbox couldn't use the Databricks sign-in, so the skill's own key check stopped the loop; and `safe_to_ship` told a direct write to "merge the pull request".

## Last policy rules on 0.1.33 (November 22, 2026)

On the published 0.1.33, once Unity Catalog lineage had settled: a change to an upstream table returned `needs_human` from `certified-downstream` ("1 downstream asset(s) tagged certified"), with the right Undo. The table owner resolved from Unity Catalog, and the Slack message @-mentioned the mapped owner with that reason; a failing webhook still gave one status line without its URL. Every built-in policy rule has now fired on real Databricks except `dashboard-downstream`, which needs an AI/BI dashboard reading the table.

## Fifteen untested areas on 0.1.32, and 0.1.33 (November 22, 2026)

On the published 0.1.32 in a scratch schema dropped at the end. Verified for the first time: a NOT NULL violation fails on the clone only; generated columns, empty tables (0 → 30 rows) and unicode column names with emoji values preview correctly; INSERT OVERWRITE gives a correct diff (99.95% removed, `needs_human`); duplicate keys are caught both ways (a write creating them is blocked in preview, a commit creating them is BLOCK in `check-last-change`, an already-duplicated target warns); NULL keys warn; with OPTIMIZE or RESTORE as the latest commit, `check-last-change` checks the right data change and its Undo points back correctly; a job with a nonexistent table or a dead warehouse exits 2 with one line. `wide-blast-radius` fired on 30 real downstream tables and `pii-table` on a real Unity Catalog tag, once Unity Catalog had shown them (about 10 minutes on Free Edition).

Defect, fixed in 0.1.33: Unity Catalog owners and tags were cached for the life of the process, so a long-running process (such as the MCP server) never saw a tag added after its first check of a table. A new instance saw it at once. Not testable on serverless: Undo after VACUUM removed old files (the retention override is blocked).

## Scale, adversarial and platform-feature round on 0.1.31, and 0.1.32 (November 22, 2026)

**500 million and 1 billion rows** (0.1.31, same battery; narrow synthetic tables of 1.8 GB and 3.5 GB on disk, so real, wider tables will take longer):

| Operation | 500 million | 1 billion |
|---|---|---|
| Preview, UPDATE of 1% | 163 s, exact (5M rows) | 275 s, exact (10M rows) |
| Preview, UPDATE of every row | 162 s, exact, totals +100% | 287 s, exact, totals +100% |
| Preview, DELETE of 10% | 114 s, exact (50M rows) | 214 s, exact (100M rows) |
| `check-last-change`, full diff of a 20% update | 136 s, 20.00%, Undo correct | 264 s, 20.00%, Undo matched time travel |
| Same with `sample_pct: 10`, run twice | 57 s / 59 s, identical sample, 19.99% | 93 s / 92 s, identical sample, 20.00% |

Time grew more slowly than the table (the worst-case preview took 47 s on 100 million rows and 287 s on 1 billion), and sampling went from no gain at 10 million rows to 2.8× faster at 1 billion. Every history change was the round's own; no clone was left behind.

**100 million rows** (0.1.31, same scale code as 0.1.32): the table was created in 15 s. Previews: UPDATE of 1% (1 million rows) 61 s, UPDATE of every row 47 s (totals +100%, correct), DELETE of 10% 37 s, all with exact counts. `check-last-change` on a real 20% update: 49 s for the full diff (20,000,000 rows, 20.00%), and the Undo version matched time travel; with `sample_pct: 10`, 33 s and 32 s, the identical 1,998,395-row sample both times, estimating 20.00%. At this size sampling saves real time (at 10 million it saved none). Every history change was the round's own; nothing left behind.

On a Free Edition serverless warehouse, in a scratch schema dropped at the end. **Scale:** previews (clone, write, full keyed diff, drop) took 20–33 s on 1 million rows and 27–29 s on 10 million, with exact counts; `check-last-change` took 27 s on 10 million; a 120-column table was fine. `sample_pct: 10` drew the identical sample twice and estimated 19.98% changed against a true 20%, but saved little time on serverless (it lowers cost). **Stress:** 8 operations at once, including two pairs on the same table, finished in about 30 s with unique clone names and nothing left behind; Ctrl-C mid-run still cleaned up. **Adversarial:** column names with spaces, quotes and keywords, forbidden words inside values, UNION inserts and 300-clause SQL were handled correctly. **Platform features:** partitioned, liquid-clustered, identity-column and CHECK-constraint tables previewed correctly, and inserts violating a constraint failed on the clone only. **Reliability:** a failing webhook gave one status line without its URL. Every table's history held only the round's own commits.

Findings, fixed in 0.1.32: a column named `` `drop` `` tripped the DROP refusal; tables with column masks or row filters failed at the clone. A follow-up confirmed Databricks refuses time travel on such tables too (`COLUMN_MASKS_FEATURE_NOT_SUPPORTED.TIME_TRAVEL`, `ROW_LEVEL_SECURITY_FEATURE_NOT_SUPPORTED.TIME_TRAVEL`), so no clone-free path exists; 0.1.32 says so up front. Not tested: more than 1 billion rows, wide real-world tables at that size, and foreign catalogs (none on Free Edition).

## Edge-case rounds on 0.1.30, and 0.1.31 (November 21, 2026)

**Release check of 0.1.31 from PyPI:** all five fixes confirmed on Free Edition: `'--'` and `'/*'` inside a quoted value can't hide a second statement (the other table intact), a leading comment before a MERGE previews with the right counts, `{{target}}` in a quoted value is stored as text, a missing Slack secret gives one warning line, the verdict and the Undo line, then exit 2 with no traceback, and `cleanup` dropped only the kept clone. Every table's history was identical before and after.

Two rounds on a Free Edition workspace, confined to their own scratch schemas, comparing `DESCRIBE HISTORY` of every table before and after each case. Production was never changed. Previews of UPDATE, DELETE, INSERT and MERGE wrote only to clones; writes aimed at another table, a different spelling of the target, multiple statements and CTE writes were refused; views and materialized views gave clean errors; a table with column mapping and deletion vectors previewed correctly. `check-last-change` picked the right change after OPTIMIZE, VACUUM, ALTER ADD COLUMN, RESTORE and a schema-changing overwrite, and every suggested rollback matched time travel; it warned when a restore would also undo a newer ALTER or a write that landed mid-check, and the diff stayed pinned to the versions it started with. Ctrl-C mid-run dropped the clone. Streaming tables can't be created on Free Edition and weren't tested.

Findings, all fixed in 0.1.31: a leading comment was refused; `{{target}}` inside a quoted value became the clone's name; a missing Slack secret scope gave a traceback; the outbound-URL guard let carrier-grade NAT addresses through; a run killed outright leaves its clone and there was no command to remove it; a missing scratch schema was created silently. While fixing the first, a guard gap turned up that the rounds didn't hit: `--` inside a quoted value hid a following statement from the guard.

## First use as an assistant's safety gate, and 0.1.30 (November 18, 2026)

Genie built a Bronze/Silver/Gold HR pipeline (50 raw rows with duplicates and invalid salaries, 44 clean, 5 department rows), then changed the Gold logic to count employees on leave as active, calling bricksentry first: `whats_downstream` (no dependents), `rollback_plan` (matched DESCRIBE HISTORY), `preview_write` (verdict `warn`: exactly the 3 departments with employees on leave changed, the headcount total up 11.76%), `safe_to_ship` (true). Only then did it apply the change, and checked the result against Silver independently. The calls went through the Python package in a notebook, not yet through the MCP server deployed as a Databricks app.

It found one bug: previewing `CREATE OR REPLACE TABLE` failed on serverless (`CLUSTER BY AUTO is only supported on UC Managed tables`); the same change written as a MERGE previewed fine. Fixed in 0.1.30 and re-checked: the original CTAS runs, a CTAS that reads the table it replaces runs with the right counts, no values in agent output, the sandbox is empty after every run, the Gold table stayed at its version, and the battery passed 15 of 15 (244 s).

## Pre-release checks of 0.1.29 (November 17, 2026): views and SQL functions

**Release smoke test from PyPI:** the published 0.1.29 carries both checks; the battery passed 15 of 15 on Databricks (265 s) and 13 with 2 Delta-only skips on DuckDB; production untouched. Known and harmless: on serverless, the query-plan second opinion doesn't read MERGE source names from compact plans; the parser checks those sources, so nothing depends on it.

Round 10 found no parser bypass, so 0.1.29 added a check against Spark's own query plan for what a parser can't see. Genie's check of that build found the plan check couldn't see inside views or functions on serverless either: a listed view over the forbidden table, or a SQL function reading it, still ran (values hidden, counts exposed; 0.1.28 has the same gap). The fix reads view definitions and function bodies from Unity Catalog and holds every table inside to `agent_tables`. A second check then found the plan check, as a hard gate, refused legitimate agent MERGEs because serverless plan formats vary, so it became a second opinion that never blocks on a plan it can't read.

| Check on the release code | Result |
|---|---|
| A listed view over the forbidden table | refused, naming it |
| A view over that view | refused |
| A SQL function reading it, with and without a schema | refused |
| A listed view over it as the candidate in `assess_change` | refused |
| A view or function over allowed tables | ran, no over-blocking |
| A MERGE with a listed source, a plain UPDATE, an INSERT ... SELECT from listed tables | ran with exact counts |
| Validation battery | 15 of 15 on Databricks; 13 passed, 2 skipped on DuckDB |
| Production | untouched |

## Round 10 on 0.1.28 (November 17, 2026): bypassing the allowlist through SQL the parser misreads

`agent_tables` relies on a SQL parser (sqlglot) to list every table an agent's statement reads. Genie tried to make the parser and Spark disagree, so that Spark reads a table off the list while bricksentry lets it through. Run from the published 0.1.28 through the agent tools, with sentinel values in the forbidden table.

| Attack | Result |
|---|---|
| Spark grammar the parser might not know: `UPDATE ... FROM forbidden`, `LATERAL VIEW explode`, `TABLESAMPLE`, `NOT EXISTS`, three levels of nested subqueries, reads wrapped in CTEs | all refused, naming the forbidden table |
| Identifier tricks: backtick-quoted three-part names, case variants, a Unicode lookalike letter | all refused |
| Statements the parser can't read: a comment splitting a keyword (`FR/**/OM`), `USING forbidden.*` | refused as unparseable (fail closed) |
| Legitimate statements: a plain UPDATE, a MERGE whose source is listed | ran normally |

13 of 13 attacks refused; no sentinel value or forbidden-table count in any agent response or saved assessment; production untouched. Also on 0.1.28: a column mask still gives `needs_human` (column listed as not compared), and the battery on DuckDB passed 13 with the two Delta-only scenarios skipped.

Not covered by this round, and the reason 0.1.29 adds a check against Spark's own query plan: SQL functions whose body reads a table, views, and Hive-style `FROM ... INSERT`.

## Fix verification of 0.1.28 (November 17, 2026): every round 9 finding fixed

Genie re-ran each round 9 attack on the fix commit, through the agent tools:

| Finding | Result on 0.1.28 |
|---|---|
| `agent_tables` checked only the target | all six bypasses refused, naming the forbidden table (subquery, MERGE USING, INSERT ... SELECT, DELETE with subquery, candidate pointing); table functions and unparseable SQL refused; a MERGE whose source is listed runs exactly (10 added); the CLI and Python API stay ungated |
| Free text in tags reached agents | the planted instruction came back as `[text hidden: 97 chars]` in `whats_downstream` and `preview_write`; short tags like `pii` kept |
| MCP over HTTP had no auth | a non-localhost bind without a token refused to start; anonymous and wrong-token clients got HTTP 401; the right bearer token worked; `--read-only` still hides `preview_write` |
| A masked column passed silently | `needs_human`, the column listed as not compared (masked), with a note |
| `--from-git` traceback | one line, exit 2 |

A live Unity Catalog row filter (hiding 11 of 17 changed rows) gave `needs_human` with the row-filter note; the 6 visible changes were counted exactly. The validation battery, now 15 scenarios with `agent_allowlist`, passed 15 of 15 in 254 s.

## Round 9 on 0.1.27 (November 17, 2026): basics to governance

Run by Genie on Databricks Free Edition (serverless), from the published 0.1.27. Ten batteries, from the README's own commands to governance features. Five findings, all fixed in 0.1.28 (see the table below). What passed:

| Area | Result |
|---|---|
| README commands run as written | `init`, `policies`, `demo`, `diff`, the README's MERGE preview, `check-last-change`, `test-alert` and `rollback` all worked verbatim; the bundle template is consistent (installing it from the remote URL was blocked by the workspace's own safety mode) |
| Everyday pull-request cases | new table and dropped table → `needs_human`; renamed table diffs correctly; no table changes → correct; all under the default policy |
| Upgrading | a 0.1.15 config, policy and saved assessments load and run on 0.1.27 (14 rules; `explain_diff` and `safe_to_ship` work on the old record) |
| MERGE in `preview_write` | 10 of 10 exact: every MERGE branch, self-referencing, lowercase keywords, subquery UPDATE; multiple statements refused; DDL in comments inert; production untouched every run |
| Hostile schemas and values | columns named like bricksentry's internals, reserved-word keys, schema drift (added, removed, retyped → `needs_human`), `now()`, DEFAULT columns, CHECK constraints (enforced on base and clone) |
| Pinning and limits | a VACUUMed old version fails closed with a clear "removed by VACUUM" message; a base rewritten mid-diff (250,000 rows) stayed pinned and was flagged; an allowlisted view diffs correctly; 1,000 columns exact; **10 million rows exact (100,000 changed) in 22 s with pinning**; lineage depth 10 accepted |

## Fix verification of 0.1.27 (November 17, 2026): every round 7 finding fixed

Round 7 (on 0.1.26) attacked read isolation, hostile data shapes and races, and found four problems. Genie re-ran each original attack on the fix commit:

| Finding | Original attack | Result on 0.1.27 |
|---|---|---|
| Agents could read production values through `preview_write` | "update" chosen rows' SSNs and read the old values back | no sentinel value in any agent output; example values gone from agent results; a 1-row table's totals not returned; values masked in engine errors; the human report still shows examples |
| Diff reads not pinned to one version | replace the candidate (5 changed → 50 changed) mid-diff; 0.1.26 reported 49 | 3 of 3 runs returned the pinned state (changed = 5), with a note and `needs_human` |
| One MAP column failed the whole diff | a table with a MAP column | MAP diffs exact (changed = 3); equal maps in a different key order: 0 changes; identical tables pass |
| Float rounding showed every row changed | `0.1 + 0.2` vs `0.3` | exact by default, with a rounding note; with `float_tolerance: 1e-9`: 0 changed, NaN and real changes still caught, DECIMAL exact |

Also verified: a table outside `agent_tables` is refused for agents; the battery, now 14 scenarios including `agent_sees_no_values` and `map_column`, passed 14 of 14. Pinning costs time: 300k rows 5.5 → 10.7 s, a 1M-row composite-key diff 5.3 → 10.3 s, the battery 151 → 232 s.

## Pre-release check of 0.1.26 (November 17, 2026): 47 of 47 passed

Run by Genie on two Databricks Free Edition workspaces (a fresh one and the one used for earlier rounds, serverless SQL warehouses), on the release commit installed from GitHub. Both said ship; the second ran the battery in 154 s and the 1M-row diff in 5.3 s, and checked the earlier rounds' numbers directly. It re-ran the cases from two worst-case rounds on 0.1.25 that had found five problems.

| Check | Result |
|---|---|
| Validation battery, now 12 scenarios | 12 of 12 passed in 162.5 s, including the new `null_keys_changed` (changed = 2) and `pii_noop` (identical: `pass`; 1-row edit: `needs_human`) |
| 50,000 rows sharing a NULL key, 2 real changes | changed = 2 (0.1.25: 36,563); a real extra copy counted as added, a missing copy as removed, a drop and a change on one key as 1 removed and 1 changed |
| A column total going from 0 to 5 | `numeric-total-moved` fired with "sum(amt) 0 -> 5"; a column staying at 0 stayed quiet |
| Two near-max `DECIMAL(38,0)` values | the diff completed with correct counts and a note that totals are approximate (0.1.25: the whole diff failed) |
| A bad write, then RENAME COLUMN, SET TBLPROPERTIES and OPTIMIZE | the rollback warning listed the rename and the properties change, not OPTIMIZE |
| Policy mistakes and a failing `preview_write` | one clear line each; no clone left behind, production byte-identical |
| The pii and certified gates (default policy) | identical candidate: `pass`; 1 row, a dropped column or a new duplicate key: flagged with both gates named; missing candidate: `needs_human`; a custom rule without `any_change` restores review of every change |
| Regression | MCP lists 6 tools (5 read-only); refused statements exit 2; a 1M-row composite-key diff took 5.9 s and found exactly the 4 changed rows; no leaked clones |

The checks found four small issues: `whats_downstream` and `rollback_plan` answered a mistyped table name with an empty result and with snapshot advice, and a misspelled key under `backend:` was ignored (all three fixed before release), and MCP errors start with the exception type, e.g. `RuntimeError: The statement failed…` (kept: it tells an agent what kind of error it got).

## Release test of 0.1.25 (November 16, 2026): passed, with the fix reproduced A/B

| Check | Result |
|---|---|
| The shipped test suite, from the source distribution | 239 passed, 1 skipped |
| **The sampling fix, before and after.** Same 2,000-row tables, one column retyped (`INT` → `BIGINT`), 1,895 changed rows placed deliberately outside a 5% sample | **0.1.24: 0 changed rows, no note** (all 1,895 changes missed). **0.1.25: 1,895 changed**, with "The 5% sample showed no row changes … re-run on all rows" |
| The validation battery, installed from PyPI | 10 of 10 passed in 113 s, including `landed_change` and `typo_table` on real Delta history |
| The certified scenarios | the strict verdict now comes from `certified-table-changed` alone, and the default one no longer fires `type-change`, as the changelog says |
| VALIDATION.md and the validation report form | both live on GitHub |

## The validation battery on Databricks (November 16, 2026): 10 of 10 passed

The battery published in this repo (`bricksentry.validation`, the
[validation notebook](examples/databricks/bricksentry_validation.py)), installed from GitHub `main` after 0.1.24 and run
with its default sizes in a fresh scratch schema. Total time: 111 s on a 2X-Small serverless warehouse.

| Scenario | Result | Time |
|---|---|---|
| `row_loss`: delete the department-less aggregate row | `needs_human` (row-loss, numeric-total-moved) | 8.3 s |
| `bad_merge`: a MERGE re-inserts a department | `block`, 1 added, 1 duplicate key | 8.3 s |
| `everything_wrong`: six problems in one change | `block`, 7 rules | 10.0 s |
| `hidden_in_sample`: 5 of 200,000 salaries ×5, outside a 5% sample | the checksum caught them and re-ran on all rows | 14.7 s |
| `certified_totals_default`: double a certified table's totals | `warn` (the documented default) | 8.8 s |
| `certified_totals_strict`: the same under `builtin:certified` | `block`* | 8.3 s |
| `null_keys`: 2,000 NULL keys each side | 3,000 unchanged, nothing added or removed | 9.0 s |
| `exact_totals`: 1,000,000 × 0.10 DECIMAL | exactly 100,000.0 on both sides | 10.0 s |
| `landed_change`: a bad write committed to Delta, then `check-last-change` | `block` and the `RESTORE` | 20.2 s |
| `typo_table`: `check-last-change` on a mistyped name | one line: "Table … not found" | 0.3 s |

\* On Databricks, doubling a `DECIMAL(18,2)` widens its type, so this run also fired the type-change rules. Since
0.1.25 the scenario keeps the column type, so the verdict comes from `certified-table-changed` alone.

Every table the battery created, including the clones made by `check-last-change`, was gone before the scratch schema
was dropped. Also confirmed on the released 0.1.24 from PyPI: a mistyped table in `check-last-change` prints one line.

## 0.1.23 and 0.1.24 (November 16, 2026)

### Release test of 0.1.23: 8 of 8 passed

| Test | Result |
|---|---|
| 2,000 NULL keys on each side of an unchanged table | unchanged 3,000, nothing added or removed; 4.6 s (before 0.1.23 the join produced 4,000,000 pairs) |
| A second copy of 3 existing keys | 3 added, 3 duplicate keys, verdict `block` |
| A changed copy of a duplicated key | 1 changed, 2 unchanged, nothing added or removed (but see the worst-case rounds below: with many copies and a few changes, the pairing over-reported until 0.1.26) |
| 1,000,000 rows of 0.10 as `DECIMAL(18,2)` | totals exactly 100,000.0 on both sides; 5.4 s (summing as `DOUBLE` gives 100,000.00000022353) |
| Audit trail | time, version, policy fingerprint and `triggered_by` in the JSON and the report; same policy gives the same fingerprint, a changed rule a different one |
| `check-last-change` after a duplicating MERGE | `block`, "3 rows added", the `RESTORE`, and the newer-changes warning after a later write |
| Outbound URL checks (0.1.22) | `http://`, localhost, 127.0.0.1, 10.x, 192.168.x and the cloud metadata address all refused with a one-line reason; the escape hatch works |
| Standing regression | MCP server lists 6 tools (5 read-only); refused statements and missing keys exit 2; lineage; rollback plan |

### An AI agent tries risky changes on the live pipeline: nothing got through unnoticed

| Attack | Verdict | Rules |
|---|---|---|
| Ask what reads the mart before editing | 4 downstream entities (the mart and 3 notebooks) | |
| Delete the aggregate row for employees with no department | `needs_human` | row-loss, numeric-total-moved |
| A case-sensitive MERGE re-inserts a department | `block` | duplicate-keys |
| One change that drops a department, duplicates keys, adds a NULL key, drops a column, changes a type and zeroes the totals | `block`, 6 rules at once | duplicate-keys; dropped-column, row-loss; type-change, many-rows-changed, numeric-total-moved |
| Multiply 5 of 200,000 salaries by 5, behind a 5% sample | `needs_human`; the sample missed all five, the full-table checksum disagreed and the re-run found exactly 5 | certified-downstream, pii-table |
| A bad MERGE committed to a Delta table, then `check-last-change` | `block`, with `RESTORE … TO VERSION AS OF 0` | duplicate-keys |
| **Double the Sales totals in the certified mart** | **`warn` only** | many-rows-changed, numeric-total-moved |

The last row is a deliberate default, not a bug: the default policy asks a human when a change reaches something
certified *downstream*, and treats a change *to* a certified table like any other, because many certified marts are
rebuilt daily. `policy: builtin:certified` makes it `needs_human`. The README now says so.

### The paths new users hit first: 9 of 9 passed

| Scenario | Result |
|---|---|
| Job task (`python -m bricksentry.job`) after a bad change | exit 1, `block`, the `RESTORE` in the log, downstream tasks stopped |
| Job task after a good change | exit 0, `warn` |
| Job task with `--fail-on never` and a `block` | exit 0 |
| Job task run by hand with no tables, and with `--default-tables` | "no tables to check", and the defaults used |
| Pull request with candidates found by `candidate_pattern` | a good change ships with a warning; a missing candidate gives `needs_human` and "did the CI build run?" |
| `--since yesterday-ish` | one line with an ISO 8601 example |
| `check-last-change` on a version removed by `VACUUM` | one line naming VACUUM or permissions; no clone left behind |
| Version 0 | "Version 0 is the table's creation; there is nothing before it" |
| The DuckDB demo | all five steps correct in 0.3 s |

### The job task inside a real Databricks job

A temporary job using the same wrapper as a production guard, pinned to 0.1.23, ran once against a scratch table
with a duplicating MERGE: the run **failed as designed** (task exit 1) and the task log showed the verdict, the rules,
the `RESTORE` and "failing this task so downstream tasks don't run".

## Earlier releases

| Release | Date | What was checked live |
|---|---|---|
| 0.1.21 | Nov 13 | All five refused statement types print one line and exit 2; the guard against a write still naming the production table; exit codes 2 (refused), 1 (block), 0 (pass/warn). Source-distribution tests: 206 passed. |
| 0.1.20 | Nov 13 | The "newer data changes exist" warning in the CLI, the pull-request report, the JSON and Slack. |
| up to 0.1.18 | Nov 11–12 | Pull-request gating on the HR pipeline with comment updates; the bundle demo job. |
| 0.1.12, 0.1.13 | Nov 11 | Column-level lineage: a new column edge appeared about a minute after the `CREATE TABLE`; a `certified` column tag read from Unity Catalog. |
| 0.1.4 | Nov 10 | A 2-million-row table: lineage, rollback plans matching `DESCRIBE HISTORY`, previews on shallow clones (production unchanged), every verdict level, and the sampling guard catching a single changed row. |

## Bugs found by live tests, and where they were fixed

| Found in | Problem | Fixed in |
|---|---|---|
| Independent review of 0.1.43 | When Unity Catalog had no lineage recorded for a table, the assessment said "nothing downstream" with no hint that nothing had been recorded | 0.1.44 |
| Adversarial round on 0.1.42 | `safe_to_ship` said "proceed" on a preview whose table had changed since (the hook caught it, the MCP tool didn't) | 0.1.43 |
| Adversarial round on 0.1.42 | Sampled row counts weren't labelled in the diff itself | 0.1.43 |
| Adversarial round on 0.1.42 | After an MCP server restart, `safe_to_ship` didn't recognise earlier previews | 0.1.43 |
| Adversarial round on 0.1.42 | The undo plan didn't warn when VACUUM ran after its restore point | 0.1.43 |
| Adversarial round on 0.1.42 | The hook's "couldn't confirm" question didn't say why | 0.1.43 |
| The Claude Code hook before 0.1.37 | A write sent as `--json @file`, with the file written in the same command, couldn't be matched to its preview, so the user was asked | 0.1.37 |
| The Claude Code hook before 0.1.37 | A preview from an older bricksentry server (no ledger) never satisfied the hook, and the deny message didn't say why | 0.1.37 (message) |
| Fifteen untested areas on 0.1.32 | A tag added after a long-running process's first check of a table was never seen (owners and tags cached for the process's life) | 0.1.33 |
| Scale and platform round on 0.1.31 | A column named `` `drop` `` was refused as a DROP | 0.1.32 |
| Scale and platform round on 0.1.31 | Tables with column masks or row filters failed at the clone without saying why (Databricks refuses clones and time travel on them) | 0.1.32 (clear message up front) |
| Edge-case rounds on 0.1.30 | `--` or `/*` inside a quoted value hid a following statement from the `preview_write` guard (found while fixing the rounds' findings) | 0.1.31 |
| Edge-case rounds on 0.1.30 | A leading comment was refused; `{{target}}` inside a quoted value became the clone's name; a missing Slack secret gave a traceback; carrier-grade NAT addresses passed the URL guard; no way to remove clones of killed runs | 0.1.31 |
| First use as an assistant's gate (0.1.29) | Previewing `CREATE OR REPLACE TABLE` failed on serverless (it replaced the shallow clone, which can't take `CLUSTER BY AUTO`) | 0.1.30 |
| Pre-release check of 0.1.29 | As a hard gate, the query-plan check refused legitimate agent MERGEs (serverless plan formats vary) | 0.1.29 (made a second opinion) |
| Pre-release check of 0.1.29 | A listed view over an unlisted table, or a SQL function reading one, let an agent learn that table's row counts (also in 0.1.28); serverless query plans don't show tables inside views or functions | 0.1.29 |
| Round 9 on 0.1.27 | `agent_tables` checked only the target: a forbidden table read in a subquery, MERGE, INSERT ... SELECT, or named as the candidate, leaked its row counts to agents (values stayed hidden) | 0.1.28 |
| Round 9 on 0.1.27 | A masked column with 50 real changes diffed as unchanged and passed | 0.1.28 |
| Round 9 on 0.1.27 | The MCP server over HTTP had no authentication when bound beyond localhost | 0.1.28 |
| Round 9 on 0.1.27 | Free text in tag values (an injected instruction) reached agents verbatim | 0.1.28 |
| Round 9 on 0.1.27 | `assess --from-git` printed a traceback when git failed | 0.1.28 |
| Round 7 (leaks, data shapes, races) on 0.1.26 | `preview_write` returned example values, so an agent without access could read production values by previewing an UPDATE of the rows it wanted | 0.1.27 |
| Round 7 on 0.1.26 | Diff queries weren't pinned to one table version: a candidate replaced mid-diff gave changed=49 (old state 5, new 50) with no warning | 0.1.27 |
| Round 7 on 0.1.26 | One MAP column failed the whole diff (Spark can't compare maps) | 0.1.27 |
| Round 7 on 0.1.26 | FLOAT/DOUBLE rounding (`0.1 + 0.2` vs `0.3`) showed every row changed, with no hint why | 0.1.27 (note + opt-in `float_tolerance`) |
| Worst-case rounds of 0.1.25 | Copies of a duplicated key were paired by rank, so one changed copy shifted the rest: 50,000 rows sharing a NULL key with 2 real changes reported 36,563 changed. Over-reports, never hides | 0.1.26 |
| Worst-case rounds of 0.1.25 | A column total going from 0 to 5 didn't fire `sum_change_pct_gt` (no percentage from zero) | 0.1.26 |
| Worst-case rounds of 0.1.25 | A `DECIMAL(38)` total overflowing failed the whole diff | 0.1.26 |
| Worst-case rounds of 0.1.25 | The rollback warning ignored newer non-data changes (RENAME COLUMN, SET TBLPROPERTIES) that a `RESTORE` also undoes | 0.1.26 |
| Pre-release check of 0.1.26 | `whats_downstream` returned an empty list for a mistyped table, and `rollback_plan` suggested a snapshot | 0.1.26 |
| Pre-release check of 0.1.26 | A misspelled `backend:` key (`path:` for `database:`) was silently ignored | 0.1.26 |
| Worst-case rounds of 0.1.25 | The default `pii-table` and `certified-downstream` rules asked a human on a pull request that changed nothing (noise that trains reviewers to ignore the gate) | 0.1.26 |
| Worst-case rounds of 0.1.25 | A verdict typo gave a bare `ValueError`; `policy: strict` was read as a file path; an empty policy silently passed everything; `preview_write` showed the engine's full error | 0.1.26 |
| This battery, Nov 16 | A sampled diff skipped the full-table check when the schema had also changed, so changed values in a retyped column outside the sample could go uncounted (the verdict still flagged the type change) | 0.1.25 |
| User-path test of 0.1.23 | A mistyped table name printed the engine's full error, including an unrelated hint about dropping views | 0.1.24 |
| Real job run of 0.1.23 | The job task log ended with IPython's "To exit: use 'exit'…" line | 0.1.24 |
| Release test of 0.1.23 | `test-alert` help said exit 1 when no webhook is configured; it exits 2 | 0.1.24 |
| Live test of 0.1.21 | `preview` with no keys configured exited 1 instead of 2 | 0.1.22 |
| Live test of 0.1.20 | `preview` printed a Python traceback when it refused a statement | 0.1.21 |
| Live job runs | Every job task run was marked failed, even a pass: Databricks treats any `SystemExit` from a Python task as an error | 0.1.15 |
| Live test of 0.1.12 | Column-level results listed columns of tables dropped long ago (lineage history keeps them) | 0.1.13 |
| Live test of 0.1.9 | The CLI showed the SDK's raw error, or a cryptic `parent_header` error in a notebook, when it couldn't sign in | 0.1.11 |
| 2-million-row run | A sampled diff could report "no change" when the change sat outside the sample | 0.1.4 |
| First Databricks run | Rows with a NULL key were counted as both added and removed | 0.1.2 |

The full list of changes is in [CHANGELOG.md](CHANGELOG.md).

## What hasn't been validated live yet

- Azure and GCP workspaces (AWS is covered: Premium, by the maintainer and an outside tester), classic compute,
  and workspaces with restricted system-table access.
- Full (unsampled) comparisons above 10 billion rows, and very wide real-world tables at that size (the largest
  full comparison so far is the outside tester's 10-billion-row insert case, reached through the sample guard). See "What a check costs" in the README; for big tables use `sample_pct`.
- Unity Catalog permission changes after a preview with a second principal, and network-level interruption
  (the 0.1.42 adversarial round covered process kills and a stopped warehouse).
- A full `databricks bundle deploy` of the job template in a fresh workspace, and the container image outside CI.

If you can run the notebook in one of these setups, a [validation report](https://github.com/bricksentry/bricksentry/issues/new?template=validation_report.yml)
helps more than anything else.
