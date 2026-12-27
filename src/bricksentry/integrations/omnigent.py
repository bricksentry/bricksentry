"""bricksentry as an Omnigent policy (experimental): an agent must preview a SQL write first.

Omnigent (https://github.com/omnigent-ai/omnigent) runs a policy before each tool call. This
module turns the Claude Code hook's decision (:func:`bricksentry.hook.decide`) into an Omnigent
policy response, so the same rules apply to every agent Omnigent runs:

- a write with no matching preview, a preview that blocked, or a preview that no longer holds
  (the table changed, or a table it reads did): ``DENY``;
- a preview that needs a human, or a call bricksentry can't check: ``ASK``;
- anything else, a write whose preview passed included: no opinion (``None``). Omnigent treats
  that like ``ALLOW``, but it never overrides another policy's ``ASK`` or ``DENY``.

An error inside the policy is ``ASK``, never a silent allow. Like the hook, this guards against an
agent that drifts, not one set on getting around it: SQL sent through a tool bricksentry doesn't
recognize, or run from a script the agent wrote, isn't seen.

Agent YAML::

    policies:
      bricksentry_safe_writes:
        type: function
        handler: bricksentry.integrations.omnigent.safe_writes
        factory_params:
          project_dir: /path/to/project   # where bricksentry.yml is

Omnigent evaluates tool-call policies where the agent runs (the runner) and again on its server
when a policy asks, so bricksentry, ``bricksentry.yml``, the preview ledger and the Databricks
sign-in must be available to both. Nothing here imports Omnigent.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

# Omnigent's shell tools (omnigent/policies/builtins/_shell.py SHELL_TOOLS), the command in
# arguments["command"]. Copied, not imported, so bricksentry doesn't depend on Omnigent.
SHELL_TOOLS = frozenset({
    "sys_os_shell", "Bash", "bash", "Shell", "terminal", "developer__shell", "shell",
})
# File tools whose arguments are {path, content} or {path, edits: [{oldText, newText}]}:
# Omnigent's own and pi's. Claude Code's Write/Edit/MultiEdit/NotebookEdit pass through as is.
_PATH_WRITE = frozenset({"sys_os_write", "write"})
_PATH_EDIT = frozenset({"sys_os_edit", "edit"})
_RESULT = {"ask": "ASK", "deny": "DENY"}


def to_hook_event(name: str, arguments: dict[str, Any], project_dir: str | None) -> dict[str, Any]:
    """An Omnigent tool call as the Claude Code hook event that :func:`bricksentry.hook.decide` reads."""
    args = arguments if isinstance(arguments, dict) else {}
    if name in SHELL_TOOLS:
        tool, ti = "Bash", {"command": str(args.get("command") or "")}
    elif name in _PATH_WRITE:
        tool, ti = "Write", {"file_path": args.get("path"), "content": args.get("content")}
    elif name in _PATH_EDIT:
        edits = [e for e in (args.get("edits") or []) if isinstance(e, dict)]
        tool, ti = "MultiEdit", {
            "file_path": args.get("path"),
            "edits": [{"old_string": e.get("oldText"), "new_string": e.get("newText")} for e in edits],
        }
    elif "__" in name and not name.startswith("mcp__"):
        tool, ti = "mcp__" + name, args  # Omnigent may name an MCP tool server__tool
    else:
        tool, ti = name, args
    return {"tool_name": tool, "tool_input": ti, "cwd": project_dir}


def safe_writes(project_dir: str | None = None, time_limit_s: float = 45.0,
                _decide: Callable[..., Any] | None = None) -> Callable[[dict[str, Any]], dict[str, Any] | None]:
    """The Omnigent policy factory. ``project_dir`` is the folder with ``bricksentry.yml`` (Omnigent's
    event has no working directory); ``time_limit_s`` bounds the Databricks calls, as in the hook."""

    def evaluate(event: dict[str, Any]) -> dict[str, Any] | None:
        try:
            if not isinstance(event, dict) or event.get("type") != "tool_call":
                return None
            data = event.get("data") or {}
            name = str(data.get("name") or event.get("target") or "")
            if not name:
                return None
            decide = _decide
            if decide is None:
                from bricksentry.hook import decide
            d = decide(to_hook_event(name, data.get("arguments") or {}, project_dir), time_limit_s=time_limit_s)
            result = _RESULT.get(getattr(d, "kind", None))
            return {"result": result, "reason": d.reason} if result else None
        except Exception as e:  # never let a bug here allow a write
            return {"result": "ASK",
                    "reason": f"bricksentry: the policy couldn't check this call ({type(e).__name__}: {str(e)[:200]})."}

    return evaluate


POLICY_REGISTRY = [
    {
        "handler": "bricksentry.integrations.omnigent.safe_writes",
        "kind": "factory",
        "name": "bricksentry: preview SQL writes",
        "description": "A SQL write to a Databricks table runs only after bricksentry previewed that exact "
                       "statement and the verdict still holds: no preview or a block is denied, needs_human "
                       "asks. Experimental.",
        "params_schema": {
            "type": "object",
            "properties": {
                "project_dir": {
                    "type": "string",
                    "description": "Folder with bricksentry.yml, on the machine where the agent runs",
                },
                "time_limit_s": {
                    "type": "number",
                    "description": "Seconds allowed for Databricks calls (default 45)",
                },
            },
            "required": ["project_dir"],
        },
    }
]
