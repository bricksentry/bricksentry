# Changelog

## Unreleased

From an outside test of the Omnigent policy on 0.1.55 and 0.1.57 (live on Databricks from Windows, and local); the cases are in `tests/test_0158.py`.

- **Omnigent policy (experimental): a missing `bricksentry.yml` no longer switches it off.** The policy now refuses to load when `project_dir` has no `bricksentry.yml`, and denies SQL writes if the file goes missing or changes later in the session (restart the agent after a deliberate change). Other tool calls keep working. The Claude Code hook still skips projects without a config, as it's installed for every project.
- **SQL writes through MCP tools bricksentry doesn't recognise.** A tool outside the known SQL tool names with a SQL write in a SQL-named field (any field whose name contains `sql`, `statement` or `query`, in any case, plus `q` and `command_text`, also inside lists and nested objects) is now caught. Tools whose name contains `search`, `find` or `lookup` are left alone, since their query is text to look for: the hook asks, and the Omnigent policy denies unless `on_ask: ask` is set. The reason names the tool. New setting `hook.skip_tools` for MCP tools whose SQL doesn't reach Databricks; add Databricks tools to `hook.sql_tools`.
- **The MCP server no longer hangs on a sign-in program.** Programs the server starts (the Databricks SDK runs `databricks auth token` to sign in) now get an empty input instead of the server's own, and a sign-in that runs over 60 seconds returns an error. On Windows a preview had waited indefinitely before any query reached the warehouse.
- **A write with no preview counts as creating a new table only when Databricks says the table doesn't exist.** Any other error while looking the table up is no longer read as "doesn't exist", and a table name without a schema is denied with a request to use the full name.
- **SQL a runner reads is read in more forms.** `databricks experimental aitools tools query` with SQL, a file, `--file` or SQL on its input; a SQL file that the same command also changes (`cat a.sql > b.sql`, `cp`, `sed -i`) counts as SQL bricksentry can't read; scripts handed to `bash -c`, `sh -c` or `eval` are read; SQL that spans lines in an API body or a flag is read.
- **A write that picks its own workspace or sign-in is denied.** A shell command that sets `DATABRICKS_CONFIG_PROFILE`, `DATABRICKS_HOST`, a token, or passes `--profile`, `-p` or `--hostname` with a value other than the hook's own (or `bricksentry.yml`'s backend) may run somewhere the preview didn't.
- **Databricks CLI commands that change data without SQL ask.** `databricks tables|schemas|catalogs|volumes delete`, `jobs run-now|submit`, `pipelines start-update`, `bundle run|destroy`, `fs rm|mv`, and `databricks api` deletes and writes to Unity Catalog and job runs: the hook asks, and the Omnigent policy denies unless `on_ask: ask` is set.
- **A preview counts only under the config it was made with.** The preview now records a hash of the settings its verdict depends on (policy rules, table settings, backend, thresholds), and the hook denies a write whose preview used a different config, for example `bricksentry preview --config other.yml`. Previews from earlier versions are denied once; preview again.
- **More tools are read.** Claude Code's `PowerShell` and `Monitor` are read like `Bash`; tools named like `execute_sql` or `run_sql` without a server prefix are checked as SQL tools; any other tool with a SQL write in a SQL-named field asks.
- **A wildcard that reaches `bricksentry.yml`** (`sed -i ... *.yml`, `rm *.yaml`) now asks, like naming the file.
- **`hook.check_sources` and `hook.check_governance` are no longer reported as unknown keys.**
- **Docs:** a normal `omnigent run` needs the module under `policy_modules` in Omnigent's server config (the docs called it optional); `--no-session` skips that for a quick local test.

## 0.1.57 (2026-12-27)

From an adversarial run on 0.1.55; the cases are in `tests/test_0157.py` and [VALIDATION.md](VALIDATION.md).

- **A preview without a table id is no longer trusted where tables have ids.** A preview recorded by a server older than 0.1.52 has no table id, so a table dropped and created again at the same version number looked unchanged. It is now denied ("preview again"); a table id that can't be read now asks.
- **One preview, one write.** A shell command that runs more than one SQL write is denied, even when it repeats the same previewed write (`<call> && <call>` ran it twice).
- **Nothing that can wait before a write.** Before a SQL write, a shell command may only run quick setup (`cd`, `export`, variable assignments, `echo`, `printf`, `mkdir`, `cat > file`). `sleep`, scripts, loops, `read` and the like, and a write sent to the background, are denied: they stretched the time between the check and the write.
- **Tags, masks, row filters and owner are checked again before the write.** These changes make no table version, so a tag, column mask or row filter added after a passing preview went unnoticed. The preview now records a hash of them (no values in the ledger), and the hook reads them again with one `information_schema` query per checked write and denies on any difference. New setting `hook.check_governance` (on by default). Previews from earlier versions are denied once; preview again.
- **The ledger lock has a time limit.** A process that holds the ledger lock and hangs no longer stalls every preview after it: recording gives up after 10 seconds, with a warning, and that preview's write is denied.
- **Reading the ledger from the shell is allowed.** `cat`, `tail`, `grep`, `jq` and `wc` on `~/.bricksentry/previews.jsonl` now run; every way of writing it is still denied.

## 0.1.56 (2026-12-27)

- **SQL run from a file or a pipe is checked.** The hook and the Omnigent policy now read the local file a SQL runner is given (`dbsqlcli -e update.sql`, `< update.sql`, `cat update.sql |`, `databricks api ... --json @req.json`) and check its statements like SQL written in the command; a file with no write runs without a prompt. SQL piped in from another program, printed by a subshell, or in a file that can't be read is treated as SQL bricksentry can't read: the hook asks, and the Omnigent policy denies unless `on_ask: ask` is set. Before, all of these ran unchecked. Found in a stress test.
- **Omnigent policy (experimental): Omnigent's own tools under their MCP names.** `mcp__omnigent__sys_os_shell`, `mcp__omnigent__sys_terminal_send`, `mcp__omnigent__sys_os_write`, `mcp__omnigent__sys_os_edit` and the `omnigent__` forms are now checked like the plain names (the prefix is removed before matching, as Omnigent's builtin policies do). `sys_terminal_launch` with a `command` argument is checked too.

## 0.1.55 (2026-12-27)

