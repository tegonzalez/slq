import datetime
from typing import List, Tuple

from ..pushdown import SQLBuilder, SQLColumn

EVENT_KINDS = ("user", "agent", "thinking", "tool_call", "tool_output", "meta", "other")

_BUBBLE_COMPOSER = "substr(k.key, 10, instr(substr(k.key, 10), ':') - 1)"
_BUBBLE_ID = (
    "COALESCE(json_extract(k.value, '$.bubbleId'), "
    f"substr(k.key, length({_BUBBLE_COMPOSER}) + 11))"
)
_BUBBLE_TYPE = "json_extract(k.value, '$.type')"
_WORKSPACE = "COALESCE(json_extract(h.value, '$.workspaceIdentifier.uri.fsPath'), '')"

# Sortable to the microsecond and signed, exactly as records read ``createdAt``.
_SORT_KEY = "slq_timestamp(json_extract(k.value, '$.createdAt'))"
# A header's ``lastUpdatedAt`` can trail its newest bubble by days, so ``--since``
# leaves this much room before skipping a composer.
_HEADER_LAG = datetime.timedelta(days=7)

_TIMESTAMP = (
    "CASE "
    "WHEN typeof(json_extract(k.value, '$.createdAt')) IN ('integer', 'real') "
    "THEN COALESCE(strftime('%Y-%m-%d %H:%M:%S', "
    "json_extract(k.value, '$.createdAt') / 1000.0, 'unixepoch'), '') "
    "ELSE COALESCE(strftime('%Y-%m-%d %H:%M:%S', "
    "datetime(json_extract(k.value, '$.createdAt'))), '') "
    "END"
)

_KIND = (
    f"CASE {_BUBBLE_TYPE} "
    "WHEN 1 THEN 'user' WHEN 2 THEN 'agent' ELSE 'other' END"
)

_ROLE = (
    f"CASE {_BUBBLE_TYPE} "
    "WHEN 1 THEN 'user' WHEN 2 THEN 'assistant' ELSE 'other' END"
)


def columns() -> SQLBuilder:
    """Return the SQL column mapping for the Cursor event query."""
    return SQLBuilder(
        {
            "tool": SQLColumn("'cursor'"),
            "session_id": SQLColumn(_BUBBLE_COMPOSER),
            "record_id": SQLColumn(_BUBBLE_ID),
            "parent_id": SQLColumn("''"),
            "timestamp": SQLColumn(f"substr({_SORT_KEY}, 1, 19)"),
            "end_timestamp": SQLColumn("''"),
            "kind": SQLColumn(_KIND),
            "role": SQLColumn(_ROLE),
            "rec_type": SQLColumn("'bubble'"),
            "subtype": SQLColumn("COALESCE(json_extract(h.value, '$.unifiedMode'), '')"),
            "content": SQLColumn("COALESCE(json_extract(k.value, '$.text'), '')"),
            "cwd": SQLColumn(_WORKSPACE),
            "project": SQLColumn(_WORKSPACE),
            "model": SQLColumn("COALESCE(json_extract(k.value, '$.modelType'), '')"),
            "record_count": SQLColumn("''"),
            "duration": SQLColumn(
                "COALESCE(CAST(CAST(json_extract(k.value, '$.turnDurationMs') "
                "AS REAL) / 1000.0 AS TEXT), '')"
            ),
        }
    )


def event_query(where: str) -> str:
    """Return the lazy composer-bounded Cursor event query for a store."""
    return (
        "SELECT k.key, k.value, h.value AS header_value "
        "FROM composerHeaders h "
        "JOIN cursorDiskKV k "
        "ON k.key >= 'bubbleId:' || h.composerId || ':' "
        "AND k.key < 'bubbleId:' || h.composerId || ';' "
        "WHERE 1 = 1 "
        f"AND ({where}) "
        f"ORDER BY h.rowid, {_TIMESTAMP}, k.key"
    )


def session_query() -> str:
    """Return the one Cursor session query for a store."""
    return (
        "SELECT h.*, "
        "(SELECT COUNT(*) FROM cursorDiskKV k "
        "WHERE k.key >= 'bubbleId:' || h.composerId || ':' "
        "AND k.key < 'bubbleId:' || h.composerId || ';') AS record_count "
        "FROM composerHeaders h ORDER BY h.createdAt, h.composerId"
    )


def source_event_query(where: str) -> str:
    """``event_query`` ordered by ``_SORT_KEY``, for connections that define it.

    ``event_query`` itself needs no ``slq_timestamp`` function, but its SQLite
    ordering is second-precise and reads only epoch milliseconds.
    """
    return event_query(where).replace(_TIMESTAMP, _SORT_KEY)


def header_filter(
    since: datetime.datetime, skew_seconds: float
) -> Tuple[str, List[str]]:
    """Predicate and parameters skipping composers last updated before ``since``.

    A header without a readable ``lastUpdatedAt`` is always kept.
    """
    lag = max(_HEADER_LAG, datetime.timedelta(seconds=skew_seconds))
    earliest = datetime.datetime.min.replace(tzinfo=datetime.timezone.utc)
    cutoff = since - min(lag, since - earliest)
    cutoff_key = cutoff.replace(tzinfo=None).isoformat(sep=" ", timespec="microseconds")
    return (
        "COALESCE(NULLIF(slq_timestamp(h.lastUpdatedAt), ''), ?) >= ?",
        [cutoff_key, cutoff_key],
    )
