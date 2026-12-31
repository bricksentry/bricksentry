"""The preview ledger: a record of every ``preview_write``, for the Claude Code hook.

Each preview appends one JSON line: the statement's fingerprint, the target table,
the version of the table the preview ran against, the verdict, the time, and the
workspace and user the preview ran as (on Databricks). The
hook (``bricksentry hook pre-tool-use``) looks a write up here before it runs.

The fingerprint ignores what can't change the meaning of a statement (whitespace,
comments, keyword and identifier case, backticks around plain names, a trailing
``;``) and keeps everything else, so a statement edited after its preview, even by
one value, no longer matches.

The ledger lives in ``~/.bricksentry/previews.jsonl`` (``BRICKSENTRY_LEDGER`` to
move it). It records names, versions, verdicts and rule names, never table values.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None  # type: ignore[assignment]
try:
    import msvcrt
except ImportError:
    msvcrt = None  # type: ignore[assignment]

PLACEHOLDER = "{{target}}"
KEEP = 500  # entries kept when the file is compacted
_COMPACT_AT = 1000


def path() -> Path:
    return Path(os.environ.get("BRICKSENTRY_LEDGER") or "~/.bricksentry/previews.jsonl").expanduser()


def norm_table(name: str) -> str:
    return name.replace("`", "").replace('"', "").strip().lower()


_INSERT_EVOLVE = re.compile(r"INSERT\s+WITH\s+SCHEMA\s+EVOLUTION\s+", re.I)


def normalize(sql: str, target: str | None = None, dialect: str = "databricks") -> str | None:
    """The statement in a canonical form, or None if it can't be parsed as exactly one statement."""
    import sqlglot
    from sqlglot import exp

    body = sql.strip()
    if target and PLACEHOLDER in body:
        body = body.replace(PLACEHOLDER, target)
    body = body.rstrip().rstrip(";").strip()
    # The SQL parser doesn't know INSERT WITH SCHEMA EVOLUTION (Databricks Runtime 18.1+). Parse it
    # without the clause and mark the result, so it never matches the same INSERT without it.
    prefix = ""
    m = _INSERT_EVOLVE.match(body)
    if m:
        body, prefix = "INSERT " + body[m.end():], "/* WITH SCHEMA EVOLUTION */ "
    try:
        trees = [t for t in sqlglot.parse(body, read=dialect) if t is not None]
    except Exception:
        return None
    if len(trees) != 1:
        return None

    def unquote(node):
        if isinstance(node, exp.Identifier) and node.quoted and re.fullmatch(r"[A-Za-z_]\w*", node.name or ""):
            node.set("quoted", False)
        return node

    try:
        tree = trees[0].transform(unquote)
        return prefix + tree.sql(dialect=dialect, normalize=True, comments=False)
    except Exception:
        return None


def fingerprint(sql: str, target: str | None = None, dialect: str = "databricks") -> str | None:
    canon = normalize(sql, target, dialect)
    if canon is None:
        return None
    return hashlib.sha256(canon.encode()).hexdigest()


LOCK_WAIT_S = 10.0  # then the preview isn't recorded, so its write is denied: fails closed


