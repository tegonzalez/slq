import datetime
import json
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

from ..eval import allows_kind, allows_value
from ..pushdown import TimeBounds
from ..query import QueryAST
from ..resources import SEEK_MIN_BYTES, get_resource, get_resource_manager
from ..schema import Record, SessionRecord, normalize_kind
from . import (
    DataSource,
    _extract_text,
    _extract_uuid,
    _file_mtime,
    _model_from,
    _parse_timestamp,
    _session_sort_key,
    file_mtime_ns,
)

_EVENT_KINDS = (
    "user",
    "agent",
    "thinking",
    "tool_call",
    "tool_output",
    "meta",
    "other",
)
_HEAD_LINES = 64


def _has_jsonl(path: Path) -> bool:
    try:
        return any(path.rglob("*.jsonl"))
    except (OSError, PermissionError):
        return False


class CodexSource(DataSource):
    name = "codex"

    def __init__(self, paths: Optional[List[Path]] = None):
        super().__init__(paths)

    @property
    def default_paths(self) -> List[Path]:
        if self._paths:
            return self._paths
        return [
            Path.home() / ".codex" / "sessions",
        ]

    def admits(self, path: Path) -> bool:
        return path.is_dir() and _has_jsonl(path)

    def records(
        self, ast: QueryAST, env: Optional[Dict[str, Any]] = None
    ) -> Iterator[Record]:
        env = env or {}
        bounds = self.time_bounds(env)
        prune = not env.get("disable_mtime_prune")
        if bounds.is_impossible:
            return
        context = env.get("context") or 0
        for file in self._candidate_files(env, bounds, prune):
            yield from self._read_file(file, ast, bounds, context, seek=prune)

    def _candidate_files(
        self, env: Dict[str, Any], bounds: TimeBounds, prune: bool
    ) -> List[Path]:
        """Surviving rollouts: newest write first for recent or limited queries."""
        found: List[Tuple[int, Path]] = []
        for base in self.admitted_paths(env):
            for file in sorted(_session_files(base, bounds)):
                mtime_ns = file_mtime_ns(file)
                if not prune or bounds.admits_mtime_ns(mtime_ns):
                    found.append((mtime_ns or 0, file))
        if bounds.since is not None or env.get("limit") is not None:
            found.sort(key=lambda item: (-item[0], str(item[1])))
        return [file for _, file in found]

    def sessions(self, env: Optional[Dict[str, Any]] = None) -> Iterator[Record]:
        manager = get_resource_manager()
        files: List[Path] = []
        for base in self.admitted_paths(env):
            files.extend(sorted(base.rglob("*.jsonl")))
        workers = manager.queue.max_workers
        chunk_size = max(1, (len(files) + workers - 1) // workers)
        chunks = [files[i : i + chunk_size] for i in range(0, len(files), chunk_size)]
        records: List[Record] = []
        for chunk in manager.map(self._list_chunk, chunks):
            records.extend(record for record in chunk if record)
        records.sort(key=_session_sort_key)
        for record in records:
            yield record

    def _list_chunk(self, files: List[Path]) -> List[Record]:
        return [r for r in (self._list_file_once(f) for f in files) if r]

    def _list_file_once(self, file: Path) -> Optional[Record]:
        session_id = _extract_session_id(file)
        resource = get_resource(file)

        first_idx, first_obj = resource.first_object(_is_event)
        if not first_obj:
            return None

        first_ts = _extract_timestamp(first_obj)
        if first_ts is None:
            first_ts = _file_mtime(file)

        cwd = None
        model = None
        inner = first_obj.get("payload") or first_obj
        if isinstance(inner, dict):
            cwd = inner.get("cwd")
            model = _model_from(inner) or _model_from(first_obj)

        return SessionRecord(
            tool=self.name,
            session_id=session_id,
            record_id=session_id,
            timestamp=first_ts,
            end_timestamp=None,
            kind="session",
            rec_type="session",
            content="",
            path=str(file),
            cwd=cwd,
            model=model,
            record_count=None,
            duration=None,
            raw=None,
        )

    def _read_file(
        self,
        file: Path,
        ast: QueryAST,
        bounds: TimeBounds,
        context: int,
        *,
        seek: bool,
    ) -> Iterator[Record]:
        session_id = _extract_session_id(file)
        if not allows_value(ast, "session_id", session_id):
            return

        resource = get_resource(file)
        need_session = allows_kind(ast, "session")
        start = 0
        if seek and bounds.since is not None and resource.size > SEEK_MIN_BYTES:
            # A session row is dated by its first event, so one that began
            # before ``since`` cannot match and need not be aggregated.
            if need_session and not context and self._began_before(file, bounds.since):
                if not any(allows_kind(ast, kind) for kind in _EVENT_KINDS):
                    return
                need_session = False
            if not need_session:
                skew = datetime.timedelta(seconds=bounds.skew_seconds)
                earliest = datetime.datetime.min.replace(tzinfo=datetime.timezone.utc)
                start = resource.seek_since(
                    _line_timestamp,
                    bounds.since - min(skew, bounds.since - earliest),
                    skew=skew,
                    context=context,
                    countable=_is_record_line,
                )
                if start is None:
                    return

        def mapper(offset: int, obj: Optional[Dict[str, Any]]) -> Optional[Record]:
            return self._map_record(obj, file, session_id, offset)

        records: List[Record] = []
        for rec in resource.iter_records_from(mapper, start):
            if need_session:
                records.append(rec)
            yield rec
        if records:
            session = self._session_record(records, file, session_id)
            if session:
                yield session

    def _began_before(self, file: Path, since: datetime.datetime) -> bool:
        seen = 0

        def _decides(obj: Optional[Dict[str, Any]]) -> bool:
            nonlocal seen
            seen += 1
            return seen >= _HEAD_LINES or _event_timestamp(obj) is not None

        found = get_resource(file).first_object(_decides)
        first = _event_timestamp(found[1]) if found else None
        return first is not None and first < since

    def _map_record(
        self,
        obj: Optional[Dict[str, Any]],
        file: Path,
        session_id: Optional[str],
        offset: int,
    ) -> Optional[Record]:
        if not isinstance(obj, dict) or not obj:
            return None
        inner = obj.get("payload", obj)
        if not isinstance(inner, dict):
            return None
        ts = _record_timestamp(obj)
        role = inner.get("role") or obj.get("role")
        rec_type = inner.get("type") or obj.get("type") or role
        kind = normalize_kind(role or rec_type)
        record_id = inner.get("id") or f"{session_id}-{offset}"
        content = _extract_text(inner.get("content"))
        return Record(
            tool=self.name,
            session_id=session_id,
            record_id=record_id,
            timestamp=ts,
            kind=kind,
            role=role or rec_type,
            rec_type=rec_type,
            content=content,
            path=str(file),
            cwd=inner.get("cwd"),
            model=_model_from(inner) or _model_from(obj),
            raw=obj,
        )

    def _session_record(
        self,
        records: List[Record],
        file: Path,
        session_id: Optional[str],
    ) -> Record:
        event_records = [r for r in records if r.kind != "meta"]
        if not event_records:
            return None
        session_meta: Optional[Dict[str, Any]] = None
        for r in records:
            if r.rec_type == "session_meta" and isinstance(r.raw, dict) and isinstance(r.raw.get("payload"), dict):
                session_meta = r.raw["payload"]
                break
        first_ts = min((r.timestamp for r in event_records if r.timestamp), default=None)
        last_ts = max((r.timestamp for r in event_records if r.timestamp), default=None)
        content = "\n".join(r.content for r in event_records if r.content)
        duration: Optional[float] = None
        if first_ts and last_ts:
            duration = (last_ts - first_ts).total_seconds()
        cwd = None
        model = None
        for r in event_records:
            if not cwd and r.cwd:
                cwd = r.cwd
            if not model and r.model:
                model = r.model
            if cwd and model:
                break
        if not cwd and session_meta:
            cwd = session_meta.get("cwd")
        if not model:
            model = _model_from(session_meta) if session_meta else None
        return Record(
            tool=self.name,
            session_id=session_id,
            record_id=session_id,
            timestamp=first_ts,
            end_timestamp=last_ts,
            kind="session",
            role="session",
            rec_type="session",
            content=content,
            path=str(file),
            cwd=cwd,
            model=model,
            record_count=len(event_records),
            duration=duration,
            raw=session_meta,
        )


def _record_timestamp(obj: Any) -> Optional[datetime.datetime]:
    """The timestamp a rollout line's record carries."""
    if not isinstance(obj, dict) or not obj:
        return None
    inner = obj.get("payload", obj)
    if not isinstance(inner, dict):
        return None
    return _parse_timestamp(inner.get("created_at") or obj.get("timestamp"))


def _event_timestamp(obj: Any) -> Optional[datetime.datetime]:
    """Like ``_record_timestamp``, but only for events a session is dated by."""
    timestamp = _record_timestamp(obj)
    if timestamp is None:
        return None
    inner = obj.get("payload", obj)
    role = inner.get("role") or obj.get("role")
    rec_type = inner.get("type") or obj.get("type") or role
    return None if normalize_kind(role or rec_type) == "meta" else timestamp


def _load_line(line: bytes) -> Any:
    try:
        return json.loads(line)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return None


def _line_timestamp(line: bytes) -> Optional[datetime.datetime]:
    return _record_timestamp(_load_line(line))


def _is_record_line(line: bytes) -> bool:
    obj = _load_line(line)
    return (
        isinstance(obj, dict)
        and bool(obj)
        and isinstance(obj.get("payload", obj), dict)
    )


def _is_event(obj: Optional[Dict[str, Any]]) -> bool:
    return isinstance(obj, dict) and obj.get("type") != "session_meta"


def _extract_timestamp(obj: Optional[Dict[str, Any]]) -> Optional[datetime.datetime]:
    if not isinstance(obj, dict):
        return None
    inner = obj.get("payload") or obj
    if isinstance(inner, dict):
        return _parse_timestamp(inner.get("created_at") or obj.get("timestamp"))
    return _parse_timestamp(obj.get("timestamp"))


def _extract_session_id(file: Path) -> Optional[str]:
    stem = file.stem
    m = _extract_uuid(stem)
    if m:
        return m
    return stem


def _session_files(base: Path, bounds: TimeBounds) -> Iterator[Path]:
    if bounds.until is None:
        yield from base.rglob("*.jsonl")
        return

    for root, dirs, files in base.walk():
        parts = root.relative_to(base).parts
        if len(parts) == 2:
            year, month = parts
            dirs[:] = [day for day in dirs if _admit_day(bounds, year, month, day)]
        for name in files:
            if name.endswith(".jsonl"):
                yield root / name


def _admit_day(bounds: TimeBounds, year: str, month: str, day: str) -> bool:
    # Unrecognized layouts carry no trustworthy calendar information.
    if (len(year), len(month), len(day)) != (4, 2, 2):
        return True
    try:
        date = datetime.date.fromisoformat(f"{year}-{month}-{day}")
    except ValueError:
        return True
    return bounds.admits_start_date(date.year, date.month, date.day)
