import datetime
import json
import os
import threading
from pathlib import Path
from typing import (
    Any,
    BinaryIO,
    Callable,
    Dict,
    Iterable,
    Iterator,
    List,
    Optional,
    Tuple,
)

from .workqueue import WorkQueue, get_workqueue

SEEK_MIN_BYTES = 4_000_000
_SEEK_MARGIN = 256 * 1024
_SEEK_WINDOW = 64 * 1024
_TAIL_LIMIT = 4 * 1024 * 1024
_HEAD_LINES = 64

LineTimestamp = Callable[[bytes], Optional[datetime.datetime]]


def _line_start(f: BinaryIO, position: int) -> int:
    """Return the start of the line containing byte ``position``."""
    end = max(0, position)
    while end > 0:
        begin = max(0, end - _SEEK_WINDOW)
        f.seek(begin)
        newline = f.read(end - begin).rfind(b"\n")
        if newline >= 0:
            return begin + newline + 1
        end = begin
    return 0


def _head_timestamp(
    f: BinaryIO, timestamp_of: LineTimestamp
) -> Optional[datetime.datetime]:
    f.seek(0)
    for _ in range(_HEAD_LINES):
        line = f.readline()
        if not line:
            break
        timestamp = timestamp_of(line)
        if timestamp is not None:
            return timestamp
    return None


def _tail_timestamps(
    f: BinaryIO,
    size: int,
    timestamp_of: LineTimestamp,
    countable: Callable[[bytes], bool],
) -> List[Tuple[int, datetime.datetime]]:
    """Return ``(offset, timestamp)`` for the lines that end the file.

    Return nothing if a record among them is undated: bounds do not exclude it.
    """
    window = _SEEK_WINDOW
    while True:
        begin = max(0, size - window)
        f.seek(max(0, begin - 1))
        if begin:
            f.readline()
        found = []
        while True:
            offset = f.tell()
            line = f.readline()
            if not line:
                break
            timestamp = timestamp_of(line)
            if timestamp is not None:
                found.append((offset, timestamp))
            elif countable(line):
                return []
        if found or not begin or window >= _TAIL_LIMIT:
            return found
        window *= 8


def _ordered(
    probes: List[Tuple[int, datetime.datetime]], skew: datetime.timedelta
) -> bool:
    latest: Optional[datetime.datetime] = None
    for _, timestamp in sorted(probes):
        if latest is not None and timestamp < latest - skew:
            return False
        latest = timestamp if latest is None else max(latest, timestamp)
    return True


def _has_lines(
    f: BinaryIO, start: int, end: int, countable: Callable[[bytes], bool], want: int
) -> bool:
    f.seek(start)
    while want > 0 and f.tell() < end:
        want -= countable(f.readline())
    return want <= 0