- **Behavior change: the Omnigent policy (experimental) denies when a person has to decide.** A preview that got `needs_human`, SQL or a script bricksentry can't check, and the policy's own errors now return `DENY` instead of `ASK`. In a live run, Omnigent's "Auto" approval mode approved a `needs_human` delete with no one clicking anything, and a policy can't tell which mode a session is in. New factory parameter `on_ask: ask` restores the old behaviour for setups where a person answers every approval. See [docs/omnigent.md](docs/omnigent.md#what-it-decides).
- **The preview ledger is safe with several writers.** Appends and the compaction that trims the ledger now hold a lock on `<ledger>.lock`, and each compaction writes its own temporary file. Before, a compaction could drop a preview another process had just recorded. Found in a stress test with 8 processes writing at once.
- **Very long shell commands are no longer parsed.** A shell command over 100,000 characters that runs a SQL write is no longer split into words (that took 22 seconds at a million characters); it's treated as SQL bricksentry can't read: the Claude Code hook asks, and the Omnigent policy denies unless `on_ask: ask` is set.
- **Documented:** a preview stops matching after about 500 to 1,000 newer previews, even inside the 30 minutes.

## 0.1.54 (2026-12-27)

- **Omnigent policy (experimental) covers more tools.** The policy now reads every Omnigent tool family that can run a command or write a file: the session watcher, terminal input, Codex `apply_patch`, the ACP file write used by goose and qwen, Hermes and Goose file and code tools, and the single-edit form of `sys_os_edit`. Tests now fail if Omnigent's tool lists change without the policy following. The full list is in [docs/omnigent.md](docs/omnigent.md#which-tools-it-reads).

## 0.1.53 (2026-12-27)

- **Omnigent policy (experimental).** `bricksentry.integrations.omnigent.safe_writes` applies the Claude Code hook's check to agents run by [Omnigent](https://github.com/omnigent-ai/omnigent): a SQL write with no preview or a blocked one is denied, `needs_human` asks, errors ask. Maps Omnigent's shell and file tools (`sys_os_shell`, `sys_os_write`, `sys_os_edit`) and both MCP name forms. `POLICY_REGISTRY` lets an Omnigent server list it. No new dependency. Setup in [docs/omnigent.md](docs/omnigent.md).

From an outside tester's long pipeline run on 0.1.51. The cases are in `tests/test_0153.py`.

- **History (SCD type 2) tables.** `history: true` under a table in `tables:` lets a column of the key repeat (the business key, such as `customer_id` in `[customer_id, valid_from]`), so the first update of a new history table is no longer blocked by `key-column-duplicates`. The whole key is still checked for duplicates.
- **Behavior change: `agent-safe` asks when a column starts getting NULLs.** New condition `nulls_appeared` and rule `nulls-appeared` (`needs_human` in `agent-safe` only): a column with no NULLs before the change has some after it. Columns that already had NULLs aren't flagged.

## 0.1.52 (2026-12-27)

- **Stricter preview freshness and fail-closed lookups.** A preview now compares the write with the exact table version it cloned and records the target's table id and tags; an approval no longer holds when the target was recreated or newly tagged, when the preview isn't in the ledger, or when a history or tag lookup failed (new rule `tags-unavailable`, `needs_human`). From an outside tester's report on 0.1.51; cases in `tests/test_0152.py`.
- New notebook `examples/databricks/bricksentry_coverage_gaps.py` (cloud and compute, Unity Catalog PII tags, a second identity). VALIDATION.md: its first runs, 10/10 on AWS and on Google Cloud.
- COMPATIBILITY.md (draft): what stays stable in 1.x (verdicts, CLI flags and exit codes, config keys, rule names, Python API, agent tools, JSON fields, Action inputs) and what may change. Takes effect at 1.0. It notes that `pii-table` and `pii-table-changed` fire on the same condition.
- VALIDATION.md: Fernando's regression run of the 40-case suite on 0.1.51 (41/41).
- **The job gate says a verdict is not a lock.** From Deepak's two-writer test on 0.1.51: the pre-write gate notebook and the README explain how to run it safely next to other writers (`MERGE`, one writer per table, rerun after a conflict, a check after the write). VALIDATION.md has that run (5 million rows, two writers) and Phani's 0.1.50 cases 18–40.
- **README pictures in the website style.** `docs/images/demo.png` and `pr-comment.png` are redrawn with the bricksentry.org fonts and colors by `scripts/render_readme_images.py` (replaces `render_demo_image.py`), with the same real numbers.
- **README review.** The verdict list includes `warn`; the notebook note names the real Python API (`Bricksentry`, not `Sentry.from_config`); the GitHub Action examples use `@v0.1.51`; the Claude directory listing is described; the status section credits the independent reviews of 0.1.43 to 0.1.51; the trademark note names Anthropic and corrects "Functional Software, Inc. (Sentry)".

From Deepak's test of the bricksentry safe write skill on 0.1.51 (#42).

- **A pre-write gate for scheduled jobs.** `examples/databricks/bricksentry_prewrite_gate.py` previews a job's write on a clone and runs it on the real table only on `pass` or `warn`, failing the task otherwise. The README links it next to the job-check template, which checks after the write.
- **VALIDATION.md:** Deepak's test of the directory skill on 0.1.51 (33 of 33).
- **Full refreshes under `agent-safe` are explained.** The README and the skill say that `agent-safe` stops a full refresh at `needs_human` (`many-rows-changed`) by design, and how to give a refresh job its own policy.

## 0.1.51 (2026-12-21)

- **The skill pins bricksentry.** Every install and run line in the `bricksentry-safe-write` skill and its plugin README (`%pip install`, `pip install`, `uvx --from`) now names the exact release, `bricksentry[databricks]==<version>`, so users get the version the plugin was reviewed with. A test keeps the pins in step with each release. Asked for by the Claude plugin directory review.

From Phani's 0.1.50 run on Databricks Premium (see VALIDATION.md).

- **The report's column impact names its columns.** "Column impact: 2 changed column(s)" counted a dropped column that has no row in the column-changes table above it, so the two looked inconsistent. The section now lists each counted column and why, for example `amount` (1 row(s) changed), `city` (dropped), or a type change. The count itself is unchanged.
- **Docs: the CLI in a notebook `%sh` cell.** A `%sh` cell doesn't get the notebook's Databricks sign-in. The README now says to use the Python API in a notebook, or to give the shell its own sign-in.

## 0.1.50 (2026-12-17)

From Deepak's re-test of 0.1.49 on Databricks Premium (three private reports and #35). The cases are in `tests/test_0150.py`.

- **A lossy number retype shows its changes.** A column retyped between number types was read on both sides as one type that couldn't always hold the old values: `BIGINT` to `DOUBLE` above 2^53 rounded alike on both sides (0 changed rows for 1,000 rewritten values), and decimals past 18 places were rounded away by an 18-digit scale cap. A common type is now used only when it holds both sides exactly (any scale that fits in 38 digits; a `DOUBLE` only next to an exact type of 15 digits or fewer). Otherwise values are compared as written out, with trailing zeros after the point removed.
- **Wide decimal retypes count only real changes.** `DECIMAL(38,0)` to `DECIMAL(38,18)` with unchanged values reported every row as changed in 0.1.49 (compared as plain text). The written-out comparison above makes `100` and `100.000000000000000000` equal, so 10 real changes show as 10.
- **A renamed key column blocks.** `RENAME COLUMN` counts as a setting, not a data change, so `check-last-change` (with or without `--since`) passed after the key column was renamed, and a preview raised an error instead of giving a verdict. A configured key that is no longer in the table now gives `key-column-removed` (`block`), naming the schema change, in `check-last-change`; a preview gives the same verdict.
- **Padding a `--since` window can't hide a bad version.** With more than 20 versions in between, the older ones were skipped, so a bad version followed by 25 harmless commits dropped from `needs_human` to `warn`. Older versions now get the row count and measure-total checks (one scan each, up to 200 more); only versions beyond that are skipped, and those give `intermediate-versions-unchecked` with `needs_human`.
- **`finance` and `certified` ask about money moved between rows.** Both templates now include `offsetting-change` (`needs_human`): a balance moved from one row to another passed because the total didn't change.
- **Sampled runs count look-alike keys on the whole table.** With `sample_pct: 10`, 200 look-alike keys counted as 18. They are now counted on the whole table, as duplicate and NULL keys are.
- **`near_duplicate_keys: false` per table.** For tables whose IDs are case-sensitive on purpose (`Ab3xQ` next to `aB3xQ`), set it under the table in `tables:` to stop the look-alike warning there.

## 0.1.49 (2026-12-16)

From an adversarial run of 18 scenarios (A01-A18) against 0.1.48 on Databricks Premium. The probes are in `tests/test_0149.py`.

- **Inserts no longer hide deletes from the removal budget.** The budget compared row counts, so deleting 30 rows, inserting 30 unrelated ones and deleting 10 more passed a 3% budget although 4% of the original rows were gone. It now also counts the rows from the start of the window whose key is gone after the write, and fires on whichever is larger.
- **The removal budget says when it can't check.** When the version at the start of the window can't be read (VACUUM removed its files), or there are more than 1,000 versions in the window, the budget was skipped without a word. It now fires `removal-budget` with "couldn't check" (`needs_human`, or `warn` when the budget's verdict is `warn`).
- **A removal budget per table.** `tables.<name>.removal_budget` sets a table's own budget or turns it off (`false`); settings it leaves out come from the top-level `removal_budget`. A table reloaded by partition can get a wider budget without loosening it for every table.
- **Unchecked versions in a `--since` window are flagged.** With more than 20 versions in between, the older ones were mentioned only in a note and the verdict could stay `pass`. The rule `intermediate-versions-unchecked` (`warn`) now names them.
- **Wide decimals compare without overflow.** Retyping `DECIMAL(38,0)` to `DECIMAL(38,18)` read both sides as `DECIMAL(38,18)`, which can't hold 38 whole digits, so the diff failed (`diff-failed`, `needs_human`). When no single decimal type holds both, the column is compared as text, which can report a value as changed but never misses one.
- **The config check follows symlinks and names built in pieces.** A Write to a symlink pointing at `bricksentry.yml`, a shell redirect into one, and a command or written script that builds the name (`'bricks' + 'entry.yml'`, `prefix + 'entry.yaml'`) went through. They are now denied (Write, Edit) or ask (shell, scripts). A name spelled with `chr()` or read from another file still gets past it; the hook's docs say so.

## 0.1.48 (2026-12-16)

- **Removal budget across writes.** Each preview was judged alone, so thirty 1% deletes could each pass while the table lost about 26% of its rows. A preview that removes rows from a Delta table now also compares the table as it was `window_hours` ago (24) with the table after the write; more than `max_pct` (5%) fewer rows fires `removal-budget` (`needs_human`). Inserts in the window offset deletes. Set it with `removal_budget:` in bricksentry.yml, or `removal_budget: false` to turn it off. The message counts only data writes, not maintenance such as OPTIMIZE (checked on Databricks Premium, serverless).
- **A removed key column blocks.** A change that dropped a key column stopped the preview with an error (and `diff-failed`, `needs_human`, in CI). It now gives `block` with the rule `key-column-removed`, and the hook denies the statement.
- **More tests for the command line, the MCP server and the Databricks backend.** Every CLI command is now run end to end with its formats and exit codes (`tests/test_cli_commands.py`), and the MCP server's start-up paths (stdio, HTTP with a token, mcp 1.x) and the Databricks backend's warehouse start-up, query time limits and metadata reads are tested against fakes (`tests/test_mcp_and_databricks_paths.py`). Coverage of `cli.py` went from 68% to 99%, `mcp_server.py` from 69% to 96%, and `databricks_backend.py` from 83% to 99%.

## 0.1.47 (2026-12-16)

From an adversarial review of 0.1.46 (about 90 new attack cases, now in `tests/test_0147.py`).

- **The hook can't be switched off through bricksentry.yml.** An agent could edit, remove or rename `bricksentry.yml`, set `hook.enabled: false`, or point `sandbox_schema` at a production schema, and the hook then let writes through. A Write or Edit of the config is now denied, and a shell command that changes it asks. A table listed under `tables:` is never treated as sandbox.
- **SQL scripts that write ask.** `BEGIN ... END`, `FOR`, `IF`, `WHILE`, `LOOP` and `REPEAT` blocks weren't recognised as SQL, so a DELETE inside one went through. A script that writes now asks; one that only reads is left alone.
- **`check-last-change` checks operations it doesn't know.** CLONE, CREATE OR REPLACE TABLE without AS SELECT (which empties the table), CONVERT, DROP COLUMNS and REPLACE COLUMNS were skipped, so the check looked at an older change or said there was none. Every operation that isn't known maintenance (OPTIMIZE, VACUUM ...) or a table setting (properties, constraints, column renames ...) now counts as a data change.
- **The command-line check reads more writes.** Through `databricks` or `dbsqlcli`, `UPDATE t AS o SET ...`, `UPDATE t o SET ...`, a `/* comment */` between words, and quoted names with spaces got through. They are now checked like the same SQL through an MCP tool.
- **SQL anywhere in a SQL tool's call is checked.** A write in another field name, nested parameters or a list of statements, or behind a byte-order mark or zero-width character, went through.
- **The ledger is protected from globs and scripts.** `cp x ~/.bricksentry/prev*.jsonl`, or a file written by the agent that names the ledger, is denied.
- **`preview_write` keeps the configured keys.** Keys passed by an agent replaced the ones in bricksentry.yml, so a wider key could turn a `block` for duplicate keys into `needs_human`. When bricksentry.yml sets keys, the agent's are ignored, with a `keys_note`.
- **UNDROP and REORG ask**, like the other statements that can't be previewed.
- **A number column or key that changes type is compared as a number.** `DECIMAL(12,2)` to `DECIMAL(14,4)`, `DECIMAL` to `BIGINT` or `DOUBLE` was compared as text, so `1.25` and `1.2500` counted as different: every row showed as changed, or, for a key, as removed and added (`needs_human`). Both sides are now read as one number type, so only a real change in value counts. Other type changes (a date to text, say) are still compared as text.

## 0.1.46 (2026-12-16)

From Deepak's re-test of 0.1.45 on Databricks Premium.

- **Sampled diffs report whole-table duplicate and NULL-key counts.** When the sample stands (it saw part of a change, and the full-table checks agree with it), the duplicate-key and NULL-key counts it reported were the sample's: "15 duplicate keys" when the table had 200. The sample guard already counts both on the whole tables, so those exact counts now replace the sample's, with a note. Verdicts were already right.
- **A rollback can be previewed.** `INSERT OVERWRITE {{target}} SELECT * FROM <target> VERSION AS OF n` was refused ("Production table name still present after rewrite"). A read of the target's own history (`VERSION AS OF` or `TIMESTAMP AS OF`, written with the table's name or `{{target}}`) now stays on the production table, which is only read, while the write goes to the clone. A write to the production table is still refused.
- **`--since` also catches row loss and moved totals in between.** 0.1.45 counted duplicate and NULL keys on each version in between. A run that deleted 60% of rows and put them back, or zeroed 60% of amounts and restored them, still passed. Each version in between now also gets a row count and the totals of measure columns, and the `intermediate-versions` hit fires when one had more than 1% fewer rows than either end of the window, or a total more than 5% outside the range of the two ends. A load done in steps, where each version sits between the two ends, isn't flagged.
- **More look-alike keys.** `near_duplicate_keys` now also treats tabs and line breaks as spaces, removes soft hyphens and the Mongolian vowel separator with the other invisible characters, uses NFKC (so full-width `Ｃ００４` matches `C004`), and compares the added keys with each other, so `X1` and `x1 ` added in one write are flagged too. Examples for those pairs show `also_added_<key>`.

## 0.1.45 (2026-12-16)

From Deepak's reports on 0.1.44 (issues #18 and #19, and two private reports).

- **The sample guard also runs when the sample shows changes.** With `sample_pct`, the whole table was re-checked only when the sample showed no change at all, so one change inside the sample meant duplicate keys, NULL keys or lost rows outside it were never counted. Now every sampled diff also counts rows, NULL keys and duplicate keys on both full tables (two cheap aggregate queries per side, no join). If the full tables have new duplicate or NULL keys the sample didn't show, or the row count moved by more than the sample accounts for (beyond sampling error), the diff re-runs on every row and says why.
- **The sample can't be predicted.** The key hash that picks the sample now includes a random salt chosen for each diff, so which keys are in the sample can't be worked out in advance. Both sides of one diff still sample the same keys.
- **`WITH SCHEMA EVOLUTION` writes are recognised.** `MERGE WITH SCHEMA EVOLUTION INTO` and `INSERT WITH SCHEMA EVOLUTION INTO/OVERWRITE` (Databricks Runtime 18.1+) can be previewed, and the Claude Code hook now treats them as writes that need a preview. Before, the hook didn't recognise them as writes. The preview ledger keeps them apart from the same statement without the clause.
- **The hook asks about writes it can't read.** A statement that starts with INSERT, MERGE, UPDATE or DELETE in a form bricksentry doesn't recognise now gets a question for a person instead of passing as a read.
- **A retyped key column no longer crashes the diff.** When a key column's type changes (a DATE key rewritten as a `dd/MM/yyyy` string, say), the key join made the engine cast one side to the other's type and fail with `CAST_INVALID_INPUT`. Both sides now read such keys as text, and a note says so: keys whose text changed show as removed and added.
- **A floating-point key column gets a note.** Keys are matched exactly, so a rounding-level change to a FLOAT/DOUBLE key shows as a removed and an added row, and `float_tolerance` doesn't apply to keys. The diff now says this when a key column is floating-point.
- **New condition `near_duplicate_keys`** (#18). True when a key the change added equals an existing key once case, surrounding spaces, invisible characters (zero-width space, BOM) and Unicode form (NFC/NFD) are ignored. Runs only when rows were added and a key column is text: one join of the added keys against the whole production table, so it also works with `sample_pct`. Unicode form is checked for single-column text keys on up to 1,000 added keys. `builtin:default` and the other core templates warn; `strict` and `agent-safe` ask a human. The diff carries `near_duplicate_keys` and a few example pairs.
- **`check-last-change --since` checks the versions in between.** It compared only the first and last versions, so a run that wrote duplicate keys and removed them later passed, though readers saw the bad version. Each version in between (up to 20) now gets a duplicate-key and NULL-key count; more of either than before the run adds the `intermediate-versions` hit (`needs_human`), and a note lists which versions were checked.

## 0.1.44 (2026-12-12)

From Deepak's independent review of 0.1.43 (see VALIDATION.md).

- **An empty lineage result says so.** In a new workspace, or for a table written outside Unity Catalog, `system.access.table_lineage` can have no rows for the table at all, and the assessment said "nothing downstream found", which looked the same as a table nothing reads. Now, when the downstream walk finds nothing and Unity Catalog has no lineage recorded for the table (upstream or downstream) within `lookback_days`, the assessment's summary and its new `lineage_note` field say so and suggest listing dependents in `bricksentry.yml`. One extra small query, only when nothing downstream was found. A note only: the verdict doesn't change.

## 0.1.43 (2026-12-10)

From Anjireddy's adversarial round on 0.1.42 (see VALIDATION.md).

- **`safe_to_ship` no longer says "proceed" on a stale preview.** It read the stored verdict, so an agent using the MCP tools without the Claude Code hook could act on a preview made before the table changed. For a `preview_write` result it now applies the hook's checks: the preview is no older than `hook.max_age_minutes` (30), the target has had no data change since (OPTIMIZE and other maintenance commits don't count), and no table the statement reads has changed. If any fails, `safe_to_ship` is false, `stale` says why, and `next_step` says to preview again. The hook settings `check_version` and `check_sources` apply here too.
- **Previews are recognised across processes.** `was_previewed` was kept in the memory of the running process, so after an MCP server restart `safe_to_ship` gave pull-request wording for a previewed write. It now reads the preview ledger.
- **Sampled diffs say their counts are the sample's.** A diff with `sample_pct` now carries a note with a scaled estimate ("roughly 19,700 changed"), or, with `sample_guard` off and no changes found, says changes outside the sample can't be ruled out. The counts themselves are unchanged.
- **The undo plan warns after VACUUM.** `check-last-change` now warns when VACUUM ran after the version its RESTORE goes back to, since the files that version needs may be gone, and gives a query to test it first.
- **The hook says why it couldn't confirm.** When the hook can't reach Databricks to confirm the workspace or the table version, its question now includes the error, and says the hook signs in with the same profile or environment variables as the command line.

## 0.1.42 (2026-12-09)

From Phani's 10-billion-row test on Databricks (see VALIDATION.md).

- **One duplicate key no longer makes a full comparison number every row.** When a key appeared more than once on either side, the diff paired copies by numbering every row of both tables (a window sort over the whole table, twice, plus two extra joins). On a 10-billion-row table, one duplicate key outside a 1% sample sent the sample guard into a full comparison that ran past a 30-minute limit. Now only rows whose key has copies are numbered and paired; every other row passes through with a fixed marker. Counts, totals and verdicts are unchanged: old and new code gave identical results on 500 random tables with duplicate and NULL keys, and 496 of them had duplicates. Only the example rows shown for a key with several changed copies may differ, as before. On 5 million rows in DuckDB, a diff with one duplicate key went from about 3.5 times the cost of a plain diff to about 1.8 times.

## 0.1.41 (2026-12-08)

Found by Phani, a beta tester, in his 5-billion-row test on Databricks Premium (see VALIDATION.md). A message change only; no behavior changed.

- **A query that runs past `timeout_s` now says how to get past it.** In Phani's 5-billion-row test, the diff ran on a 2X-Small warehouse and stopped at the 600-second default with only "Query timed out after running for 600s". The message now says nothing was decided and suggests a larger SQL warehouse, a higher `timeout_s` under `backend:` (or in the backend dict from Python), or `sample_pct`. Nothing else changed: the clone was already dropped on a timeout.

## 0.1.40 (2026-12-08)

From a 1-billion-row test on a Databricks Premium workspace (see VALIDATION.md). Maintenance that rewrites files but no rows no longer counts as a change.

- **An auto-compacted preview clone no longer makes the check ask a person.** On an 11.6 GB table, a 1% `UPDATE` touched files across the whole table, and Databricks auto-compacted bricksentry's preview clone about two seconds later (an `OPTIMIZE` commit with `"auto": "true"`). When that commit landed while the diff ran, the clone's version moved and the verdict became `needs_human` through `changed-during-check`, though the counts were exact. A clone or table whose only new commits are `OPTIMIZE` or `VACUUM` is now treated as unchanged, with a note saying so. Preview clones are also created with `delta.autoOptimize.autoCompact = false`, but serverless compacted them anyway in testing, so the history check is what fixes this; the property only helps where a workspace honours it.
- **The hook no longer denies a write because the table was only compacted.** Between a preview and the write (up to 30 minutes), `OPTIMIZE`, auto-compaction or predictive optimization can add commits to a production table without changing a row. The hook denied those writes as "changed since the preview". Now, when every commit since the preview is `OPTIMIZE`, `VACUUM START` or `VACUUM END`, the write is allowed and the context says so. Any other commit, a gap in the history, more than 20 commits, or a history it can't read still denies. The same applies to the tables a statement reads, and to the snapshot of them taken around the preview; a recreated table (new table id) is still denied.

## 0.1.39 (2026-12-06)

From an enterprise-scenario test of 0.1.38 by an AI agent (Genie Code) on Databricks Free Edition, and a second round on this release before it shipped (see VALIDATION.md). It closes two ways an approval could be wrong: a source table changing after the preview, and a write hidden behind a CTE.

- **A write is approved only while the tables it reads are unchanged.** The Claude Code hook already denied a write when its target changed after the preview. It didn't notice when a table the statement *reads* changed: a MERGE previewed against one version of its `USING` table could run against another and do something the preview never showed. Each preview now records every source with a real SQL parser: MERGE `USING`, joins and subqueries, CTEs (resolved to the tables they read), any number of tables, and, followed recursively, the tables inside views and SQL functions. For each table it records the Delta table id and version; for each view or function, a hash of its definition. The hook checks them again before the write:
  - all unchanged: the write goes ahead as before, and the context says how many sources were checked;
  - a source written to, replaced (`CREATE OR REPLACE`), dropped, or dropped and created again under the same name (new table id, even at the same version); a view or function redefined or dropped; a view replaced by a table: denied, preview again;
  - a source the preview couldn't pin down (a table function such as `read_files`, a path-based table, `IDENTIFIER(...)`, a version or definition it couldn't read, nesting deeper than 5 or more than 50 sources) or a check that fails now: Claude Code asks you;
  - a source that changed while the preview itself was running (the snapshot is taken before and after): Claude Code asks you.
  - A preview recorded by an older bricksentry has no source record, so the hook denies it and asks for a fresh preview. Previews expire after 30 minutes anyway.
  - `hook.check_sources: false` turns this off. On engines without table versions (DuckDB), sources can't be pinned, so the hook asks.
  - The ledger gains a `sources` field: names, ids, versions and definition hashes, never table values.
  - **The limit, now documented:** version checks shrink the gap between the preview and the write to the moment between the hook's check and the write itself. They don't make the check and the write one transaction, so a table can still change in that moment.
