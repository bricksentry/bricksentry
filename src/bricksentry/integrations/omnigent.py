"""bricksentry as an Omnigent policy (experimental): an agent must preview a SQL write first.

Omnigent (https://github.com/omnigent-ai/omnigent) runs a policy before each tool call. This
module turns the Claude Code hook's decision (:func:`bricksentry.hook.decide`) into an Omnigent
policy response, so the same rules apply to every agent Omnigent runs:

- a write with no matching preview, a preview that blocked, or a preview that no longer holds
  (the table changed, or a table it reads did): ``DENY``;
- a preview that needs a human, or a call bricksentry can't check: ``DENY`` by default, or ``ASK``
  with ``on_ask: ask`` (Omnigent can approve an ``ASK`` without a person, so only use it where a
  person answers every approval);
- anything else, a write whose preview passed included: no opinion (``None``). Omnigent treats
  that like ``ALLOW``, but it never overrides another policy's ``ASK`` or ``DENY``.

An error inside the policy is treated the same way (``DENY``, or ``ASK`` with ``on_ask: ask``), never a
silent allow. Like the hook, this guards against an
agent that drifts, not one set on getting around it: SQL run from a script the agent wrote isn't
seen. A SQL write through an MCP tool bricksentry doesn't recognize is denied (or asked, with
``on_ask: ask``) until the tool is named in ``hook.sql_tools`` or ``hook.skip_tools``.

The policy refuses to load when ``project_dir`` has no ``bricksentry.yml``, and denies SQL writes
if the file goes missing later.

Agent YAML::

    policies:
      bricksentry_safe_writes:
        type: function
        handler: bricksentry.integrations.omnigent.safe_writes
        factory_params:
          project_dir: /path/to/project   # where bricksentry.yml is
          # on_ask: ask   # only if a person answers every approval

Omnigent evaluates tool-call policies where the agent runs (the runner) and again on its server
when a policy asks, so bricksentry, ``bricksentry.yml``, the preview ledger and the Databricks
sign-in must be available to both. Nothing here imports Omnigent.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

# Omnigent's shell tools (omnigent/policies/builtins/_shell.py SHELL_TOOLS), the command in
# arguments["command"]. Copied, not imported, so bricksentry doesn't depend on Omnigent; a test
# fails when the two lists differ.
SHELL_TOOLS = frozenset({
    "sys_os_shell", "sys_watch_set", "mcp__omnigent__sys_watch_set",
    "Bash", "bash", "Shell", "terminal", "developer__shell", "shell",
})
# Claude Code's file tools: passed to the hook as they are.
_NATIVE_WRITE = frozenset({"Write", "Edit", "MultiEdit", "NotebookEdit"})
# Every other tool that writes a file: Omnigent's own (sys_os_*), pi's and opencode's
# (write, edit), the ACP write goose and qwen delegate (write_text_file), Codex's apply_patch,
# Hermes' write_file and Goose's developer extension. Their arguments differ by agent, so every
# usual path key and body key is read.
FILE_WRITE_TOOLS = _NATIVE_WRITE | frozenset({
    "sys_os_write", "sys_os_edit", "write", "edit", "write_text_file", "apply_patch",
    "write_file", "developer__write", "developer__edit", "developer__text_editor",
})
# Shells outside Omnigent's list: Claude Code's PowerShell and Monitor, and pwsh by its own name.
_OTHER_SHELLS = frozenset({"PowerShell", "powershell", "pwsh", "Monitor"})
_TERMINAL_SEND = "sys_terminal_send"
_TERMINAL_LAUNCH = "sys_terminal_launch"
# Omnigent's own tools can arrive under their MCP names (mcp__omnigent__sys_os_shell); its builtin
# policies strip the prefix before matching (omnigent/policies/builtins/containment.py).
_OMNIGENT_PREFIXES = ("mcp__omnigent__", "omnigent__")


def canonical_name(name: str) -> str:
    """The tool name with an Omnigent MCP prefix removed, so both forms are checked the same way."""
    for prefix in _OMNIGENT_PREFIXES:
        if name.startswith(prefix) and len(name) > len(prefix):
            return name[len(prefix):]
    return name
_RUN_CODE = frozenset({"execute_code"})  # Hermes
_PATH_KEYS = ("path", "file_path", "filePath", "notebook_path", "target_file")
_BODY_KEYS = ("content", "file_text", "text", "new_str", "newText", "new_string", "newString", "new_source")
_PATCH_KEYS = ("command", "patch", "input")
_PATCH_HEADERS = ("*** Add File: ", "*** Update File: ", "*** Delete File: ", "*** Move to: ")
_RESULT = {"ask": "ASK", "deny": "DENY"}
_ORDER = {None: 0, "context": 1, "ask": 2, "deny": 3}


class _Ask:
    kind = "ask"

    def __init__(self, reason: str):
        self.reason = reason


def _patch_text(args: Any) -> str:
    if isinstance(args, str):
        return args
    if not isinstance(args, dict):
        return ""
    parts = []
    for key in _PATCH_KEYS:
        v = args.get(key)
        if isinstance(v, list):
            v = "\n".join(x for x in v if isinstance(x, str))
        if isinstance(v, str):
            parts.append(v)
    return "\n".join(parts)


def _patch_files(args: Any) -> tuple[list[str], str]:
    """Every file an apply_patch call names (Add, Update, Delete, Move to, or a ``changes`` entry),
    and the text of its added lines. Header lines are read wherever they are, even inside a hunk:
    naming one too many files only means one more check."""
    text = _patch_text(args)
    files, added = [], []
    for line in text.split("\n"):
        stripped = line.strip()
        for h in _PATCH_HEADERS:
            if stripped.startswith(h) and stripped[len(h):].strip():
                files.append(stripped[len(h):].strip())
        if line.startswith("+"):
            added.append(line[1:])
    changes = args.get("changes") if isinstance(args, dict) else None
    if isinstance(changes, dict):
        files += [k for k in changes if isinstance(k, str) and k]
        changes = list(changes.values())
    if isinstance(changes, list):
        for c in changes:
            stack = [c]
            while stack:
                d = stack.pop()
                if not isinstance(d, dict):
                    continue
                for key in ("path", "move_path", "movePath"):
                    if isinstance(d.get(key), str) and d[key]:
                        files.append(d[key])
                for key in ("content", "diff", "unified_diff", "new_content"):
                    if isinstance(d.get(key), str):
                        added.append(d[key])
                stack += [v for v in d.values() if isinstance(v, dict)]
    return files, "\n".join(added)


def _file_events(name: str, args: dict[str, Any], project_dir: str | None) -> list[dict[str, Any]]:
    """A file write as one hook ``MultiEdit`` event per file it touches, each carrying all the new text."""
    if name == "apply_patch":
        paths, body = _patch_files(args)
    else:
        paths = [args[k] for k in _PATH_KEYS if isinstance(args.get(k), str) and args[k]]
        paths += [p for p in (args.get("paths") or []) if isinstance(p, str) and p]
        bodies = [str(args[k]) for k in _BODY_KEYS if isinstance(args.get(k), str)]
        for e in args.get("edits") or []:
            if isinstance(e, dict):
                bodies += [str(e[k]) for k in _BODY_KEYS if isinstance(e.get(k), str)]
        body = "\n".join(bodies)
    edits = [{"old_string": "", "new_string": body}]
    return [{"tool_name": "MultiEdit", "tool_input": {"file_path": p, "edits": edits}, "cwd": project_dir}
            for p in (paths or [None])]


def to_hook_events(name: str, arguments: Any, project_dir: str | None) -> list[dict[str, Any]]:
    """An Omnigent tool call as the Claude Code hook events that :func:`bricksentry.hook.decide` reads."""
    args = arguments if isinstance(arguments, dict) else {}
    name = canonical_name(name)
    if name in SHELL_TOOLS or name in _OTHER_SHELLS:
        return [{"tool_name": "Bash", "tool_input": {"command": str(args.get("command") or "")}, "cwd": project_dir}]
    if name == _TERMINAL_SEND:
        return [{"tool_name": "Bash", "tool_input": {"command": str(args.get("text") or "")}, "cwd": project_dir}]
    if name == _TERMINAL_LAUNCH:  # starts a command from the agent spec; check one if it is passed anyway
        return [{"tool_name": "Bash", "tool_input": {"command": str(args.get("command") or "")}, "cwd": project_dir}]
    if name in _RUN_CODE:
        code = str(args.get("code") or args.get("content") or "")
        return [{"tool_name": "MultiEdit", "tool_input": {"file_path": None,
                 "edits": [{"old_string": "", "new_string": code}]}, "cwd": project_dir}]
    if name in _NATIVE_WRITE:
        return [{"tool_name": name, "tool_input": args, "cwd": project_dir}]
    if name in FILE_WRITE_TOOLS:
        return _file_events(name, arguments if name == "apply_patch" else args, project_dir)
    if "__" in name and not name.startswith("mcp__"):
        return [{"tool_name": "mcp__" + name, "tool_input": args, "cwd": project_dir}]  # server__tool
    return [{"tool_name": name, "tool_input": args, "cwd": project_dir}]


def to_hook_event(name: str, arguments: dict[str, Any], project_dir: str | None) -> dict[str, Any]:
    """The first of :func:`to_hook_events` (kept for 0.1.53 callers)."""
    return to_hook_events(name, arguments, project_dir)[0]


def _unmatched_sql(name: str, args: Any) -> str | None:
    """Text that runs a SQL write which can't be matched to one preview: why, or None."""
    from bricksentry import hook as H

    name = canonical_name(name)
    args = args if isinstance(args, dict) else {}
    if name == _TERMINAL_SEND:
        text = str(args.get("text") or "")
        if not H._SQL_WRITE_ANYWHERE.search(text):
            return None
        keys = str(args.get("keys", "Enter"))
        if "Enter" not in keys.split() and "C-m" not in keys.split():
            return ("bricksentry: this types a SQL write into a terminal without running it, so the whole statement "
                    "can't be matched to a preview. A person should confirm it.")
        statements, _ = H.sql_from_bash(text)
        if not statements and not H._RUNNER.search(text):
            return ("bricksentry: this types a SQL write into a terminal, which may be a SQL shell, so it can't be "
                    "matched to a preview. Run it through a SQL tool, or have a person confirm it.")
        return None
    if name in _RUN_CODE:
        code = str(args.get("code") or args.get("content") or "")
        if H._SQL_WRITE_ANYWHERE.search(code):
            return ("bricksentry: this code seems to run a SQL write, which can't be matched to a preview. Run the "
                    "statement through a SQL tool, or have a person confirm it.")
    return None


