"""Backend interface. All heavy lifting is pushed down as SQL to the engine
(Databricks SQL warehouse, or DuckDB locally), so bricksentry itself needs no Spark
session and stays cheap enough for an agent to call in a loop."""

from __future__ import annotations

import contextlib
import contextvars
import logging
import re
import time
from abc import ABC, abstractmethod
from collections.abc import Iterator
from typing import Any

log = logging.getLogger("bricksentry")

# A time limit for the whole call (an agent tool call, say), shared by every query it
# runs. None means no limit beyond each backend's own per-query timeouts.
_DEADLINE: contextvars.ContextVar[float | None] = contextvars.ContextVar("bricksentry_deadline", default=None)


# How Databricks (error classes) and DuckDB say a table or schema doesn't exist.
_NOT_FOUND = re.compile(r"TABLE_OR_VIEW_NOT_FOUND|SCHEMA_NOT_FOUND|Table with name \S+ does not exist|"
                        r"Table or view not found", re.I)


class TimeLimitExceeded(TimeoutError):
    pass


@contextlib.contextmanager
def time_limit(seconds: float | None) -> Iterator[None]:
    """Every query inside the block stops (and is cancelled on the engine) once
    ``seconds`` have passed, so a caller such as an AI agent always gets an answer."""
    token = _DEADLINE.set(time.monotonic() + seconds if seconds and seconds > 0 else None)
    try:
        yield
    finally:
        _DEADLINE.reset(token)


@contextlib.contextmanager
def no_time_limit() -> Iterator[None]:
    """For clean-up (dropping a clone) that must still run after the time limit hit."""
    token = _DEADLINE.set(None)
    try:
        yield
    finally:
        _DEADLINE.reset(token)


def time_left() -> float | None:
    """Seconds left in the current time limit, or None when there is none."""
    d = _DEADLINE.get()
    return None if d is None else d - time.monotonic()

# Delta operations that rewrite files without changing any row: a table that only got these
# since a version still holds the same data. Auto-compaction is logged as OPTIMIZE.
MAINTENANCE_OPERATIONS = frozenset({"OPTIMIZE", "VACUUM START", "VACUUM END"})
MAX_MAINTENANCE_COMMITS = 20

NUMERIC_PREFIXES = (
    "tinyint", "smallint", "int", "bigint", "long", "short", "byte", "integer",
    "float", "double", "real", "decimal", "numeric", "hugeint", "ubigint", "uinteger",
    "usmallint", "utinyint",
)