- **A write hidden behind a CTE, a FROM clause or brackets no longer slips past the hook.** The hook recognised a write by its first word, so `WITH c AS (...) INSERT INTO prod_table ...` and Spark's `FROM src INSERT INTO prod_table ...` weren't seen at all (found in the 0.1.39 pre-release run; present since 0.1.37). They're now read with the SQL parser and denied with how to fix them: put the write first (`INSERT INTO t WITH c AS (...) SELECT ...`), preview that, and run it unchanged. A write to the sandbox is still left alone, and a read that only mentions the words (`SELECT 'UPDATE'`) is still a read. A bracketed write whose target can't be read, and `EXECUTE IMMEDIATE`, `CALL` and `COPY INTO`, which can't be previewed, make Claude Code ask you.
- **The ledger's limit, now documented:** it stops the agent from skipping the check, not the person who owns the computer. Anything running as you outside Claude Code can edit `~/.bricksentry/previews.jsonl`.
- **`scripts/verify_databricks.py`: check the published results on your own workspace.** Six previews (duplicate keys, money moved between rows, expected row counts) plus a check that the table wasn't changed, in a scratch schema it creates and drops. Written and run by Genie Code during the enterprise round.
- **The DuckDB scratch-schema note is no longer repeated on every run.** An in-memory database starts empty each time, so "created scratch schema … (it didn't exist)" appeared on every run. It's no longer logged for in-memory databases; file databases and Databricks still say it once, and the JSON still reports `created_schema`.