class FileResource:
    """Centralized, seekable, thread-safe access to a single JSONL file.

    The resource keeps one or more lightweight caches:

    - ``_count``: a line count, built by reading once without storing offsets.
    - ``_offsets`` and ``_objects``: per-line byte offsets and parsed objects,
      built lazily when indexed access or full iteration is requested.
    - ``_records``: mapped records, cached when a source asks for them.

    If the file changes (mtime or size), all caches are discarded and rebuilt
    on the next access. All cache mutations are protected by ``_lock``.
    """

    def __init__(self, path: Path):
        self.path = Path(path)
        self._lock = threading.Lock()
        self._count: Optional[int] = None
        self._offsets: List[int] = []
        self._objects: List[Optional[Dict[str, Any]]] = []
        self._records: List[Any] = []
        self._records_mapper_id: Optional[int] = None
        self._records_dirty = True
        self._mtime: Optional[float] = None
        self._size: Optional[int] = None
        self._set_stat()

    def _set_stat(self) -> None:
        try:
            st = self.path.stat()
            self._mtime = st.st_mtime
            self._size = st.st_size
        except (OSError, FileNotFoundError):
            self._mtime = None
            self._size = None

    def _is_dirty(self) -> bool:
        try:
            st = self.path.stat()
        except (OSError, FileNotFoundError):
            return True
        return st.st_mtime != self._mtime or st.st_size != self._size

    def _maybe_refresh(self) -> None:
        if not self._is_dirty():
            return
        with self._lock:
            if not self._is_dirty():
                return
            self._count = None
            self._offsets = []
            self._objects = []
            self._records = []
            self._records_dirty = True
            self._records_mapper_id = None
            self._set_stat()

    def count(self) -> int:
        """Return the number of non-empty JSONL lines (fast; no offsets stored)."""
        self._maybe_refresh()
        if self._count is None:
            n = 0
            try:
                with self.path.open("rb") as f:
                    for line in f:
                        if line.strip():
                            n += 1
            except (OSError, FileNotFoundError):
                pass
            with self._lock:
                self._count = n
        return self._count

    def _ensure_offsets(self) -> None:
        self._maybe_refresh()
        if self._offsets:
            return
        offsets: List[int] = []
        try:
            with self.path.open("rb") as f:
                offset = 0
                for line in f:
                    if line.strip():
                        offsets.append(offset)
                    offset += len(line)
        except (OSError, FileNotFoundError):
            pass
        with self._lock:
            self._offsets = offsets
            self._objects = [None] * len(offsets)
            if self._count is None:
                self._count = len(offsets)

    def _read_line(self, idx: int) -> bytes:
        self._ensure_offsets()
        if idx < 0 or idx >= len(self._offsets):
            raise IndexError(f"line index {idx} out of range")
        with self.path.open("rb") as f:
            f.seek(self._offsets[idx])
            return f.readline()

    def object(self, idx: int) -> Optional[Dict[str, Any]]:
        """Return the parsed JSON object at line index ``idx``."""
        self._ensure_offsets()
        if idx < 0 or idx >= len(self._objects):
            raise IndexError(f"object index {idx} out of range")
        obj = self._objects[idx]
        if obj is None:
            line = self._read_line(idx)
            try:
                obj = json.loads(line)
            except (json.JSONDecodeError, UnicodeDecodeError):
                obj = None
            with self._lock:
                self._objects[idx] = obj
        return obj

    def first_object(
        self,
        predicate: Optional[Callable[[Optional[Dict[str, Any]]], bool]] = None,
    ) -> Optional[Tuple[int, Optional[Dict[str, Any]]]]:
        """Return the first matching object and its index.

        If offsets are already known, use them. Otherwise, stream the file and
        avoid building the offset table so lightweight callers (e.g. ``ls``) do
        not pay the cost of full indexing.
        """
        self._maybe_refresh()
        if self._offsets:
            for i in range(len(self._offsets)):
                obj = self.object(i)
                if predicate is None or predicate(obj):
                    return i, obj
            return None

        idx = 0
        try:
            with self.path.open("rb") as f:
                for line in f:
                    if not line.strip():
                        continue
                    try:
                        obj = json.loads(line)
                    except (json.JSONDecodeError, UnicodeDecodeError):
                        obj = None
                    if predicate is None or predicate(obj):
                        return idx, obj
                    idx += 1
        except (OSError, FileNotFoundError):
            pass
        return None

    def last_object(
        self,
        predicate: Optional[Callable[[Optional[Dict[str, Any]]], bool]] = None,
    ) -> Optional[Tuple[int, Optional[Dict[str, Any]]]]:
        """Return the last matching object and its index."""
        self._ensure_offsets()
        for i in range(len(self._offsets) - 1, -1, -1):
            obj = self.object(i)
            if predicate is None or predicate(obj):
                return i, obj
        return None

    def iter_objects(
        self,
        start: int = 0,
        stop: Optional[int] = None,
    ) -> Iterator[Tuple[int, Optional[Dict[str, Any]]]]:
        """Iterate from ``start`` to ``stop`` (exclusive)."""
        self._ensure_offsets()
        stop = stop if stop is not None else len(self._offsets)
        with self.path.open("rb") as f:
            for idx in range(start, stop):
                if f.tell() != self._offsets[idx]:
                    f.seek(self._offsets[idx])
                line = f.readline()
                obj = self._objects[idx]
                if obj is None:
                    try:
                        obj = json.loads(line)
                    except (json.JSONDecodeError, UnicodeDecodeError):
                        obj = None
                    with self._lock:
                        self._objects[idx] = obj
                yield idx, obj

    def iter_records(
        self,
        mapper: Callable[[int, Optional[Dict[str, Any]]], Optional[Any]],
    ) -> Iterator[Any]:
        """Stream records from the file without building the offset index."""
        self._maybe_refresh()
        idx = 0
        try:
            with self.path.open("rb") as f:
                for line in f:
                    if not line.strip():
                        continue
                    try:
                        obj = json.loads(line)
                    except (json.JSONDecodeError, UnicodeDecodeError):
                        obj = None
                    rec = mapper(idx, obj)
                    if rec is not None:
                        yield rec
                    idx += 1
        except (OSError, FileNotFoundError):
            return

    @property
    def size(self) -> int:
        self._maybe_refresh()
        return self._size or 0

    def iter_records_from(
        self,
        mapper: Callable[[int, Optional[Dict[str, Any]]], Optional[Any]],
        start: int = 0,
    ) -> Iterator[Any]:
        """Like :meth:`iter_records` from line offset ``start``.

        ``mapper`` receives each line's byte offset, which does not depend on
        where reading began and does not change as the file is appended to.
        """
        self._maybe_refresh()
        offset = start
        try:
            with self.path.open("rb") as f:
                f.seek(start)
                for line in f:
                    if line.strip():
                        try:
                            obj = json.loads(line)
                        except (json.JSONDecodeError, UnicodeDecodeError):
                            obj = None
                        rec = mapper(offset, obj)
                        if rec is not None:
                            yield rec
                    offset += len(line)
        except (OSError, FileNotFoundError):
            return

    def seek_since(
        self,
        timestamp_of: LineTimestamp,
        target: datetime.datetime,
        *,
        skew: datetime.timedelta,
        context: int = 0,
        countable: Callable[[bytes], bool] = bytes.strip,
    ) -> Optional[int]:
        """Find where to read an append-only log for events from ``target`` on.

        Return ``None`` when the whole file is older than ``target``, otherwise
        a line offset that leaves a safety margin, and at least ``context``
        countable lines, before the first such event. Return ``0`` whenever a
        probe finds no timestamp or timestamps running backwards beyond ``skew``.
        """
        try:
            with self.path.open("rb") as f:
                size = os.fstat(f.fileno()).st_size
                head = _head_timestamp(f, timestamp_of)
                if head is None or head >= target:
                    return 0
                tail = _tail_timestamps(f, size, timestamp_of, countable)
                if not tail:
                    return 0
                probes = [(0, head), *tail]
                if max(timestamp for _, timestamp in tail) < target:
                    return None if _ordered(probes, skew) else 0

                low, high = 0, size
                while high - low > _SEEK_WINDOW:
                    middle = (low + high) // 2
                    f.seek(middle - 1)
                    f.readline()
                    start = f.tell()
                    line = f.readline() if start < high else b""
                    if not line.endswith(b"\n"):
                        high = middle
                        continue
                    timestamp = timestamp_of(line)
                    if timestamp is None:
                        return 0
                    probes.append((start, timestamp))
                    if timestamp < target:
                        low = f.tell()
                    else:
                        high = start
                if not _ordered(probes, skew):
                    return 0

                margin = _SEEK_MARGIN
                start = _line_start(f, low - margin)
                while start and not _has_lines(f, start, low, countable, context):
                    margin *= 4
                    start = _line_start(f, low - margin)
                return start
        except OSError:
            return 0

    def records(
        self,
        mapper: Callable[[int, Optional[Dict[str, Any]]], Optional[Any]],
    ) -> List[Any]:
        """Return all mapped records, caching when the file and mapper are stable."""
        self._ensure_offsets()
        mapper_id = id(mapper)
        if self._records_dirty or self._records_mapper_id != mapper_id:
            self._records = [rec for rec in self.iter_records(mapper) if rec is not None]
            with self._lock:
                self._records_mapper_id = mapper_id
                self._records_dirty = False
        return self._records


