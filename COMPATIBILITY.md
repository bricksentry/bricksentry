# Compatibility promise for 1.x

> **Draft.** This takes effect with bricksentry 1.0. Until then, the beta rules in the README's
> [Project status](README.md#project-status-public-beta) section apply.

From 1.0, bricksentry follows [Semantic Versioning](https://semver.org/). Within 1.x, an upgrade
should never break a pipeline, a CI job, an agent setup or a saved file that worked on an earlier
1.x release. Anything that would break one waits for 2.0.

## What stays stable in 1.x

### Verdicts

The four verdicts and their order: `pass` < `warn` < `needs_human` < `block`. A verdict's meaning
doesn't change: `pass` and `warn` are safe to ship, `needs_human` asks a person, and `block` stops
the change.

### Command line

These commands and their flags keep working with the same meaning:

| Command | Flags |
|---|---|
| `assess` | `--table/-t`, `--from-git`, `--candidate`, `--pr`, `--format`, `--output/-o`, `--comment`, `--notify/--no-notify`, `--fail-on`, `--config/-c` |
| `preview TARGET` | `--sql`, `--file`, `--key/-k`, `--expect-added`, `--expect-removed`, `--expect-changed`, `--format`, `--notify/--no-notify`, `--fail-on`, `--config/-c` |
| `check-last-change TABLE` | `--key/-k`, `--version`, `--since`, `--sample-pct`, `--allow-no-change`, `--format`, `--output/-o`, `--notify/--no-notify`, `--fail-on`, `--config/-c` |
| `diff BASE CANDIDATE` | `--key/-k`, `--sample-pct`, `--format`, `--config/-c` |
| `impact TABLE` | `--depth`, `--format`, `--config/-c` |
| `rollback TABLE` | `--config/-c` |
| `mcp` | `--transport`, `--host`, `--port`, `--read-only`, `--insecure-no-auth`, `--config/-c` |
| `hook pre-tool-use` | |
| `init` | `--force`, `--policy` |
| `policies [NAME]` | |
| `cleanup` | `--scratch-schema`, `--older-than-hours`, `--yes/-y`, `--config/-c` |
| `test-alert` | `--verdict`, `--owner`, `--config/-c` |
| `demo` | `--report` |

**Exit codes** stay the same:

| Code | Meaning |
|---|---|
| `0` | Ran, and the verdict is below `--fail-on` |
| `1` | Ran, and the verdict is at or above `--fail-on` (default `block`); for `test-alert`, an alert wasn't sent |
| `2` | Couldn't run or couldn't check (bad input, a failed query, or `check-last-change` found no new change without `--allow-no-change`) |

New commands and flags may be added in minor releases.

### Configuration (`bricksentry.yml`)

Every key below keeps its name and meaning. A file that loads in 1.0 loads in every 1.x release.

- **Top level:** `backend`, `sandbox_schema`, `candidate_pattern`, `sample_pct`, `sample_guard`,
  `assessment_store`, `max_samples`, `lineage`, `tables`, `policy`, `notify`, `agent_tables`,
  `float_tolerance`, `hook`, `expect_mismatch`, `removal_budget`
- **Under `tables:`:** `keys`, `key`, `segment_by`, `paths`, `candidate`, `measures`,
  `removal_budget`, `near_duplicate_keys`, `history`
- **`removal_budget`:** `window_hours`, `max_pct`, `verdict`
- **`notify`:** `on`, `slack_webhook`, `teams_webhook`, `mentions`, `run_url`
- **`hook`:** `enabled`, `max_age_minutes`, `check_version`, `check_identity`, `check_sources`, `check_governance`, `sql_tools`, `skip_tools`
- **`lineage`:** `type`, `depth`, `lookback_days`, `lineage_table`, `tables_table`, `tags_table`,
  `max_nodes`, `exclude`, `exclude_dropped`, `edges`, `owners`, `tags`, `column_depth`,
  `column_lineage_table`, `column_tags_table`, `column_edges`, `column_tags`

**Environment variables:** `BRICKSENTRY_CONFIG`, `BRICKSENTRY_REQUIRE_CONFIG`, `BRICKSENTRY_STORE`,
`BRICKSENTRY_LEDGER`, `BRICKSENTRY_ACTOR`, `BRICKSENTRY_PR`, `BRICKSENTRY_RUN_URL`,
`BRICKSENTRY_NOTIFY_ON`, `BRICKSENTRY_SLACK_WEBHOOK`, `BRICKSENTRY_TEAMS_WEBHOOK`,
`BRICKSENTRY_MCP_TOKEN`, `BRICKSENTRY_HOST`, `BRICKSENTRY_PORT`, `BRICKSENTRY_READ_ONLY`,
`BRICKSENTRY_TOOL_TIMEOUT`, `BRICKSENTRY_ALLOWED_HOSTS`, `BRICKSENTRY_ALLOW_PRIVATE_URLS`, and the
standard `DATABRICKS_*` variables.

New keys may be added in minor releases. An unknown key keeps producing a warning, not an error.

### Policies

- **The policy file format:** `default`, `notify_owners_on`, and `rules`, each rule with `name`,
  `when` and `then`. Every `when` condition that exists in 1.0 keeps its meaning.
- **Built-in policy names:** `builtin:default`, `strict`, `agent-safe`, `pii`, `certified`,
  `finance`.
- **Rule names.** A rule name that appears in output (`rule_hits[].rule`) is never renamed or reused
  for something else, because people match on it in CI and alerts. Rule names in 1.0:
  `certified-column-feed`, `certified-downstream`, `certified-schema-change`,
  `certified-table-changed`, `changed-during-check`, `columns-not-compared`,
  `dashboard-downstream`, `diff-failed`, `dropped-column`, `duplicate-keys`,
  `intermediate-versions`, `intermediate-versions-unchecked`, `key-column-duplicates`,
  `key-column-removed`, `lineage-unavailable`, `many-rows-changed`, `near-duplicate-keys`,
  `new-nulls`, `null-keys`, `nulls-appeared`, `numeric-total-moved`, `offsetting-change`, `pii-column-changed`,
  `pii-column-feed`, `pii-downstream`, `pii-new-column`, `pii-table`, `pii-table-changed`,
  `removal-budget`, `row-count-drop`, `row-filter`, `row-loss`, `tags-unavailable`, `test-alert`, `type-change`,
  `unexpected-row-count`, `wide-blast-radius`.
  `pii-table` (in `builtin:default`) and `pii-table-changed` (in `pii` and `certified`) fire on the
  same condition, a change to a table tagged `pii`; both names stay.

### Python API

Everything in `bricksentry.__all__` (`Bricksentry`, `Sentry`, `Config`, `TableSpec`, `Assessment`,
`ImpactNode`, `TableDiff`, `Verdict`) and these `Bricksentry` methods, with their current parameter
names: `assess`, `check_change`, `diff`, `downstream`, `get_assessment`, `get_diff`, `notify`,
`preview_freshness`, `preview_write`, `rollback_plan`, `was_previewed`. New optional parameters may
be added at the end.

### Agent tools and MCP

The six tools and their parameters: `whats_downstream(table, depth, columns)`,
`assess_change(tables, candidates, pr)`, `preview_write(sql, target, keys, expect)`,
`explain_diff(assessment_id, table)`, `safe_to_ship(assessment_id)`, `rollback_plan(table)`.
Tool descriptions may be reworded.

### JSON output and saved assessments

Fields in `--format json` output and in saved assessments are never removed or renamed in 1.x;
new fields may be added, so read them by name. Saved assessments and ledgers written by any 1.x
release load in every later 1.x release.

### GitHub Action

Inputs `config`, `base-ref`, `tables`, `fail-on`, `comment`, `slack-webhook`, `teams-webhook`,
`notify-on`, `version`, and output `verdict`.

## What may change in a minor release

- **Stricter checks.** A new rule, or a built-in policy that now asks a human where it used to
  pass. Safety can get stricter in a minor release, marked **Behavior change** in the
  [changelog](CHANGELOG.md), so you can pin a version if you need the old result. A check is never
  made looser (a `needs_human` becoming `pass`) without a major release, except to fix a false
  alarm that is a clear bug.
- **Wording.** Reasons, summaries, markdown reports, PR comments, alert text and CLI messages.
  Don't match on them; match on verdicts and rule names.
- **Speed and SQL.** The queries bricksentry runs, how many, and how long they take.
- **Anything not listed above**, including modules and names starting with `_`, and the experimental
  `bricksentry.integrations` modules (Omnigent).

## Security fixes

A fix for a security problem can change behavior in a patch release when that is the only safe
option. It always fails closed (asks a human or refuses), never open, and the changelog says so.

## Deprecation

Nothing listed above is removed in 1.x. When something is replaced, the old name keeps working
and prints a warning for at least one minor release before 2.0 removes it. `Sentry` stays as an
alias of `Bricksentry` for all of 1.x.

## Python and Databricks support

Each 1.x release lists the Python versions and Databricks SDK range it supports in
`pyproject.toml`. A Python version is dropped only in a minor release, after it reaches end of life,
with a changelog note.
