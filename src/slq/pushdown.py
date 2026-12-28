import dataclasses
import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .query import And, Not, Or, QueryAST, Regex


def _utc(dt: datetime.datetime) -> datetime.datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=datetime.UTC)
    return dt.astimezone(datetime.UTC)


@dataclasses.dataclass(frozen=True)
class TimeBounds:
    """Inclusive UTC event bounds and conservative storage-level checks."""

    since: Optional[datetime.datetime] = None
    until: Optional[datetime.datetime] = None
    skew_seconds: float = 60.0

    def __post_init__(self) -> None:
        if self.since is not None:
            object.__setattr__(self, "since", _utc(self.since))
        if self.until is not None:
            object.__setattr__(self, "until", _utc(self.until))

    @classmethod
    def from_env(cls, env: Optional[Dict[str, Any]] = None) -> "TimeBounds":
        env = env or {}
        bounds = env.get("time_bounds")
        if isinstance(bounds, cls):
            return bounds
        return cls(env.get("since"), env.get("until"), env.get("skew_seconds", 60.0))

    @property
    def is_bounded(self) -> bool:
        return self.since is not None or self.until is not None

    @property
    def is_impossible(self) -> bool:
        return (
            self.since is not None
            and self.until is not None
            and self.since > self.until
        )

    def admits_timestamp(
        self, ts: Optional[datetime.datetime], *, allow_none: bool = True
    ) -> bool:
        if ts is None:
            return allow_none
        if not self.is_bounded:
            return True
        ts = _utc(ts)
        return (self.since is None or ts >= self.since) and (
            self.until is None or ts <= self.until
        )

    def overlaps_range(
        self, start: Optional[datetime.datetime], end: Optional[datetime.datetime]
    ) -> bool:
        if self.is_impossible:
            return False
        if end is not None and self.since is not None and _utc(end) < self.since:
            return False
        return start is None or self.until is None or _utc(start) <= self.until

    def admits_mtime_ns(self, mtime_ns: Optional[int]) -> bool:
        # A recent append does not rule out events before until.
        if self.is_impossible:
            return False
        if self.since is None or mtime_ns is None:
            return True
        since_ns = int(self.since.timestamp() * 1_000_000_000)
        skew_ns = int(self.skew_seconds * 1_000_000_000)
        return mtime_ns >= since_ns - skew_ns

    def admits_file(self, path: Path) -> bool:
        if self.since is None:
            return True
        from .sources import file_mtime_ns

        return self.admits_mtime_ns(file_mtime_ns(path))

    def admits_start_date(
        self,
        year: int,
        month: Optional[int] = None,
        day: Optional[int] = None,
        *,
        tz_margin: datetime.timedelta = datetime.timedelta(hours=14),
    ) -> bool:
        # A session can resume long after its start date.
        if self.is_impossible:
            return False
        if self.until is None:
            return True
        start = datetime.datetime(year, month or 1, day or 1, tzinfo=datetime.UTC)
        return start - self.until <= tz_margin

    def sql_iso_bounds(
        self, *, fmt: str = "%Y-%m-%d %H:%M:%S"
    ) -> Tuple[Optional[str], Optional[str]]:
        return (
            self.since.strftime(fmt) if self.since else None,
            self.until.strftime(fmt) if self.until else None,
        )

    def sql_epoch_bounds(
        self, *, millis: bool = False
    ) -> Tuple[Optional[float], Optional[float]]:
        scale = 1000 if millis else 1
        return (
            self.since.timestamp() * scale if self.since else None,
            self.until.timestamp() * scale if self.until else None,
        )


EMPTY_TIME_BOUNDS = TimeBounds()


@dataclasses.dataclass
class QueryRequest:
    """Bundle passed to a ``DataSource`` so it can decide how to traverse storage.

    The JSONL sources currently treat this as a convenience wrapper around
    ``ast`` and ``env``.  SQLite-backed sources can also use ``since``,
    ``until`` and ``limit`` for SQL pushdown.
    """

    ast: Optional[QueryAST] = None
    env: Optional[Dict[str, Any]] = None
    since: Optional[datetime.datetime] = None
    until: Optional[datetime.datetime] = None
    limit: Optional[int] = None

    @property
    def bounds(self) -> TimeBounds:
        return TimeBounds.from_env(
            {"since": self.since, "until": self.until, **(self.env or {})}
        )

    @classmethod
    def from_args(
        cls, ast: Optional[QueryAST] = None, env: Optional[Dict[str, Any]] = None
    ) -> "QueryRequest":
        bounds = TimeBounds.from_env(env)
        return cls(ast, env, bounds.since, bounds.until, (env or {}).get("limit"))