ON_ASK = ("deny", "ask")


# The config each project_dir had when the policy first loaded in this process. Omnigent loads the
# policy again for later calls, and those loads must neither fail nor accept a changed config.
_LOADED: dict[str, str] = {}


def _key(project_dir: str | None) -> str:
    import os

    return os.path.abspath(project_dir) if project_dir else ""


def _require_config(project_dir: str | None) -> None:
    """Refuse the first load when there's no bricksentry.yml where the policy will look, so a wrong
    project_dir is an error when the agent starts rather than a policy with nothing to check against.
    A later load (the config lost mid-session) doesn't raise: SQL writes are denied with a reason."""
    from bricksentry.hook import _load_project_config, config_digest

    if _key(project_dir) in _LOADED:
        return
    if _load_project_config(project_dir) is None:
        where = project_dir or "the current folder"
        raise ValueError(f"bricksentry: no bricksentry.yml in {where}. Set project_dir to the folder with "
                         "bricksentry.yml (or set BRICKSENTRY_CONFIG); without it the policy can't check any write.")
    _LOADED[_key(project_dir)] = config_digest(project_dir) or ""
_PERSON_NEEDED = ("A person has to review this and run it outside the agent, or run the agent where a person "
                  "answers every approval and set on_ask: ask.")


def safe_writes(project_dir: str | None = None, time_limit_s: float = 45.0, on_ask: str = "deny",
                _decide: Callable[..., Any] | None = None) -> Callable[[dict[str, Any]], dict[str, Any] | None]:
    """The Omnigent policy factory. ``project_dir`` is the folder with ``bricksentry.yml`` (Omnigent's
    event has no working directory); ``time_limit_s`` bounds the Databricks calls, as in the hook.

    ``on_ask`` says what Omnigent gets when the hook would ask a person (``needs_human``, a statement or
    script bricksentry can't check, the policy's own errors): ``"deny"`` (the default) or ``"ask"``.
    Omnigent can approve an ``ASK`` without a person (its "Auto" approval mode did in a live run), and a
    policy can't tell, so "needs a human" is denied unless you know a person answers every approval."""
    if on_ask not in ON_ASK:
        raise ValueError(f"on_ask must be one of {', '.join(ON_ASK)}, not {on_ask!r}")
    if _decide is None:
        _require_config(project_dir)

    def respond(result: dict[str, Any] | None) -> dict[str, Any] | None:
        if result is not None and result.get("result") == "ASK" and on_ask == "deny":
            return {"result": "DENY", "reason": f"{result.get('reason') or ''} {_PERSON_NEEDED}".strip()}
        return result

    def evaluate(event: dict[str, Any]) -> dict[str, Any] | None:
        return respond(_evaluate(event))

    def _evaluate(event: dict[str, Any]) -> dict[str, Any] | None:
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
            arguments = data.get("arguments")
            if arguments is None:
                arguments = {}
            worst: Any = None
            for e in to_hook_events(name, arguments, project_dir):
                e["require_config"] = True  # a missing bricksentry.yml denies SQL writes, not skips them
                if _LOADED.get(_key(project_dir)):
                    e["config_digest"] = _LOADED[_key(project_dir)]  # and so does one changed since the start
                d = decide(e, time_limit_s=time_limit_s)
                if _ORDER.get(getattr(d, "kind", None), 0) > _ORDER.get(getattr(worst, "kind", None), 0):
                    worst = d
            if getattr(worst, "kind", None) not in ("ask", "deny"):
                why = _unmatched_sql(name, arguments)
                if why:
                    worst = _Ask(why)
            result = _RESULT.get(getattr(worst, "kind", None))
            return {"result": result, "reason": worst.reason} if result else None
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
                       "statement and the verdict still holds: no preview or a block is denied, and so is "
                       "needs_human unless on_ask is ask. Experimental.",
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
                "on_ask": {
                    "type": "string",
                    "enum": ["deny", "ask"],
                    "description": "When a person must decide (needs_human, unchecked SQL, errors): deny (default), "
                                   "or ask, only if a person answers every approval. Omnigent's Auto mode can "
                                   "approve an ask on its own.",
                },
            },
            "required": ["project_dir"],
        },
    }
]