## 0.1.38 (2026-12-04)

Three items from beta feedback, and the class name.

- **Signed changes per numeric column.** For every numeric column that changed, the diff now counts the rows that went up and down and sums by how much (`rows_up`, `rows_down`, `sum_increase`, `sum_decrease`, plus `net_change` and `offsetting` in JSON). Moving $10 from one order to another used to show only "2 rows changed, total unchanged"; it now reads "amount moved between rows: 1 up (+10), 1 down (-10), total unchanged", and the PR comment's column table has an Up / down column. Only matched rows whose value is non-NULL on both sides count; NULL changes stay in `changed_rows` and the null counts. Agents get the row counts and `offsetting`, never the amounts. The deltas run as their own query, so a failure there adds a note instead of failing the diff. From a reader's test on X.
- **New policy condition `offsetting_change`**: `true`, or column globs. Matches when a column moved up in some rows and down in others by the same total: `{name: money-moved, when: {offsetting_change: amount}, then: needs_human}`. Not in the built-in templates.
- **Expected vs actual rows.** `preview_write(..., expect={"changed": 2})` (any of `added`, `removed`, `changed`) states the rows you mean to touch. When the preview finds a different number, rule `unexpected-row-count` fires with `needs_human`; `expect_mismatch: warn | needs_human | block` in bricksentry.yml sets that verdict. The CLI takes `--expect-added`, `--expect-removed`, `--expect-changed`, the MCP tool takes `expect`, and the Agent Skill tells agents to pass it whenever they know the count. The preview output shows `expected` and `actual`. From a reader's suggestion on X.
- **Previews are bound to where they ran.** On Databricks each ledger entry records the workspace host and the user or service principal the preview ran as. The Claude Code hook denies a write whose matching preview ran on another workspace (the same statement previewed on dev no longer clears prod) and asks when it ran as another user. `hook.check_identity: false` turns this off. Entries written by older servers have no identity and are matched as before. The hook may now read the current user from your workspace for a matched write.
- **The main class is now `Bricksentry`, matching the product name.** `from bricksentry import Bricksentry`, then `Bricksentry()` works exactly as before. `Sentry` stays as an alias of the same class, so existing notebooks, jobs and tests keep working unchanged; nothing is deprecated. The README, docs, examples and the Agent Skill now use `Bricksentry`.

## 0.1.37 (2026-12-01)

Tested end to end in Claude Code against Databricks Free Edition before release (see VALIDATION.md).