@contextmanager
def _locked(p: Path):
    """Hold an exclusive lock on ``<ledger>.lock`` (shared by every process), so a compaction can't drop
    a line another process appends while it rewrites the file."""
    lock = p.with_name(p.name + ".lock")
    fd = os.open(lock, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        deadline = time.monotonic() + LOCK_WAIT_S
        while True:  # a holder that hangs must not hang every preview after it
            try:
                if fcntl is not None:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                elif msvcrt is not None:  # pragma: no cover - Windows
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                break
            except OSError:
                if time.monotonic() > deadline:
                    raise TimeoutError(f"another process has held {lock} for over {LOCK_WAIT_S:g} s") from None
                time.sleep(0.01)
        yield
    finally:
        try:
            if fcntl is not None:
                fcntl.flock(fd, fcntl.LOCK_UN)
            elif msvcrt is not None:  # pragma: no cover - Windows
                os.lseek(fd, 0, 0)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        finally:
            os.close(fd)


def record(entry: dict[str, Any]) -> None:
    """Append one preview. Never raises: a ledger problem must not fail a preview."""
    try:
        p = path()
        p.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(entry, default=str, sort_keys=True) + "\n"
        with _locked(p):
            fd = os.open(p, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
            try:
                os.write(fd, line.encode())
            finally:
                os.close(fd)
            _maybe_compact(p)
    except Exception as e:
        import logging

        logging.getLogger("bricksentry").warning(
            "this preview wasn't recorded in the ledger (%s), so the hook won't match it; preview again", e)


def _maybe_compact(p: Path) -> None:
    """Keep the newest ``KEEP`` lines once the file passes ``_COMPACT_AT``. Called with the lock held."""
    try:
        lines = p.read_text().splitlines()
    except Exception:
        return
    if len(lines) <= _COMPACT_AT:
        return
    tmp = p.with_name(f"{p.name}.{os.getpid()}.tmp")
    try:
        tmp.write_text("\n".join(lines[-KEEP:]) + "\n")
        os.chmod(tmp, 0o600)
        os.replace(tmp, p)
    finally:
        tmp.unlink(missing_ok=True)


def entries() -> list[dict[str, Any]]:
    try:
        text = path().read_text()
    except Exception:
        return []
    out = []
    for line in text.splitlines():
        try:
            d = json.loads(line)
        except Exception:
            continue
        if isinstance(d, dict):
            out.append(d)
    return out


def find_by_id(assessment_id: str) -> dict[str, Any] | None:
    """The newest preview entry recorded for this assessment id, or None."""
    if not assessment_id:
        return None
    for d in reversed(entries()):
        if d.get("id") == assessment_id:
            return d
    return None


def find(fp: str, target: str, max_age_s: float, now: float | None = None) -> dict[str, Any] | None:
    """The newest preview of this exact statement on this table, no older than ``max_age_s``."""
    now = time.time() if now is None else now
    t = norm_table(target)
    for d in reversed(entries()):
        if d.get("fingerprint") != fp or norm_table(str(d.get("target", ""))) != t:
            continue
        try:
            age = now - float(d.get("ts", 0))
        except Exception:
            continue
        if 0 <= age <= max_age_s:
            return d
        return None  # the newest match is too old (or from the future): a fresh preview is needed
    return None


def check_target(backend: Any, entry: dict[str, Any], call) -> tuple[str, str] | None:
    """Is the preview's target still the table the preview checked? ``backend`` is a callable
    returning the backend, ``call(fn)`` runs a backend call and returns ``(ok, value)``.

    Returns None when it is, ``("ok", note)`` when only maintenance commits (OPTIMIZE,
    VACUUM) came since, else ``("deny" | "ask", reason)``. A preview that couldn't record the target's version on an
    engine that has versions, a recreated table (new Delta table id) or a version that can't be
    read now never counts as unchanged."""
    target = str(entry.get("target") or "")
    if not target:
        return "ask", "the preview didn't record its target table"
    base, base_id = entry.get("base_version"), entry.get("base_id")
    def state():
        be = backend()
        if hasattr(be, "table_state"):
            return be.table_state(target)
        v = be.current_version(target)  # a minimal backend: version only
        return None if v is None else {"id": None, "version": int(v)}

    ok, now = call(state)
    if not ok:
        return "ask", f"couldn't confirm {target} is unchanged since the preview" + (
            f" (version {base})" if base is not None else "")
    if base is None:
        if now is None and getattr(backend(), "name", "") != "databricks":
            return None  # an engine without versions (DuckDB): nothing to compare
        return "ask", (f"the preview couldn't record which version of {target} it checked, so it can't "
                       "confirm the table is unchanged. Preview the statement again")
    if now is None:
        return "ask", f"couldn't read the version of {target}, so it can't confirm it's unchanged (version {base})"
    if now.get("id") and not base_id:
        # The engine has table ids but the preview didn't record one (a server older than 0.1.52): a table
        # dropped and created again at the same version number would look unchanged.
        return "deny", (f"the preview didn't record which table {target} was (its table id), so it can't confirm "
                        "the table wasn't dropped and created again. Preview the statement again")
    if base_id and not now.get("id"):
        return "ask", f"couldn't read the table id of {target}, so it can't confirm it's the table the preview checked"
    if base_id and now["id"] != base_id:
        return "deny", (f"{target} was dropped and created again since the preview (new table id), so the "
                        "preview no longer describes it. Preview the statement again before running it")
    if int(now["version"]) != int(base):
        ok2, same = call(lambda: backend().data_unchanged_between(target, int(base), int(now["version"])))
        if not (ok2 and same is True):
            return "deny", f"{target} changed since the preview (version {base} -> {now['version']})"
        return "ok", f"{target} only had maintenance commits since (version {base} -> {now['version']})"
    return None


# Settings that don't change what a preview decides: where alerts go, how the hook behaves, where
# assessments are kept, and lineage lookups (they add context, not verdicts).
_CONFIG_IGNORED = {"hook", "notify", "root", "warnings", "assessment_store", "lineage", "max_samples"}


def config_fingerprint(cfg: Any) -> str | None:
    """A hash of the settings a preview's verdict depends on: the resolved policy rules, the table
    settings, the backend and the thresholds. The hook compares it with its own config, so a preview
    made with a looser config (``--config other.yml``) doesn't count."""
    try:
        from dataclasses import asdict, fields

        data = {f.name: getattr(cfg, f.name) for f in fields(cfg) if f.name not in _CONFIG_IGNORED}
        data["tables"] = {k: asdict(v) if hasattr(v, "__dataclass_fields__") else v
                          for k, v in (data.get("tables") or {}).items()}
        canon = json.dumps(data, sort_keys=True, default=str, separators=(",", ":"))
        return hashlib.sha256(canon.encode()).hexdigest()
    except Exception:
        return None


def governance_record(rows: list | None) -> dict[str, Any] | None:
    """What the ledger keeps of a table's governance: a hash of the rows (tag values, mask and filter
    functions and the owner stay out of the file) and the names, to say what changed."""
    if rows is None:
        return None
    canon = json.dumps(sorted([list(r) for r in rows]), separators=(",", ":"))
    return {"hash": hashlib.sha256(canon.encode()).hexdigest(),
            "names": sorted({f"{k}:{n}" if n else k for k, n, _ in rows if k != "owner"})}


def governance_change(recorded: dict[str, Any], now: dict[str, Any]) -> str | None:
    """None when the governance is the same, else what changed, in words."""
    if recorded.get("hash") == now.get("hash"):
        return None
    before, after = set(recorded.get("names") or []), set(now.get("names") or [])
    words = {"table_tag": "table tag", "column_tag": "column tag", "mask": "column mask", "row_filter": "row filter"}

    def say(n: str) -> str:
        kind, _, name = n.partition(":")
        return f"{words.get(kind, kind)} {name}".strip()

    parts = [f"added {say(n)}" for n in sorted(after - before)] + [f"removed {say(n)}" for n in sorted(before - after)]
    return ", ".join(parts[:4]) if parts else "a tag value, mask or filter function, or the owner changed"
