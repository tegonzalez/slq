from collections import defaultdict, deque
from collections.abc import Iterable, Iterator
from itertools import groupby
from typing import Any

from .eval import evaluate
from .pushdown import EMPTY_TIME_BOUNDS, TimeBounds
from .schema import Record


def with_context(
    records: Iterable[Record],
    ast: Any,
    n: int,
    *,
    bounds: TimeBounds = EMPTY_TIME_BOUNDS,
) -> Iterator[Record]:
    """Apply time bounds to matches and emit their unfiltered session neighbors."""
    # JSONL files are read sequentially. Release their pending rows (including
    # potentially large session summaries) as soon as the file ends.
    def file_boundary(record: Record):
        return record.path if record.path and record.path.endswith(".jsonl") else None

    for _, stream in groupby(records, file_boundary):
        yield from _context_stream(stream, ast, n, bounds)


def _context_stream(
    records: Iterable[Record], ast: Any, n: int, bounds: TimeBounds
) -> Iterator[Record]:
    # A timestamp-ordered store can interleave several sessions. Keep only
    # unprinted predecessors and the number of successors still owed per stream.
    before = defaultdict(lambda: deque(maxlen=n))
    after = defaultdict(int)
    for record in records:
        key = (record.tool, record.path, record.session_id)
        matched = bounds.admits_timestamp(record.timestamp) and evaluate(record, ast)
        record.meta["_match"] = matched
        if matched:
            while before[key]:
                previous = before[key].popleft()
                previous.meta["context"] = "context"
                yield previous
            record.meta["context"] = "match"
            after[key] = n
        elif after[key]:
            record.meta["context"] = "context"
            after[key] -= 1
        else:
            before[key].append(record)
            continue
        yield record