class Backend(ABC):
    name: str = "base"
    supports_time_travel: bool = False

    # --- execution ---------------------------------------------------------
    @abstractmethod
    def query(self, sql: str) -> list[dict[str, Any]]:
        """Run SQL and return rows as dicts."""

    def execute(self, sql: str) -> None:
        self.query(sql)

    def scalar(self, sql: str) -> Any:
        rows = self.query(sql)
        if not rows:
            return None
        return next(iter(rows[0].values()))

    # --- dialect -----------------------------------------------------------
    @abstractmethod
    def quote(self, ident: str) -> str: ...

    def qualified(self, table: str) -> str:
        return ".".join(self.quote(p) for p in table.split("."))

    def view_definitions(self, tables: list[str]) -> dict[str, tuple[str | None, str | None, str | None]]:
        """For the names that are views: ``{name: (definition SQL, catalog, schema)}``.
        Tables aren't listed. Raises if the catalog can't be read."""
        return {}

    def function_bodies(self, names: list[str]) -> list[tuple[str, str | None, str, str | None, str | None]]:
        """User functions matching ``names`` (an unqualified name matches any schema):
        ``[(full name, body, language, catalog, schema)]``. Built-ins aren't listed."""
        return []

    def plan_tables(self, sql: str) -> list[str] | None:
        """Every table the engine's own query plan for ``sql`` reads, without running it.
        ``None`` when the engine offers no plan to check (DuckDB)."""
        return None

    def protections(self, tables: list[str]) -> dict[str, dict[str, Any]]:
        """Column masks and row filters per table: ``{table: {"masked": [cols], "row_filter": bool}}``.
        Engines without them return nothing."""
        return {}

    def governance(self, table: str) -> list[tuple[str, str, str]] | None:
        """The table's governance as sorted ``(kind, name, value)`` rows: table tags, column tags, column
        masks, row filter and owner. None on an engine without them. Raises when they can't be read."""
        return None

    def columns_at(self, table: str, version: int | None, strict: bool = False) -> dict[str, str]:
        """Like :meth:`columns`, for ``table`` at ``version``. With ``strict``, raise if the
        version can't be read (engines without time travel just read the table)."""
        return self.columns(table)

    def canon(self, expr: str, type_name: str) -> str:
        """An expression for ``expr`` that can be compared and hashed (e.g. a MAP as
        key-sorted JSON on engines that can't compare maps). Identity by default."""
        return expr

    def at_version(self, table: str, version: int | None) -> str:
        """``table`` as it was at ``version`` (for a FROM clause). Engines without
        time travel read the table as it is."""
        return self.qualified(table)

    @property
    def string_type(self) -> str:
        return "STRING"

    @abstractmethod
    def sample_predicate(self, keys: list[str], pct: float, alias: str | None = None,
                         salt: int | None = None) -> str:
        """Hash sample on the key columns, identical on both sides. With ``salt``, the hash
        includes that number, so which keys fall in the sample can't be predicted without it."""

    def row_checksum(self, columns: list[str], types: dict[str, str] | None = None) -> str | None:
        """SQL aggregate: an order-independent checksum over ``columns`` for every row.

        Used to check a sampled diff against the whole table. ``None`` means the
        backend has no cheap row hash, and the guard is skipped."""
        return None

    def row_hash(self, columns: list[str], types: dict[str, str] | None = None) -> str | None:
        """SQL for a hash of one row's ``columns``; orders copies of a duplicated key
        so identical copies pair up. ``None`` means unsupported (copies are paired in
        no particular order)."""
        return None

    def exact_sum(self, expr: str, type_name: str) -> str:
        """SUM that doesn't drift on large tables: decimals and integers are added as
        DECIMAL(38, x), only floating-point columns as DOUBLE."""
        t = type_name.lower()
        if t.startswith(("decimal", "numeric")):
            return f"SUM({expr})"
        if t.startswith(("float", "double", "real")):
            return f"SUM(CAST({expr} AS DOUBLE))"
        return f"SUM(CAST({expr} AS DECIMAL(38, 0)))"

    @abstractmethod
    def days_ago(self, days: int) -> str:
        """SQL expression for the date ``days`` days ago."""

    # --- metadata ----------------------------------------------------------
    @abstractmethod
    def columns(self, table: str) -> dict[str, str]:
        """Ordered mapping column -> lower-cased type name."""

    def table_exists(self, table: str) -> bool:
        try:
            self.columns(table)
            return True
        except Exception:
            return False

    def table_missing(self, table: str) -> bool:
        """True only when the engine says the table (or its schema) doesn't exist. Any other error, such
        as a stopped warehouse or a lost sign-in, is raised: it says nothing about the table."""
        try:
            self.columns(table)
            return False
        except Exception as e:
            if _NOT_FOUND.search(str(e)):
                return True
            raise

    @abstractmethod
    def clone(self, source: str, target: str) -> None:
        """Make a cheap copy of ``source`` at ``target`` (Delta SHALLOW CLONE on Databricks)."""

    def drop(self, table: str) -> None:
        self.execute(f"DROP TABLE IF EXISTS {self.qualified(table)}")

    def schema_exists(self, schema: str) -> bool | None:
        """True / False, or None when the engine can't say (then nothing is reported)."""
        *cat, name = schema.split(".")
        where = f"lower(schema_name) = {self._lit(name.strip('`').lower())}"
        if cat:
            where += f" AND lower(catalog_name) = {self._lit(cat[0].strip('`').lower())}"
        try:
            return bool(self.query(f"SELECT 1 AS x FROM information_schema.schemata WHERE {where} LIMIT 1"))
        except Exception:
            return None

    @staticmethod
    def _lit(v: str) -> str:
        return "'" + v.replace("'", "''") + "'"

    def ensure_schema(self, schema: str) -> bool:
        """Create the scratch schema if needed. Returns True when it was created, and says so:
        a schema appearing out of nowhere should never be a surprise."""
        existed = self.schema_exists(schema)
        self.execute(f"CREATE SCHEMA IF NOT EXISTS {self.qualified(schema)}")
        if existed is False:
            if getattr(self, "transient", False):
                return True
            log.warning("bricksentry: created scratch schema %s (it didn't exist). bricksentry only puts "
                        "temporary clones there; drop it when you no longer need it.", schema)
            return True
        return False

    def list_tables(self, schema: str) -> list[dict[str, Any]]:
        """Tables in ``schema``: [{"name": ..., "created": datetime | None}]."""
        *cat, name = schema.split(".")
        where = f"lower(table_schema) = {self._lit(name.strip('`').lower())}"
        if cat:
            where += f" AND lower(table_catalog) = {self._lit(cat[0].strip('`').lower())}"
        rows = self.query(f"SELECT table_name FROM information_schema.tables WHERE {where}")
        return [{"name": r["table_name"], "created": None} for r in rows]

    def identity(self) -> dict[str, str] | None:
        """Who this backend runs as and where: ``{"workspace": ..., "user": ...}``. None when
        there is nothing to bind to (a local engine). Used to tie a preview to the identity
        and workspace it ran under."""
        return None

    def current_version(self, table: str) -> int | None:
        return None

    def table_state(self, table: str) -> dict[str, Any] | None:
        """``{"id": table id or None, "version": int}`` for a versioned table, None when the
        engine has no versions or the table can't be read. A recreated table gets a new id."""
        v = self.current_version(table)
        return None if v is None else {"id": None, "version": int(v)}

    def history(self, table: str, limit: int = 50) -> list[dict[str, Any]]:
        """Table history rows (version, timestamp, operation, ...), newest first."""
        raise NotImplementedError(f"the {self.name} backend has no table history")

    def data_unchanged_between(self, table: str, v_from: int | None, v_to: int | None) -> bool:
        """True only when every commit after ``v_from`` up to ``v_to`` is maintenance that
        can't change rows: ``OPTIMIZE`` (including Databricks auto-compaction) or ``VACUUM``.
        A missing commit, any other operation, too many commits or an error gives False, so
        the caller treats the table as changed."""
        if v_from is None or v_to is None:
            return False
        v_from, v_to = int(v_from), int(v_to)
        if v_to == v_from:
            return True
        if v_to < v_from or v_to - v_from > MAX_MAINTENANCE_COMMITS:
            return False
        try:
            rows = self.history(table, limit=50)
        except Exception:
            return False
        ops: dict[int, str] = {}
        for r in rows or []:
            v = r.get("version")
            if v is not None:
                ops[int(v)] = str(r.get("operation") or "").strip().upper()
        return all(ops.get(v) in MAINTENANCE_OPERATIONS for v in range(v_from + 1, v_to + 1))

    def clone_version(self, source: str, target: str, version: int) -> None:
        """Cheap copy of ``source`` as it was at ``version``."""
        raise NotImplementedError(f"the {self.name} backend has no time travel")

    def primary_key(self, table: str) -> list[str]:
        """The table's PRIMARY KEY columns, or [] if none / unknown."""
        return []

    @staticmethod
    def is_numeric(type_name: str) -> bool:
        t = type_name.lower()
        return t.startswith(NUMERIC_PREFIXES)