@dataclasses.dataclass
class SQLColumn:
    """Mapping for one canonical ``Record`` field to a SQL expression.

    ``expr`` must produce the same string that ``record_value(record, field)``
    would produce, so regex and range filters in SQL match what the Python
    ``Cursor`` would do.  For ``text``/``hash``/``path`` fields this is usually
    ``COALESCE(raw, '')``.  For ``number`` fields it is a ``CAST(... AS TEXT)``.
    For ``datetime`` fields it is
    ``strftime('%Y-%m-%d %H:%M:%S', datetime(raw_expr))``.
    """

    expr: str


class SQLBuilder:
    """Translate a ``QueryAST`` into a SQLite ``WHERE`` clause.

    Each source provides a map from canonical field name to a ``SQLColumn``.
    The builder walks ``Regex``/``And``/``Or``/``Not`` nodes and produces a
    parameterized ``WHERE`` fragment plus a list of parameters.

    If a field is not present in the source schema, the builder treats that
    sub-expression as "unknown" and emits ``1=1`` for it, so the source can
    return a safe superset and the ``Cursor`` can apply the real filter in
    Python.  This keeps partial pushdown correct even when the schema does not
    cover every canonical field.
    """

    def __init__(self, columns: Dict[str, SQLColumn]):
        self._columns = columns

    def build(
        self,
        ast: Optional[QueryAST],
        since: Optional[datetime.datetime] = None,
        until: Optional[datetime.datetime] = None,
        *,
        bounds: Optional[TimeBounds] = None,
    ) -> Tuple[str, List[Any]]:
        tb = bounds if bounds is not None else TimeBounds(since=since, until=until)
        if tb.is_impossible:
            return "0=1", []
        since, until = tb.since, tb.until
        where, params = self._visit(ast)
        ts_col = self._columns.get("timestamp")
        if ts_col is not None:
            ts_sql = ts_col.expr
            # Undated rows are admitted, as ``TimeBounds.admits_timestamp`` does:
            # the bound stands in for them, so each row is converted once.
            for operator, bound in ((">=", since), ("<=", until)):
                if bound is None:
                    continue
                where = f"({where}) AND COALESCE(NULLIF({ts_sql}, ''), ?) {operator} ?"
                params.extend([self._format_dt(bound)] * 2)
        return where, params

    def _format_dt(self, dt: datetime.datetime) -> str:
        return _utc(dt).strftime("%Y-%m-%d %H:%M:%S")

    def _visit(self, node: Optional[QueryAST]) -> Tuple[str, List[Any]]:
        if node is None:
            return ("1=1", [])
        if isinstance(node, Regex):
            return self._regex(node)
        if isinstance(node, And):
            return self._and(node)
        if isinstance(node, Or):
            return self._or(node)
        if isinstance(node, Not):
            return self._not(node)
        raise TypeError(f"unsupported AST node: {type(node).__name__}")

    def _regex(self, node: Regex) -> Tuple[str, List[Any]]:
        if node.raw == "":
            return ("1=1", [])
        column = self._columns.get(node.field)
        if column is None:
            return ("1=1", [])
        return (f"({column.expr} REGEXP ?)", [node.raw])

    def _and(self, node: And) -> Tuple[str, List[Any]]:
        known_clauses: List[str] = []
        known_params: List[Any] = []
        for op in node.operands:
            clause, params = self._visit(op)
            if clause != "1=1":
                known_clauses.append(clause)
                known_params.extend(params)
        if not known_clauses:
            return ("1=1", [])
        if len(known_clauses) == 1:
            return (known_clauses[0], known_params)
        return (f"({' AND '.join(known_clauses)})", known_params)

    def _or(self, node: Or) -> Tuple[str, List[Any]]:
        clauses: List[str] = []
        params: List[Any] = []
        for op in node.operands:
            clause, ps = self._visit(op)
            if clause == "1=1":
                return ("1=1", [])
            clauses.append(clause)
            params.extend(ps)
        if not clauses:
            return ("1=1", [])
        if len(clauses) == 1:
            return (clauses[0], params)
        return (f"({' OR '.join(clauses)})", params)

    def _exact(self, node: QueryAST) -> bool:
        """Whether the clause for ``node`` is the whole predicate, not a superset."""
        if isinstance(node, Regex):
            return node.raw != "" and node.field in self._columns
        if isinstance(node, Not):
            return self._exact(node.operand)
        return all(self._exact(op) for op in node.operands)

    def _not(self, node: Not) -> Tuple[str, List[Any]]:
        # Negating a superset would drop rows that match.
        if not self._exact(node.operand):
            return ("1=1", [])
        clause, params = self._visit(node.operand)
        if clause == "1=1":
            return ("1=1", [])
        return (f"(NOT {clause})", params)
