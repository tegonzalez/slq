import datetime
import re
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

from .. import platform
from ..eval import allows_value
from ..pushdown import QueryRequest, TimeBounds
from ..query import QueryAST
from ..schema import Record, SourceRecord


class DataSource(ABC):
    name: str = ""

    def __init__(self, paths: Optional[List[Path]] = None):
        self._paths = paths

    @property
    @abstractmethod
    def default_paths(self) -> List[Path]:
        ...

    def _candidate_paths(self, env: Optional[Dict[str, Any]] = None) -> List[Path]:
        env = env or {}
        if "paths" in env:
            return [Path(p) for p in env["paths"]]
        return list(self.default_paths)

    def time_bounds(self, env: Optional[Dict[str, Any]] = None) -> TimeBounds:
        return TimeBounds.from_env(env)

    def query_request(
        self, ast: Optional[QueryAST] = None, env: Optional[Dict[str, Any]] = None
    ) -> QueryRequest:
        return QueryRequest.from_args(ast, env)

    def can_answer(self, ast: QueryAST, env: Optional[Dict[str, Any]] = None) -> bool:
        if self.time_bounds(env).is_impossible:
            return False
        return allows_value(ast, "tool", self.name) and self.available(env)

    @abstractmethod
    def records(self, ast: QueryAST, env: Optional[Dict[str, Any]] = None) -> Iterator[Record]:
        ...

    def admits(self, path: Path) -> bool:
        """Return whether ``path`` satisfies this source's admission predicate.

        The default predicate is plain existence; sources with a store shape
        override this.
        """
        return path.exists()

    def admitted_paths(self, env: Optional[Dict[str, Any]] = None) -> List[Path]:
        """Return the candidate roots that exist, are admitted, and are distinct."""
        result: List[Path] = []
        for path in self._candidate_paths(env):
            if not self.admits(path):
                continue
            if any(platform.same_path(path, seen) for seen in result):
                continue
            result.append(path)
        return result

    def available(self, env: Optional[Dict[str, Any]] = None) -> bool:
        return bool(self.admitted_paths(env))

    def list(self, env: Optional[Dict[str, Any]] = None) -> Iterator[Record]:
        """List source-level rows (tool, default paths) as ``Record`` DTOs."""
        for path in self.admitted_paths(env):
            yield SourceRecord(
                tool=self.name,
                kind="source",
                record_id=self.name,
                path=str(path),
                content="",
            )

    def sessions(self, env: Optional[Dict[str, Any]] = None) -> Iterator[Record]:
        """List session-level rows as ``Record`` DTOs.

        The default implementation yields nothing; sources with session files
        override it.
        """
        return
        yield


UUID_RE = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}",
    re.IGNORECASE,
)


def _extract_uuid(text: str) -> Optional[str]:
    m = UUID_RE.search(text)
    return m.group(0) if m else None


def _extract_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "\n".join(_extract_text(item) for item in value)
    if isinstance(value, dict):
        for key in ("text", "content", "thinking"):
            if key in value:
                return _extract_text(value[key])
        return "\n".join(_extract_text(v) for v in value.values())
    return str(value)


def _parse_timestamp(value: Any) -> Optional[datetime.datetime]:
    if value is None:
        return None
    if isinstance(value, datetime.datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=datetime.timezone.utc)
        return value
    if isinstance(value, (int, float)):
        v = value
        if abs(v) > 1e15:
            v = v / 1_000_000_000.0
        elif abs(v) > 1e12:
            v = v / 1000.0
        return datetime.datetime.fromtimestamp(v, tz=datetime.timezone.utc)
    if isinstance(value, str):
        try:
            dt = datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=datetime.timezone.utc)
            return dt
        except ValueError:
            return None
    return None


def _utc_timestamp(value: Any) -> Optional[datetime.datetime]:
    """``_parse_timestamp`` normalized to UTC, the zone query bounds are in.

    A value no ``datetime`` can hold reads as undated.
    """
    try:
        timestamp = _parse_timestamp(value)
        if timestamp is None:
            return None
        return timestamp.astimezone(datetime.timezone.utc)
    except (OverflowError, ValueError, OSError):
        return None


def _sql_timestamp(value: Any) -> str:
    """SQL function giving ``value`` as sortable UTC text, ``''`` if undated.

    The text is ``YYYY-MM-DD HH:MM:SS.ffffff``; its first 19 characters are what
    a record shows. SQLite date functions round fractional seconds, which moves
    events across bounds and past each other, so sources share the Python rules.
    """
    timestamp = _utc_timestamp(value)
    if timestamp is None:
        return ""
    return timestamp.replace(tzinfo=None).isoformat(sep=" ", timespec="microseconds")


def _model_from(obj: Any) -> Optional[str]:
    if not isinstance(obj, dict):
        return None
    for key in ("model", "model_provider"):
        if key in obj and obj[key]:
            return str(obj[key])
    meta = obj.get("metadata")
    if isinstance(meta, dict):
        for key in ("model", "model_provider"):
            if key in meta and meta[key]:
                return str(meta[key])
    return None


def _session_sort_key(record: Record) -> Tuple[bool, datetime.datetime]:
    """Sort with un-dated records first, then by timestamp ascending."""
    return (record.timestamp is not None, record.timestamp or datetime.datetime.min)


def _file_mtime(file: Path) -> Optional[datetime.datetime]:
    try:
        return datetime.datetime.fromtimestamp(file.stat().st_mtime, tz=datetime.timezone.utc)
    except OSError:
        return None


def file_mtime_ns(path: Path) -> Optional[int]:
    try:
        return path.stat().st_mtime_ns
    except OSError:
        return None


def sqlite_store_mtime_ns(db_path: Path) -> Optional[int]:
    """Uncheckpointed updates may only have touched the write-ahead log."""
    times = (file_mtime_ns(db_path), file_mtime_ns(Path(f"{db_path}-wal")))
    return max((t for t in times if t is not None), default=None)


def mtime_may_match(mtime_ns: Optional[int], bounds: TimeBounds) -> bool:
    return bounds.admits_mtime_ns(mtime_ns)