def make_backend(spec: dict[str, Any] | None) -> Backend:
    spec = dict(spec or {"type": "duckdb"})
    kind = spec.pop("type", "duckdb")
    if kind == "duckdb":
        from bricksentry.backends.duckdb_backend import DuckDBBackend

        return DuckDBBackend(**_known_keys(DuckDBBackend, kind, spec))
    if kind == "databricks":
        from bricksentry.backends.databricks_backend import DatabricksBackend

        return DatabricksBackend(**_known_keys(DatabricksBackend, kind, spec))
    raise ValueError(f"Unknown backend type: {kind!r} (expected 'databricks' or 'duckdb')")



def _known_keys(cls: type, kind: str, spec: dict[str, Any]) -> dict[str, Any]:
    """Reject misspelled `backend:` keys instead of silently ignoring them (a `path:`
    meant as `database:` would quietly connect to an empty in-memory database)."""
    import inspect

    params = inspect.signature(cls.__init__).parameters
    known = [n for n, p in params.items() if n != "self" and p.kind not in (p.VAR_KEYWORD, p.VAR_POSITIONAL)]
    unknown = sorted(set(spec) - set(known))
    if unknown:
        raise ValueError(f"Unknown key(s) under backend: {', '.join(unknown)} for type {kind}. "
                         f"Valid keys: type, {', '.join(k for k in known if k != 'client' and k != 'connection')}.")
    return spec