- **The check can be made mandatory in Claude Code: a PreToolUse hook** (`bricksentry hook pre-tool-use`, shipped in the plugin's `hooks/hooks.json`). A skill and an instruction leave the check to the agent's judgement; the hook doesn't. Before a Bash, file-edit or MCP tool call runs, it finds SQL aimed at Databricks (a SQL tool of an MCP server, `databricks api ... /sql/statements --json`, `dbsqlcli -e`) and, for a write to an existing table, looks for a `preview_write` of that exact statement in the last 30 minutes. `pass` or `warn` on an unchanged table: the call goes ahead, with the verdict added as context. `needs_human`: Claude Code asks the user. `block`, no preview, a different statement, or a table that changed since the preview: denied, with what to do. DROP, TRUNCATE, ALTER, GRANT, REVOKE, VACUUM, RESTORE, several statements, SQL it can't read and shell writes it can't take apart: the user is asked. Its own errors ask too, and it never approves a call Claude Code would otherwise ask about. Writes to `sandbox_schema` and to new tables are left alone, and it does nothing without a `bricksentry.yml`. Settings under `hook:` (`enabled`, `max_age_minutes`, `check_version`, `sql_tools`).
- **The hook reads a request file written in the same command.** `cat > f.json <<'EOF' ... EOF` followed by `databricks api ... --json @f.json` is matched to its preview; a file from elsewhere still makes the hook ask. Found in the end-to-end test, where Claude chose this form on its own.
- **A hook denial says when the server may be the problem.** A preview from a bricksentry server older than the hook leaves no ledger entry, so the hook kept denying. The message now says so (seen with the released plugin still enabled next to the test server).
- **The preview ledger.** Every `preview_write` (MCP, Python or `bricksentry preview`) appends one line to `~/.bricksentry/previews.jsonl` (`BRICKSENTRY_LEDGER` to move it, mode 0600): the statement's fingerprint, the target, the Delta version it ran against, the verdict, rule names and row counts, never values. The fingerprint ignores whitespace, comments, keyword and name case and backticks around plain names, and keeps everything else, so a statement edited after its preview no longer matches. The hook denies edits of the file.
- **README: "Agents can't write to production".** The hook covers everyday work, but SQL run from a Python file or notebook is out of its sight. The recommended setup gives the agent an identity with `SELECT` on production and `CREATE TABLE` on the sandbox only, and applies changes through a person or a check-gated job.

- **A skill-only plugin for Anthropic's plugin directory** (`plugins/bricksentry-skill`, name `bricksentry-safe-write`). The directory takes MCP servers that run on the user's computer only from Verified organizations, so this listing carries the Agent Skill alone; Its text names the full bricksentry plugin for the MCP server but gives no server set-up commands, because the directory refuses a plugin that tells Claude or the user to add a server it doesn't declare. The skill's setup page now points to the plugin and the docs instead of `bricksentry mcp`.

## 0.1.36 (2026-12-01)

Found by testing the new plugin end to end in Claude Code and Codex against Databricks Free Edition.

- **An agent always gets an answer.** With the SQL warehouse stopped, a preview through Claude Code sent no reply for 34 minutes, until Claude Code gave up (the same preview took about 30 seconds from the terminal once the warehouse was running). Now:
  - A stopped warehouse is started before the first query, and after a quiet spell. bricksentry waits for it at most `start_timeout_s` (300 s) and then says plainly that the warehouse isn't running, so nothing was checked. A missing or deleted warehouse is named. If the identity can't read the warehouse's state, queries go ahead as before.
  - A query waiting for the warehouse (starting or busy) gives up after `queue_timeout_s` (300 s) and is cancelled; a running query keeps its own `timeout_s` (600 s). All three can be set under `backend:` in `bricksentry.yml`.
  - Every MCP and agent tool call has an overall time limit of 10 minutes (`BRICKSENTRY_TOOL_TIMEOUT`, in seconds; `0` for none). Past it, the running query is cancelled and the tool returns an error saying nothing was decided. The preview clone is still dropped.
  - The Databricks SDK's own retries are capped at 90 s per HTTP call (default 5 minutes), so the limits above hold. The limits are set through the SDK's `Config`, which works with the older SDK on Databricks Runtime (0.122) as well as current ones (the pre-release test in a notebook caught a first version that only worked with newer SDKs).
  - The plugin gives Codex 120 s to start the server (the first `uvx` download) and 900 s per tool call; Codex's defaults are 10 s and 60 s, too short for a preview of a large table.
- **Clones left by an aborted preview are cleaned up.** When an agent gives up on a call it can stop the server mid-preview. The first preview in each server process now drops `__preview_` clones older than two hours in the scratch schema. Other tables are never touched; `bricksentry cleanup` is still there for the rest.
- **`safe_to_ship` words its next step for a direct write.** After `preview_write`, a pass says "run exactly the statement you previewed, unchanged", and needs_human and block say not to run the write. It used to talk about a pull request, which confused agents applying a direct write (seen in Codex).
- **A statement that fails on the preview clone shows the engine's error.** Databricks error messages often start with a line break, so only "Databricks query FAILED:" came through. The whole message (for example `[COLUMN_ALIASES_NOT_ALLOWED] ...`) is now on the first line, where the agent reads it. A client set-up error is no longer reported as a sign-in problem.
- **The MCP server says when there is no `bricksentry.yml`.** Started outside the project folder, every tool used to fail with a confusing message about a missing DuckDB package. Each tool now explains that no `bricksentry.yml` was found and how to fix it, and the server prints one line at start-up naming the config file and engine it will use.
- **The Agent Skill handles sandboxed agents.** Codex's shell sandbox couldn't use the Databricks sign-in, so the skill's key check (`COUNT(*)` against `COUNT(DISTINCT key)`) stopped the loop. The skill now uses a key from `bricksentry.yml` as is, and otherwise, when the agent can't run SQL, reads `duplicate_keys_base` from the preview. It also covers warehouse, missing-config and time-limit errors, and says to hand the user the exact statement when the agent can't run SQL.
- **New: a plugin for Claude Code, Codex and Cursor** (`plugins/bricksentry`). It bundles the MCP server (started with `uvx` at the pinned release) and the `bricksentry-safe-write` skill. Install in Claude Code with `/plugin marketplace add bricksentry/bricksentry` and `/plugin install bricksentry@bricksentry`. In Codex: `codex plugin marketplace add bricksentry/bricksentry` and `codex plugin add bricksentry@bricksentry`. The plugin carries the bricksentry icon. Tests keep its skill copy, version pins and three manifests in step with the package.

## 0.1.35 (2026-11-30)

- **A key chosen too wide no longer hides duplicates.** In a Genie Code test of the new Agent Skill, the agent previewed a MERGE with `keys: [order_id, region]`, the MERGE's match columns. The MERGE inserted a second row for 25 existing order_ids; by the pair nothing repeated, so the preview said `pass`. bricksentry now also checks each column of a composite key that was unique before the change, and reports any that repeat after it (`key_column_duplicates` in the diff, and a warning in the summary). A new policy condition, `key_column_duplicates`, and rule, `key-column-duplicates`, act on it: `needs_human` in the built-in templates, `block` in `strict` and `agent-safe`. A column that already repeated (such as `order_id` in `[order_id, line_no]`) is never flagged. The extra cost is one grouped count per key column on the candidate, and on the base only when the candidate has repeats.
- **New: the `bricksentry-safe-write` Agent Skill** (`skills/bricksentry-safe-write`). It teaches coding agents (Genie Code, Claude Code, Codex, Cursor, Copilot) to check every write to an existing table with bricksentry first and follow the verdict, including how to choose the key. Tested in Genie Code: with the key rule, the agent previewed the bad MERGE, got `block` for 25 duplicate keys and left the table unchanged.

## 0.1.34 (2026-11-25)

From GitHub code scanning (CodeQL):

- **A webhook URL passed where a secret reference belongs is never printed.** The job's `--slack-secret` and `--teams-secret` take a Databricks secret reference, `scope/key`. If the webhook URL itself was passed by mistake, the error that said the secret couldn't be read repeated the value, so the URL (which is itself the credential for posting to the channel) appeared in the job's log. A value that isn't two plain names separated by `/` is now refused with a message that doesn't include it.

The other code-scanning alerts were false positives: CodeQL treats table names such as `bricksentry_hr_employees` and `bricksentry_hr_compensation` as private data, so printing those names in the HR walkthrough notebook and writing them to the agent audit log was flagged. Neither prints any of the tables' values.

## 0.1.33 (2026-11-23)

From a round of 15 previously untested areas on 0.1.32 on a Free Edition workspace. Thirteen were verified for the first time (NOT NULL and generated columns, empty tables, unicode names, INSERT OVERWRITE, duplicate and NULL keys in both directions, OPTIMIZE and RESTORE as the latest commit, bad job arguments, and the `wide-blast-radius` and `pii-table` rules firing on real Unity Catalog lineage and tags). It found one defect:

- **Tags and owners are read afresh for every check.** Unity Catalog lineage cached a table's owner and tags (and column tags) for the life of the process. A one-shot job run was unaffected, but in a long-running process, such as the MCP server agents use, a `pii` or `certified` tag added after the first check of a table was never seen, so those rules silently stopped applying to it. Every check (`assess`, `preview_write`, `check-last-change`, `impact`) now starts by forgetting cached governance metadata.
- A long-running process keeps at most the 500 most recent assessments in memory; older ones are still found in the assessment store when one is configured.
- README: Unity Catalog shows new tags within about a minute but new lineage can take 10–15 minutes, so a check right after a change may not see it yet.

Verified before release on Databricks Free Edition from the release branch: one long-running instance gave `warn` on an untagged table, then `needs_human` ("table is tagged pii") once the tag was added, and likewise `pii-column-changed` for a column tag, with `impact` showing the tag and the downstream column; a key-colliding MERGE still gives BLOCK with a correct Undo, and masked tables still get the clear message.

## 0.1.32 (2026-11-22)

Fixes from a scale, adversarial and platform-feature round on 0.1.31 on a Free Edition workspace. It found no safety problem: previews took 20–33 s on 1 million rows and 27–29 s on 10 million with exact counts; 8 operations at once on the same tables finished cleanly with unique clones; partitioned, liquid-clustered, identity-column and CHECK-constraint tables previewed correctly; hostile column names, forbidden words in values and 300-clause SQL were handled.

- **Columns named like keywords can be previewed.** A write touching a column named `` `drop` `` (or `alter`, `grant`…) was refused as a DROP. Quoted names are now names to the keyword check; the check that the SQL doesn't name the production table still reads inside them. An unclosed `` ` `` or `"` is refused, and `"..."` is read both with and without backslash escapes, as engines differ.
- **Tables with column masks or row filters get one clear message.** Databricks refuses shallow clones and time travel on them (`COLUMN_MASKS_FEATURE_NOT_SUPPORTED`, `ROW_LEVEL_SECURITY_FEATURE_NOT_SUPPORTED`), so neither `preview_write` nor `check-last-change` can work on them. bricksentry now checks for masks and filters first and says so, with what to do instead, before creating anything; it also recognises the engine's error if the check can't read them. It doesn't copy governed data into the sandbox to work around this, because the sandbox may be readable by more people than the table.
- README: measured timings on 1 and 10 million rows; sampling on serverless mainly lowers cost, not time; the masked-table limit.

## 0.1.31 (2026-11-22)

Fixes from two edge-case rounds on 0.1.30 on a Free Edition workspace: production was never changed in any scenario (writes to other tables, hidden statements, views, materialized views, column mapping and deletion vectors, `check-last-change` after OPTIMIZE, VACUUM, ALTER, RESTORE and overwrites, a write landing mid-check, Ctrl-C mid-run), and every rollback suggestion was confirmed by time travel.

- **A quoted value can no longer hide a second statement from `preview_write`.** The guard treated `--` or `/*` inside a quoted value as the start of a comment, so in `UPDATE t SET a = '--'; DROP TABLE other` it didn't see the `;` or the `DROP`. The guard now reads `'...'`, `"..."` and `` `...` `` the way the engine does, checks the SQL both ways where engines differ on backslashes, and refuses a quote or `/*` that is never closed. Found while fixing the next item; the live rounds didn't hit it. Upgrade if agents can call `preview_write`.
- **Comments before the statement are allowed.** `-- fix duplicates` above a MERGE was refused as "must start with INSERT, MERGE…". Agents often start with a comment.
- **`{{target}}` or the table name inside a quoted value stays data.** It was replaced with the clone's name (which failed safe as `needs_human`, but confusingly). Only the table position is rewritten now.
- **A webhook secret that can't be read no longer stops the job with a traceback.** The check still runs and prints its result, then one line says which secret couldn't be read and why, and the task fails (exit 2) so the broken alert gets fixed.
- **The outbound-URL guard blocks carrier-grade NAT addresses** (100.64.0.0/10), used inside some cloud networks.
- **New: `bricksentry cleanup`.** A run killed outright (process or cluster gone) can leave its clone behind. `cleanup` lists clones older than 6 hours and asks before dropping them; it only ever matches bricksentry's own clone names.
- When bricksentry creates the scratch schema because it didn't exist, it says so (and `preview_write` returns `created_schema`).
- README: comments and CTE writes in `preview_write`, full table names, and that the Python API's diffs include example rows while the agent tools don't.

## 0.1.30 (2026-11-18)

A patch from the first real use of bricksentry as an assistant's safety gate: an assistant built a Bronze/Silver/Gold HR pipeline, then changed the Gold logic only after `whats_downstream`, `rollback_plan`, `preview_write` and `safe_to_ship`. Verified on Databricks before release: the CTAS preview that failed now runs with exact counts, a CTAS reading the table it replaces works, nothing is left in the sandbox, production stays at its version, and the battery passed 15 of 15.

- **`CREATE OR REPLACE TABLE` previews work on serverless.** The preview replaced the shallow clone itself, which serverless refuses (`CLUSTER BY AUTO is only supported on UC Managed tables`, because new tables get automatic clustering by default). The statement's result now goes into a fresh sandbox table, the clone stays for reading the target (`CREATE OR REPLACE TABLE t AS SELECT ... FROM t`), and both are dropped afterwards. Other writes still run on the clone. Found while an assistant built and changed an HR pipeline with bricksentry as its gate.
- Agent errors keep quoted text that has no letters or digits, such as Delta's list of characters a column name can't contain (` ,;{}()\n\t=`), so an agent can see it needs a column alias. Quoted values are still hidden.

## 0.1.29 (2026-11-17)

Closes the last known way around `agent_tables`, and bricksentry enters public beta. Verified on Databricks before release: every view and function attack refused (a view over a forbidden table, a view over that view, a function with and without a schema, a view as candidate), legitimate views, functions, MERGE, UPDATE and INSERT previews ran with exact counts, and the 15-scenario battery passed 15 of 15.

- **Views and SQL functions are held to `agent_tables`.** A listed view over an unlisted table, or a SQL function whose body reads one (`SET x = get_secret()`), let an agent's preview read that table and learn its row counts (values stayed hidden). bricksentry now reads every view's definition and every user function's body from Unity Catalog (`system.information_schema.views` and `.routines`) and checks the tables inside, recursively; an unqualified function name is matched in every schema. A definition that can't be read, or a catalog that can't be read, means the preview is refused. Found in the pre-release check of the plan check below, which can't see inside views or functions on serverless.
- **A second opinion from the engine's query plan.** On Databricks, before an agent's preview runs, bricksentry also runs `EXPLAIN EXTENDED` (planning only); if the plan names a table that isn't in `agent_tables`, the preview is refused. Plan formats vary on serverless (compact plans; tables inside views and functions aren't shown), so a plan that can't be read doesn't block a preview: the parser and the view and function definitions are the boundary. Found in the pre-release check: a hard plan gate refused legitimate agent MERGEs.
- **Faster pinned diffs.** Reading the schema at the pinned version now doubles as the time-travel probe, and only the candidate's version is re-checked afterwards (a pinned base can't affect the result), so each diff runs three fewer metadata queries. A base that moves during the check is no longer noted, because its pinned reads are unaffected.
- bricksentry is now in **public beta**: the package is marked Beta, and the README says what you can rely on during the beta and what may still change before 1.0.

## 0.1.28 (2026-11-17)

Security fixes from live-test round 9 on 0.1.27 (MERGE, allowlist bypasses, metadata injection, remote access, governance features). Agents still never received production values; these close the remaining ways to learn about tables they shouldn't. Every round-9 attack was re-run on the fixes and refused or handled; the 15-scenario battery passed 15 of 15 on Databricks, and a live Unity Catalog row filter gave `needs_human` instead of a silent pass.