class ResourceManager:
    """Owns the lifetime of ``FileResource`` objects and a shared workqueue."""

    def __init__(self, queue: Optional[WorkQueue] = None):
        self._resources: Dict[Path, FileResource] = {}
        self._resources_lock = threading.Lock()
        self._queue = queue or get_workqueue()

    @property
    def queue(self) -> WorkQueue:
        return self._queue

    def open(self, path: Path) -> FileResource:
        """Return a ``FileResource``, refreshing it if the file changed."""
        path = Path(path)
        with self._resources_lock:
            existing = self._resources.get(path)
            if existing is not None and not existing._is_dirty():
                return existing
            resource = FileResource(path)
            self._resources[path] = resource
            return resource

    def map(
        self,
        fn: Callable[..., Any],
        iterable: Iterable[Any],
        *,
        chunksize: int = 1,
    ) -> Iterator[Any]:
        """Map ``fn`` over ``iterable`` using the shared workqueue."""
        return self._queue.map(fn, iterable, chunksize=chunksize)

    def submit(self, *args: Any, **kwargs: Any) -> Any:
        return self._queue.submit(*args, **kwargs)

    def clear(self) -> None:
        with self._resources_lock:
            self._resources.clear()


_MANAGER: Optional[ResourceManager] = None
_MANAGER_LOCK = threading.Lock()


def get_resource(path: Path) -> FileResource:
    return get_resource_manager().open(path)


def get_resource_manager() -> ResourceManager:
    """Return the process-global ``ResourceManager``."""
    global _MANAGER
    if _MANAGER is None:
        with _MANAGER_LOCK:
            if _MANAGER is None:
                _MANAGER = ResourceManager()
    return _MANAGER


def clear_resources() -> None:
    manager = get_resource_manager()
    manager.clear()
