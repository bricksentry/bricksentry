# bricksentry safe write (skill)

This plugin adds one Agent Skill, `bricksentry-safe-write`. It teaches your coding agent to check every write to an existing Databricks table with [bricksentry](https://github.com/bricksentry/bricksentry) before the write runs. The agent previews the statement on a disposable shallow clone, reads the data diff (rows added, removed and changed), checks what reads the table in Unity Catalog lineage, and follows the policy verdict exactly: `pass`, `warn`, `needs_human` or `block`. It also teaches the agent how to choose the right key, what to do when bricksentry returns an error, and to keep the rollback SQL.

## What you need

The skill gives your agent instructions only. bricksentry itself has to be reachable in one of these ways:

- **The bricksentry plugin**, from the bricksentry repository, which bundles bricksentry's MCP server with this same skill. Its setup is in the [bricksentry docs](https://bricksentry.org/docs/agents).
- **The bricksentry CLI.** Your agent can run it with [uv](https://docs.astral.sh/uv/): `uvx --from "bricksentry[databricks]==0.1.58.dev2" bricksentry preview ...`.
- **Python in a Databricks notebook**, for Genie Code: `%pip install "bricksentry[databricks]==0.1.58.dev2"`.

You also need a Databricks sign-in (a `~/.databrickscfg` profile or `DATABRICKS_*` environment variables) and a `bricksentry.yml` in your project with your SQL warehouse, a scratch schema for clones, and the key columns of your tables. Create a starter with `uvx --from "bricksentry[databricks]==0.1.58.dev2" bricksentry init --policy agent-safe`. The [setup reference](skills/bricksentry-safe-write/references/setup.md) covers each option.

## What it runs and connects to

The plugin itself runs nothing: it contains a skill and its reference page, with no hooks, commands, scripts or MCP servers. When your agent follows the skill, it calls bricksentry through whichever way you set up above. bricksentry connects only to your own Databricks workspace (and to Slack or Teams webhooks if you configure alerts). It creates disposable clones in your scratch schema and never writes to the table being checked. bricksentry itself is downloaded from PyPI by `uvx` or `pip` when you install or first run it, not by this plugin. Every install and run command here is pinned to the release this plugin version was reviewed with (0.1.58.dev2).

## Make the check mandatory

The skill loads when a request matches its description, which isn't a guarantee. To make it a rule, add this line to your project's `CLAUDE.md`:

> Before any INSERT, MERGE, UPDATE or DELETE on an existing table, use the bricksentry-safe-write skill.

## More

- Docs: https://bricksentry.org/docs/agents
- Source, issues and changelog: https://github.com/bricksentry/bricksentry
- License: Apache-2.0