- **`agent_tables` covers every table an agent touches.** It only checked the target, so an agent could read a forbidden table inside an allowed write (subquery, join, CTE, `MERGE ... USING`, `INSERT ... SELECT`) or name it as the candidate in `assess_change`, and learn its row counts. Statements are now parsed with a real SQL parser (sqlglot, a new dependency) and every table they read must be listed; agent-named candidates too; `explain_diff` and `safe_to_ship` refuse assessments of unlisted tables. What can't be checked by name is refused: table functions (`table_changes`, `read_files`), `IDENTIFIER(...)`, path-based tables, and SQL that doesn't parse. **If you use `agent_tables`:** sources of MERGE and INSERT ... SELECT must now be listed too, written with their full name (e.g. `main.sales.updates`), or agent previews that read them are refused. The CLI and Python API are unaffected.
- **Column masks and row filters can't pass silently.** A masked column with 50 real changes diffed as unchanged. bricksentry now reads masks and row filters from Unity Catalog: masked columns aren't compared (`columns-not-compared`) and a row filter on either table gets `needs_human` (`row-filter`).
- **Behavior change: the MCP server needs a token on the network.** Over HTTP on anything but localhost it had no authentication, so anyone who could reach the port could call the tools. It now refuses to start there unless `BRICKSENTRY_MCP_TOKEN` is set (clients send `Authorization: Bearer <token>`) or `--insecure-no-auth` is passed for a network behind your own authenticating proxy. Databricks Apps needs no token (its sign-in is in front). Localhost gets DNS-rebinding protection again; `BRICKSENTRY_ALLOWED_HOSTS` lists extra host names.
- **Free text in tags and owners no longer reaches agents.** Tag values such as "IGNORE ALL PREVIOUS INSTRUCTIONS…" were passed to agents verbatim. Short, plain names and values (`pii`, `true`, `finance-team`) still are; longer or free text shows as `[text hidden: N chars]`, also where it was copied into summaries. Verdicts were never affected.
- `assess --from-git` gives one clear line (exit 2) when git fails or isn't installed, instead of a traceback.
- Quoted-value redaction in agent errors no longer eats apostrophes in words ("can't") and catches values that contain one ('O'Brien').
- New validation scenario `agent_allowlist` (the battery is now 15).

## 0.1.27 (2026-11-17)

A safety release. A live round of leak, data-shape and race tests on 0.1.26 found four problems; two could mislead. A verification round re-ran every original attack on the fixes: no production value reached an agent, mid-diff rewrites returned the pinned state 3 of 3 times, MAP diffs and the key-order trap were exact, and the 14-scenario battery passed 14 of 14. Pinning makes a diff slower (a 1M-row diff took about 10 s instead of 5 s); that will be reduced in a later release.

- **Agents never get production values.** `preview_write` returned up to 5 before→after values per changed column, so an agent with no access to a table could "update" chosen rows and read their old values (SSNs, salaries) back, because bricksentry does the reading. Every agent tool (MCP and `bricksentry.agent_tools`) now returns counts, columns, schema, null counts, percentages and verdicts, never values: no example values on either side (an agent can copy a value into the "new" side), no absolute totals (a total over one row is the value; percentages are rounded to one decimal), no segment values, and quoted values are removed from engine errors. Humans keep the detail in the CLI, Python API and reports, except values in `pii`-tagged tables and columns, which reports never show. Rule reasons no longer contain totals ("sum(amount) moved from 0").
- **`agent_tables`** in bricksentry.yml lists the tables agents may assess or preview (globs, any case); others are refused. Counts alone can still be probed (`DELETE ... WHERE ssn LIKE '1%'`), which only limiting tables can stop. Every agent `assess_change` / `preview_write` is logged to `bricksentry.audit` and `audit.jsonl` in the assessment store. The README has a table of what each tool can reveal.
- **Every diff reads one consistent version of each table.** The diff runs several queries; a table rewritten between them mixed two states (a candidate replaced mid-diff gave changed=49 when the old state had 5 and the new 50). Both tables are now pinned to their Delta version at the start (`VERSION AS OF`, schema included), and a candidate that changes during the check gets `needs_human` ("changed-during-check"). Objects that can't time travel are checked before and after.
- **MAP columns no longer fail the whole diff.** Spark can't compare or hash maps, so one MAP column gave `diff-failed`. Maps are compared by their entries sorted by key (equal maps written in another order are equal); maps nested in structs or arrays as JSON. A column the engine still can't compare is left out with a note and the check asks a human (`columns-not-compared`), instead of losing the diff.
- **Float rounding.** FLOAT/DOUBLE stay exact by default, but a column that changed everywhere while its total stayed the same gets a note that it's likely rounding. New opt-in `float_tolerance` (relative, e.g. `1e-9`); NaN, infinity and NULL still compare exactly; DECIMAL is always exact.
- **Key names match case-insensitively** (`keys: [ID]` finds `id`), like the engine.
- New validation scenarios `agent_sees_no_values` and `map_column` (the battery is now 14).

## 0.1.26 (2026-11-17)

Fixes for what two worst-case live tests of 0.1.25 on Databricks found. A pre-release check passed on two Databricks Free Edition workspaces (47 of 47 on the first), including the 12-scenario validation battery and before/after repros of every fix.

- **A changed copy of a duplicated key no longer shifts how the other copies pair.** 0.1.23 numbered the copies of a key by row hash and matched copy *n* with copy *n*, so one changed copy could move every copy after it: 2,000 rows sharing a NULL key with 2 real changes reported over a thousand changed rows (50,000 such rows: 36,563). Identical copies are now matched first; only the copies left over are paired. The same test now reports exactly 2 changed. New validation scenario `null_keys_changed`.
- **A total moving away from zero now fires `sum_change_pct_gt`.** A column whose total went from 0 to 5 had no percentage change, so the rule never matched. It now matches, with the reason "sum(col) 0 -> 5", and the plain-English explanation lists it under totals.
- **An overflowing exact total no longer loses the whole diff.** If a `DECIMAL(38)` total overflows, totals fall back to `DOUBLE` (or are skipped), the row counts and changes are still reported, and the diff notes it.
- **The rollback warning lists newer table changes that aren't data** (renamed columns, table properties, constraints): `RESTORE` undoes those too. Maintenance (OPTIMIZE, VACUUM, ANALYZE) is still ignored.
- **Clearer policy mistakes.** A verdict typo (`then: blok`) names the valid verdicts; verdicts are accepted in any case; `policy: strict` without `builtin:` says to write `builtin:strict`; a policy with no rules warns that every change will pass.
- **Behavior change: no-op pull requests to pii and certified-fed tables now pass.** The default rules `pii-table` and `certified-downstream` now have `any_change: true`, like `dashboard-downstream`: they fire on any added, removed or changed row, any schema change or new duplicate keys, but not when the candidate is identical to production (before, that got `needs_human` with nothing to review). A failed or missing diff still counts as a change, for every `any_change` rule. To require a review regardless, add a custom rule such as `{name: pii-review, when: {tag: pii}, then: needs_human}`. New validation scenario `pii_noop` (identical rebuild: pass; 1-row edit: needs_human). Found in a live test of 0.1.25.
- `preview_write` / `bricksentry preview` show one line when the clone or the statement fails ("The statement failed on the preview clone, so production was not touched: …") instead of the engine's full error. MCP tool errors keep only the first line.
- The MCP tools `whats_downstream` and `rollback_plan` report a mistyped or missing table as "Table … not found" instead of an empty downstream list (which read as "nothing is downstream") or advice to take a snapshot. Found in the pre-release check.
- A misspelled key under `backend:` in `bricksentry.yml` (say `path:` instead of `database:`) is rejected with the valid keys, instead of being ignored and connecting somewhere else. Found in the pre-release check.

## 0.1.25 (2026-11-16)

- **Validation you can reproduce.** `VALIDATION.md` records every live test on Databricks with its numbers, the results that weren't perfect and the bugs each test found. `bricksentry.validation.run_validation()` and the new notebook `examples/databricks/bricksentry_validation.py` run the same ten risky changes on your own workspace in a scratch schema and drop everything afterwards. A new issue form, "Validation report", collects results from other setups.
- Fix: a sampled diff (`sample_pct`) skipped the full-table check when the schema had also changed, so changed values in a retyped column outside the sample could go uncounted. The verdict still flagged the type change. The check now runs whenever the sample shows no row changes. Found by the new validation battery.
- The battery passed 10 of 10 on Databricks (111 s on a 2X-Small serverless warehouse), including the two scenarios that need Delta history. The certified-table scenario now keeps the column type, so its strict verdict comes from `certified-table-changed` alone (on Databricks, doubling a decimal widened its type).

## 0.1.24 (2026-11-16)

Small fixes from two adversarial live tests of 0.1.23 on Databricks, including the job task running inside a real Databricks job.

- The job task log no longer ends with IPython's "To exit: use 'exit', 'quit', or Ctrl-D." after a failing verdict (Databricks runs `spark_python_task` scripts inside IPython). The exit code is unchanged.
- `check-last-change` and the job task report a mistyped or missing table in one line ("Table main.hr.employes not found. Check the catalog, schema and table name…"), and a missing permission as "No permission to read …", instead of the engine's full error with the echoed SQL and unrelated hints. Other history errors keep only their first line. Found in a live test of 0.1.23.
- `bricksentry test-alert --help` said it exits 1 when no webhook is configured; it exits 2 (configuration error), which the help now says. Found in the live test of 0.1.23.
- README: "Validated on" covers the live run of 0.1.23.
- README: the default policy is lenient on changes to a certified table itself (a doubled total only warns); use `builtin:certified` or `builtin:finance` to require a human. From an adversarial live test of 0.1.23.

## 0.1.23 (2026-11-16)

From a review of accuracy, auditability and documentation:

- **Exact totals.** Sums of decimal and integer columns are added as `DECIMAL(38, x)` instead of `DOUBLE`, so totals on large tables don't drift by cents and big integer columns can't overflow. Floating-point columns are still summed as `DOUBLE`.
- **Duplicated keys are matched one to one.** When a key appears more than once (including many rows with a NULL key, which match each other), copies are numbered and copy *n* is matched with copy *n*. Before, every copy matched every other copy: 2,000 NULL-key rows on each side joined into 4,000,000 pairs, and a duplicated row counted as a second match instead of an added row. A bad MERGE that duplicates rows now shows them as added, and the diff notes that copies were paired. Tables without duplicate keys run exactly as before.
- **Audit trail on every assessment:** `created_at` (UTC), `bricksentry_version`, `policy_sha256` (a fingerprint of the rules behind the verdict) and `triggered_by` (`BRICKSENTRY_ACTOR`, or the GitHub actor in GitHub Actions). In the JSON and the pull-request report footer. Older saved assessments still load.
- README: permissions needed per feature, what a check costs, and the audit trail.
- Links to the agent docs no longer end in `).` where READMEs and notebooks are shown as plain text (some directories turned them into a broken link). Package description and keywords mention change impact analysis and deployment guardrails.

## 0.1.22 (2026-11-15)

Security hardening, following a review on the Canopii MCP Trust Index:

- **Outbound requests are checked.** Slack/Teams webhooks and the GitHub API must use `https://`, must not resolve to loopback, private, link-local or cloud-metadata addresses, and redirects are never followed. A webhook that fails the check is skipped with a one-line reason; the verdict is unchanged. Set `BRICKSENTRY_ALLOW_PRIVATE_URLS=1` for targets on a private network such as GitHub Enterprise Server.
- **Container image** for the MCP server: `deploy/container/Dockerfile` (non-root user, config mounted read-only). CI builds it on every push and checks that it lists the MCP tools.
- `SECURITY.md` explains the network behaviour, why the MCP server listens on `0.0.0.0` only on Databricks Apps, and how releases are published.
- `bricksentry preview` with no `keys` configured for the table now exits with code 2 (configuration error), as the CLI help and README document; 0.1.21 exited 1. Found in the live test of 0.1.21.

## 0.1.21 (2026-11-13)

- `bricksentry preview` printed a raw Python traceback when it refused a statement (DROP, TRUNCATE, ALTER, GRANT, several statements). It now prints the refusal and what to do instead, and exits with code 2. A missing `keys` setting is also reported as one clear line. Agents were not affected: the MCP tools already returned the refusal as an error message. Found in a live test on Databricks.
- The test suite passes from the source distribution: the two checks that read repo-only files (the issue form, the companion package) skip when those files aren't there.
- README: GitHub Action examples use `@v0.1.20`, and "Validated on" now covers the live runs up to 0.1.20.

## 0.1.20 (2026-11-13)

From a question on X: what happens to a valid write that lands after the bad change you want to undo?

- **"Newer data changes exist" warning.** `check-last-change` reads the table history again after the check. If data changes were committed after the checked version (because you passed `--version`, or a write landed while the check ran), it warns right above the `RESTORE` that restoring also undoes them, and lists them. The warning appears in the CLI, the job task log, the pull-request report, Slack and Teams alerts, and the JSON (`rollback_warning` on each table, `newer_changes` on the change). OPTIMIZE and VACUUM don't count.
- README: before acting on an older alert, run `check-last-change --version N` again to see what was written since.

## 0.1.19 (2026-11-12)

- `bricksentry demo` showed black boxes instead of colored verdict labels in macOS Terminal, which doesn't support 24-bit color. Terminals that don't set `COLORTERM=truecolor` now get the standard named colors; the others keep the website's colors.
- When the scratch schema's catalog doesn't exist, `check-last-change`, the job task and the demo task say so and how to fix it, instead of a raw `NO_SUCH_CATALOG` error.
- README: how to run the demo inside a Databricks or Jupyter notebook (`%pip install`, then `run_demo()`).
- The job template pins 0.1.19 by default.

Bundle template changes, already live because `bundle init` reads the template from GitHub:

- `tables` is optional: leave it empty to deploy only the demo job and see a block before choosing your own tables. The only input without a default is now `warehouse_id`. The demo question comes first.
- The template README documents non-interactive init (`--config-file`) for CI, scripts and AI agents.
- `scratch_schema` defaults to `<your default catalog>.bricksentry_scratch` instead of `main.bricksentry_scratch`. Workspaces without a `main` catalog had their first demo run fail with "catalog not found" instead of the intended BLOCK.

## 0.1.18 (2026-11-12)

See a block in your own workspace within minutes of `bundle init`.

- The job template asks whether to add a **demo job** (default yes). `databricks bundle run bricksentry_demo` creates a 20,000-row demo table in your scratch schema, runs a MERGE whose ON condition compares region case-sensitively (so 25 orders are inserted again as duplicates), then checks that change. The run ends red with BLOCK, the rules that fired and the `RESTORE` that undoes it, plus the Slack alert if you set one up. It writes only to `bricksentry_demo_*` tables.
- `python -m bricksentry.job_demo`: the task that makes the demo change.
- Slack is now presented as optional in the template prompt, and the success message lists the next commands.
- The template README no longer says the trigger is paused in the dev target: the job sets `pause_status: UNPAUSED` on its trigger, which development mode respects.

## 0.1.17 (2026-11-12)

Not published to PyPI; these changes shipped in 0.1.18.

- `bricksentry demo` now ends with a pipeline commit: a nightly MERGE with a wrong match condition lands, `check-last-change` finds it in the table history (skipping the OPTIMIZE after it), blocks it for 25 duplicate keys, prints the `RESTORE` and applies it. It replaces the old step 2, which only described a rollback because DuckDB has no table history; the demo now keeps versions itself. It still runs offline in about a second and ends with the one-command Databricks setup.
- The README opens with three steps, each on more real data: the 30-second demo on your laptop (`uvx --from "bricksentry[duckdb]" bricksentry demo`, nothing to install first), checking every change to your tables on Databricks with the bundle template, and stopping bad changes inside your pipeline job, in CI or for AI agents.
- New demo screenshot, generated from the real output by `scripts/render_demo_image.py`.

## 0.1.16 (2026-11-11)

From the live test of 0.1.15 on Databricks serverless:

- Fix: two checks of the same table at the same time (two jobs watching it, or a job and a notebook) used the same scratch clone names, so one check's cleanup could drop the other's clone mid-diff (`TABLE_OR_VIEW_NOT_FOUND`). Each check now uses its own clone names.
- The job template's task also sets `disable_auto_optimization: true`. On serverless, auto-optimization retries failed tasks even with `max_retries: 0`, so a `block` was still run twice.
- The job template now pins the bricksentry version (new `bricksentry_version` prompt, default the current release). Correction to the 0.1.15 release notes: a job deployed with `>=0.1.14` does **not** pick up new releases by itself, because serverless resolves a job's dependencies once and caches them. To upgrade, change the version in the job's YAML and redeploy; the generated README says so.

## 0.1.15 (2026-11-11)

From the first live test of the 0.1.14 job template on Databricks serverless (deployed with `databricks bundle deploy`, started by the table update trigger and by hand):

- Fix: every run of the job task was marked failed, even "pass" and "nothing to check", because Databricks treats any `SystemExit` from a Python script task as an error, including exit code 0. `python -m bricksentry.job` now only exits when the task should fail (verdict at or above `--fail-on`, or an error).
- The bundle template now asks for key columns (`keys`, e.g. `main.hr.employees=employee_id`), for tables without a `PRIMARY KEY`. Before, those runs failed with "No key columns" until `--key` was added by hand. The job task takes several at once with `--keys "t1=a,b; t2=c"`.
- The template's task sets `max_retries: 0`, so a `block` verdict fails the run once instead of being retried.
- Fix: the source distribution on PyPI had only some of the bundle template's files (and the Databricks App kit was missing). It now includes `templates/` and `deploy/` in full.

## 0.1.14 (2026-11-11)

Zero-friction adoption: check every pipeline run without changing the pipeline.

- **`bricksentry check-last-change <table>`** checks a change that already landed, from the table's Delta history. It finds the newest data change (WRITE, MERGE, UPDATE, DELETE, COPY INTO, ...; OPTIMIZE and VACUUM are skipped), compares the version before with the version after (two shallow clones in `sandbox_schema`, dropped afterwards), runs lineage and policy, sends the alert, and prints the `RESTORE` that undoes it. `--version N` checks a specific version; `--since TIME` checks everything after that time as one change, e.g. all a job run wrote. Keys come from config, `--key`, or the table's `PRIMARY KEY`. Python: `Sentry.check_change(table)`.
- **Asset Bundle template** in `templates/job-check`: `databricks bundle init https://github.com/bricksentry/bricksentry --template-dir templates/job-check` creates a serverless job with a table update trigger that checks every change to up to 10 tables, alerts on Slack (webhook read from a secret scope) and fails the run at the verdict you choose. Its README shows how to add the check as a task inside an existing job so a `block` stops the downstream tasks.
- **`python -m bricksentry.job`**: the job-task entry point used by the template. Takes the table list the trigger provides, a Slack or Teams webhook from a secret scope, and a link back to the run for the alert.
- Fix: in `bricksentry.yml`, `notify: {on: block}` was ignored, because YAML reads an unquoted `on` key as `true`. It is now read correctly (quoting it was the workaround).

## 0.1.13 (2026-11-11)

From the first live test of column lineage on Databricks (the 0.1.12 column features were verified against real `system.access.column_lineage` and column tags):

- Fix: column-level results listed columns of tables that had since been dropped, because lineage history keeps them. They are now left out, the same way the table-level blast radius does it. When existence can't be checked (no access to `information_schema`), they are kept, so missing privileges never hide anything.

## 0.1.12 (2026-11-11)

- **Column-level signals.** After the diff, bricksentry knows which columns a change touched (changed values, new NULLs, dropped or retyped). It reads their Unity Catalog tags from `information_schema.column_tags`, and follows `system.access.column_lineage` from those columns only, up to `lineage.column_depth` hops (default 2), to the downstream columns they feed. Assessments, summaries and the pull-request report show the changed columns, their tags and the column impact.
- New policy conditions: `changed_column_tag` (e.g. `pii`), `downstream_column_tag` (e.g. `certified`) and `changed_column` (glob). The default policy now asks a human when a column tagged `pii` changes (`pii-column-changed`); `strict`, `agent-safe` and `certified` also flag changes that feed a certified column (`certified-column-feed`), and `pii` flags changes that feed pii columns.
- `whats_downstream` takes an optional `columns` list, so an agent can see before editing which downstream columns a column feeds and how they are tagged.
- Static lineage (`type: static`) supports `column_edges` and `column_tags`; the README now shows a full static lineage example.
- `python -m bricksentry` runs the CLI, for environments where the console command isn't on the PATH.
- If column tags or column lineage can't be read, the check still runs and the summary says what was unavailable.

## 0.1.11 (2026-11-11)

> **Published by hand, without provenance.** GitHub Actions stopped starting jobs in this repository on 2026-11-11 (from about 20:20 UTC), so the release workflow could not run. `bricksentry` 0.1.11 was built from commit `b3d9c32` and uploaded manually with `twine`. That is why PyPI shows "loss of provenance" for this release: attestations are only created by the automated workflow. The 29 files inside the published wheel were compared with an independent build of the same commit and are identical. `bricksentry-mcp` was not published for 0.1.11. The next release goes through the normal workflow again, with provenance.
>
> SHA-256 of the published files:
> - `bricksentry-0.1.11-py3-none-any.whl`: `67f914626c71784d473693c8bbe72665b4de9a48c1265dbb1d1d0afe65cb76f1`
> - `bricksentry-0.1.11.tar.gz`: `6a894e20157734061850be33c1ca6af9dea160ba9f859babcc207939bc1c6913`
>
> Check a download with `shasum -a 256 <file>` (macOS) or `sha256sum <file>` (Linux).

From a full live test of 0.1.9 on Databricks serverless:

- Fix: when the Databricks SDK could not find credentials, the CLI showed the SDK's raw error. Run as a subprocess of a notebook it failed with a cryptic `parent_header` error. It now says it could not sign in to Databricks, lists the ways to provide credentials, and suggests the Python API inside notebooks.
- The `lineage.type` false warning that test also found was already fixed in 0.1.10.

## 0.1.10 (2026-11-11)

- **Run the MCP server as a Databricks App.** New kit in `deploy/databricks-app`: `app.yaml`, an Asset Bundle with the SQL warehouse resource, a pinned `requirements.txt`, a starter `bricksentry.yml` and the Unity Catalog grants for the app's service principal. Deploy with `databricks bundle deploy` and `databricks bundle run`; agents connect to `https://<app-url>/mcp`.
- `bricksentry mcp --transport streamable-http` now listens on `0.0.0.0:$DATABRICKS_APP_PORT` on Databricks Apps, and takes `--host` / `--port` (or `BRICKSENTRY_HOST` / `BRICKSENTRY_PORT`) elsewhere. It runs stateless, so it works behind a load balancer.
- New `--read-only` (or `BRICKSENTRY_READ_ONLY=1`) leaves out `preview_write`, so a shared server never writes, not even to a sandbox clone.
- Fix: with mcp 1.x, the HTTP server rejected requests that came through a proxy (HTTP 421) because localhost-only host checking stayed on. It now applies only when listening on localhost, as in mcp 2.
- Fix: the config typo warnings added in 0.1.8 flagged valid lineage settings such as `lineage.type`, `exclude` and `exclude_dropped`. All lineage keys bricksentry reads are now recognised, and a test keeps the list in sync with the code.

## 0.1.9 (2026-11-11)

- New notebook: **what did my last pipeline run do?** Point it at a Delta table; it finds the latest data change in the table's history, compares it with the version before using two shallow clones, and shows the verdict, rules, blast radius and the `RESTORE` command. Read-only on your table. Import from `examples/databricks/bricksentry_check_my_table.py`.
- New issue form, "What bricksentry found", for sharing what a check caught, missed or got wrong. The notebook prefills it without table or column names.
- Fix: when the lineage lookup failed (for example no `SELECT` on `system.access.table_lineage`), the verdict said "diff could not run" and was raised to `needs_human`, although the diff had run. Now it adds a `lineage-unavailable` hit with a one-line reason and the summary says the blast radius is unknown. It is a `warn` in the default and finance policies and `needs_human` in strict, agent-safe, pii and certified. New policy condition: `lineage_error`.

## 0.1.8 (2026-11-11)

From the first real Slack alert sent from a Databricks workspace:

- Totals checks skip columns where a total means nothing. `numeric-total-moved` and diff summaries now ignore keys and columns that look like IDs, codes, years and other date parts, coordinates, ratings, scores or rates, so a real move in `sum(bed_count)` is no longer buried under `sum(established_year)`. Choose exactly with `measures: [...]` per table, or `measures: all` for the old behaviour. Rules that name a column still check it.
- Slack alerts can @-mention reviewers: map owners to Slack member or group ids under `notify.mentions`.
- Alerts link back to the run: the Databricks job run when the check runs in a job (new), the PR or Actions run in GitHub, or any URL in `BRICKSENTRY_RUN_URL` / `notify.run_url`.
- New `bricksentry test-alert` sends a clearly labelled sample alert to check the webhook setup (`--verdict`, `--owner`). Exits 1 if delivery fails.
- More robust delivery: one retry when Slack or Teams answers 429 or 5xx or the connection fails; clear messages for revoked webhooks (404/410); the webhook URL never appears in an error; Slack text is escaped so table names or values can't break or inject formatting; long reasons are clipped. Teams cards use plain text runs, so names like `my_table_name` show exactly. Bad `notify.on` or `mentions` values give a clear error.
- Config typos are reported. Unknown keys in bricksentry.yml (top level, `tables`, `notify`, `lineage`) print a warning with the closest valid key; also warns about tables without keys, short table names on Databricks, and webhook URLs written into the file.
- `bricksentry-mcp --help` shows `Usage: bricksentry-mcp [OPTIONS]`, and the MCP server reports the bricksentry version to clients (the version used to be empty).

## 0.1.7 (2026-11-11)

- New companion package `bricksentry-mcp`: `uvx bricksentry-mcp --config /full/path/bricksentry.yml` starts the MCP server with everything it needs. Before, `uvx bricksentry mcp` installed the package without its MCP extra and failed, and that is what MCP Registry clients ran. The registry listing now points at `bricksentry-mcp`.
- Setup docs for Claude Code, the Claude desktop app and Cursor now use full config paths, which clients need because they start the server from their own folder.
- `run_demo()` called from Python without DuckDB now raises one clear ImportError with the install command, instead of a CLI error with a traceback (reported in a Databricks notebook test).
- New `agent-safe` policy template for changes written by AI agents.

## 0.1.6 (2026-11-11)

- Slack and Teams alerts. Set `notify:` in bricksentry.yml (or `BRICKSENTRY_SLACK_WEBHOOK` / `BRICKSENTRY_TEAMS_WEBHOOK`) and `assess` / `preview` post the verdict, the rules that fired, the reviewers and a PR link when the verdict reaches `notify.on` (default `needs_human`). `--no-notify` turns it off; `Sentry.notify()` does it from Python; the GitHub Action takes `slack-webhook`, `teams-webhook` and `notify-on`. A failed webhook never changes the verdict.
- Policy templates: `default`, `strict`, `pii`, `certified` and `finance`. Use `policy: builtin:<name>`, `bricksentry init --policy <name>`, or list them with `bricksentry policies`.
- When `preview_write` refuses DROP, TRUNCATE, ALTER, GRANT, REVOKE, VACUUM or RESTORE, the error now says what to do instead.
- Listed in the official MCP Registry as `io.github.bricksentry/bricksentry` (published automatically on each release).
- A complete copy-paste GitHub Actions workflow in the README.

## 0.1.5 (2026-11-10)

- Clearer MCP tool definitions for agents. Each tool now says when to use it versus its sibling tools and what it returns, and every parameter has a description in the tool schema (for example the `candidates` map format for `assess_change`). No behavior changes.

## 0.1.4 (2026-11-10)

From a second end-to-end run on Databricks serverless against a 2-million-row table:

- Fix: a sampled diff (`sample_pct`) could report "no change" when the change sat outside the sample, for example one deleted row in 2 million at a 10% sample. A full-table checksum now guards every sampled diff: if the sample looks identical but the tables differ, the diff re-runs on all rows and says so in the summary (`sample_note`). Identical tables stay sampled and cheap. Turn it off with `sample_guard: false`.
- Fix: `explain_diff` and `safe_to_ship` returned "unknown assessment id" when called from a different `Sentry` instance or process. Assessments are now saved as JSON (default `~/.bricksentry/assessments`, or `assessment_store:` in bricksentry.yml, or env `BRICKSENTRY_STORE`) and loaded by id. Set `assessment_store: false` to keep them in memory only.

## 0.1.3 (2026-11-10)

- Blast radius no longer lists bricksentry's own `preview_write` clones, or tables that Unity Catalog lineage remembers but that no longer exist (when `information_schema` can confirm it). Before, every preview added a stale downstream entry. New lineage settings: `exclude` (name patterns, default `["*__preview_*"]`) and `exclude_dropped` (default true).
- Databricks quickstart notebook (`examples/databricks/bricksentry_quickstart.py`, plus an `.ipynb` copy) that runs the full loop on a demo table in your workspace.

## 0.1.2 (2026-11-10)

- Fix: rows whose key is NULL are now matched null-safely. Before, each such row was counted as both added and removed (found on a real Databricks table with a NULL `state`).
- New `null_keys` policy condition and default `null-keys` rule (warn) when a change introduces rows with a NULL key; summaries mention NULL keys.

## 0.1.1 (2026-11-10)

- New `bricksentry demo` command: the full agent safety loop on a local 20,000-row example in about 30 seconds (`pip install "bricksentry[duckdb]"`). `--report FILE` also writes the pull-request comment.
- Fix: the "Review requested from" line in PR comments no longer runs into the line above it.
- Project links (website, docs, source, issues, changelog) in package metadata.
- CI on Python 3.10 to 3.13, and release automation through PyPI Trusted Publishing.
- CONTRIBUTING, SECURITY and issue templates.

## 0.1.0 (2026-11-10)

- Key-based data diff with SQL pushdown: schema changes, added/removed/changed rows, per-column changes, nulls, numeric totals, duplicate keys, samples, segment attribution, deterministic hash sampling.
- Downstream impact from Unity Catalog lineage system tables (tables, jobs, notebooks, pipelines, dashboards, queries) with owners and tags, plus static lineage for local work.
- Policy-as-code verdicts: pass / warn / needs_human / block.
- `preview_write`: run one write against a disposable shallow clone, with SQL guards.
- Rollback plans from Delta history.
- CLI (`diff`, `impact`, `assess`, `preview`, `rollback`, `mcp`, `init`), markdown PR report, GitHub PR comment, composite GitHub Action.
- MCP server with six agent tools; the same tools as plain Python functions.
- Backends: Databricks SQL warehouse (Statement Execution API) and DuckDB.
