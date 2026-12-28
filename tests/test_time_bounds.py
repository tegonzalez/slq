import datetime as dt
import io
import json
import os
import sqlite3
from pathlib import Path
from threading import Thread

import pytest
from test_cursor_source import SESSION_ID, cursor_db  # noqa: F401 - pytest fixture
from test_devin_source import devin_db  # noqa: F401 - pytest fixture

from slq import cli
from slq.context import with_context
from slq.cursor import Cursor
from slq.pushdown import (
    EMPTY_TIME_BOUNDS,
    QueryRequest,
    SQLBuilder,
    SQLColumn,
    TimeBounds,
)
from slq.query import parse
from slq.resources import FileResource
from slq.schema import Record
from slq.sources import (
    _parse_timestamp,
    _sql_timestamp,
    _utc_timestamp,
    file_mtime_ns,
    mtime_may_match,
    sqlite_store_mtime_ns,
)
from slq.sources.claude import ClaudeSource
from slq.sources.codex import CodexSource
from slq.sources.cursor import CursorSource
from slq.sources.devin import DevinSource

START = dt.datetime(2026, 12, 20, tzinfo=dt.UTC)
END = dt.datetime(2026, 12, 27, 14, tzinfo=dt.UTC)
SECOND = dt.timedelta(seconds=1)
OLD = START - dt.timedelta(days=10)
WINDOW = TimeBounds(START, END)


def _ns(timestamp):
    return int(timestamp.timestamp() * 1_000_000_000)


def _touch(path, timestamp):
    os.utime(path, ns=(_ns(timestamp), _ns(timestamp)))


def test_utc_inclusive_bounds_and_sql():
    offset = dt.datetime.fromisoformat("2026-12-19T16:00:00-08:00")
    bounds = TimeBounds(offset, END.replace(tzinfo=None))
    assert bounds == WINDOW
    assert bounds.since.tzinfo is bounds.until.tzinfo is dt.UTC
    assert bounds.is_bounded and not EMPTY_TIME_BOUNDS.is_bounded
    assert bounds.admits_timestamp(START.replace(tzinfo=None))
    assert bounds.admits_timestamp(END)
    assert bounds.admits_timestamp(None)
    assert not bounds.admits_timestamp(None, allow_none=False)
    assert not bounds.admits_timestamp(START - SECOND)
    assert not bounds.admits_timestamp(END + SECOND)
    assert bounds.sql_iso_bounds() == ("2026-12-20 00:00:00", "2026-12-27 14:00:00")
    assert bounds.sql_iso_bounds(fmt="%H") == ("00", "14")
    assert bounds.sql_epoch_bounds() == (START.timestamp(), END.timestamp())
    assert bounds.sql_epoch_bounds(millis=True) == (
        START.timestamp() * 1000,
        END.timestamp() * 1000,
    )
    assert (
        EMPTY_TIME_BOUNDS.sql_iso_bounds()
        == EMPTY_TIME_BOUNDS.sql_epoch_bounds()
        == (None, None)
    )

    builder = SQLBuilder({"timestamp": SQLColumn("ts")})
    assert builder.build(None, offset, END) == builder.build(None, bounds=bounds)
    since_text, until_text = bounds.sql_iso_bounds()
    assert builder.build(None, bounds=bounds)[1] == [
        *[since_text] * 2,
        *[until_text] * 2,
    ]
    assert builder._format_dt(offset) == "2026-12-20 00:00:00"
    assert list(Cursor([Record(timestamp=offset)], since=START.replace(tzinfo=None)))


def test_request_and_env_compatibility():
    env = {"time_bounds": WINDOW, "since": OLD, "limit": 4}
    request = ClaudeSource().query_request(parse("/test/"), env)
    assert request.bounds is WINDOW
    assert (request.since, request.until, request.limit) == (START, END, 4)
    assert QueryRequest(None, None, START, END, 5).bounds == WINDOW
    assert QueryRequest.from_args(
        env={"since": START, "skew_seconds": 5}
    ).bounds == TimeBounds(START, skew_seconds=5)
    assert TimeBounds.from_env() == EMPTY_TIME_BOUNDS


def test_impossible_bounds_short_circuit(monkeypatch):
    bounds = TimeBounds(END, START)
    assert bounds.is_impossible
    assert not bounds.admits_timestamp(END)
    assert not bounds.overlaps_range(None, None)
    assert not bounds.admits_mtime_ns(None)
    assert not bounds.admits_start_date(2020)
    assert SQLBuilder({}).build(parse("/test/"), bounds=bounds) == ("0=1", [])

    def unexpected(*args):
        pytest.fail("impossible query checked storage")

    sources = [CodexSource(), ClaudeSource(), CursorSource(), DevinSource()]
    monkeypatch.setattr(cli, "SOURCES", sources)
    env = {"time_bounds": bounds}
    ast = parse("/test/")
    for source in sources:
        monkeypatch.setattr(source, "admitted_paths", unexpected)
        assert list(source.records(ast, env)) == []
    assert list(cli._collect_records(ast, env)) == []


def test_conservative_storage_bounds(tmp_path):
    assert WINDOW.admits_mtime_ns(None)
    assert WINDOW.admits_file(tmp_path / "missing")
    assert WINDOW.admits_mtime_ns(_ns(START - 30 * SECOND))
    assert WINDOW.admits_mtime_ns(_ns(START - 60 * SECOND))
    assert not mtime_may_match(_ns(START - 120 * SECOND), WINDOW)
    assert not TimeBounds(START, skew_seconds=0).admits_mtime_ns(_ns(START) - 1)
    assert WINDOW.admits_mtime_ns(_ns(END + SECOND))
    assert WINDOW.overlaps_range(None, START)
    assert WINDOW.overlaps_range(END, None)
    assert not WINDOW.overlaps_range(None, START - SECOND)
    assert not WINDOW.overlaps_range(END + SECOND, None)
    assert WINDOW.admits_start_date(2020)
    assert not WINDOW.admits_start_date(2027)
    cutoff = END.replace(hour=10)
    assert TimeBounds(until=cutoff).admits_start_date(2026, 12, 28)
    assert not TimeBounds(until=cutoff - SECOND).admits_start_date(2026, 12, 28)


@pytest.mark.parametrize("sign", [1, -1])
def test_nanosecond_epoch(sign):
    value = sign * 1798018357658130000
    expected = dt.datetime.fromtimestamp(sign * 1798018357.658130, dt.UTC)
    assert _parse_timestamp(value) == Record(timestamp=value).timestamp == expected


def test_sqlite_wal_mtime(tmp_path):
    db = tmp_path / "sessions.db"
    wal = tmp_path / "sessions.db-wal"
    assert sqlite_store_mtime_ns(db) is None
    db.touch()
    _touch(db, OLD)
    assert sqlite_store_mtime_ns(db) == _ns(OLD)
    wal.touch()
    _touch(wal, END)
    assert file_mtime_ns(db) == _ns(OLD)
    assert sqlite_store_mtime_ns(db) == _ns(END)
    assert mtime_may_match(sqlite_store_mtime_ns(db), WINDOW)


def _log(path, *events, mtime=END):
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = [
        {"role": "user", "timestamp": t.isoformat(), "content": v} for t, v in events
    ]
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))
    _touch(path, mtime)


def _query(monkeypatch, source, expression, *options):
    monkeypatch.setattr(cli, "SOURCES", [source])
    out = io.StringIO()
    args = [expression, "-f", "json", "-F", "content", *options]
    assert cli.main(args, out=out) == 0
    return [json.loads(line) for line in out.getvalue().splitlines()]


@pytest.fixture
def opened(monkeypatch):
    calls = []
    original = Path.open

    def spy(path, mode="r", *args, **kwargs):
        if "r" in mode and path.suffix in {".json", ".jsonl"}:
            calls.append(path)
        return original(path, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", spy)
    return calls


@pytest.mark.parametrize("adapter", [CodexSource, ClaudeSource])
def test_since_opens_only_two_recent_files(adapter, tmp_path, opened, monkeypatch):
    base = tmp_path / "projects"
    folder = base / "project"
    for i in range(100):
        _log(folder / f"old-{i}.jsonl", (OLD, "old"), mtime=OLD)
    recent = [folder / f"new-{i}.jsonl" for i in range(2)]
    for path in recent:
        _log(path, (START, "new"), mtime=START)
    rows = _query(
        monkeypatch, adapter([base]), ":kind/user/", "--since", START.isoformat()
    )
    assert rows == [{"content": "new"}] * 2
    assert opened == recent


@pytest.mark.parametrize("adapter", [CodexSource, ClaudeSource])
def test_disable_mtime_and_skip_non_objects(adapter, tmp_path):
    path = tmp_path / "project" / "session.jsonl"
    _log(path, (END, "restored"))
    path.write_text('["unexpected"]\n42\n' + path.read_text())
    _touch(path, OLD)
    source = adapter([tmp_path])
    env = {"time_bounds": WINDOW, "disable_mtime_prune": True}
    assert [r.content for r in source.records(parse(":kind/user/"), env)] == [
        "restored"
    ]


@pytest.mark.parametrize(
    ("expression", "options"),
    [
        (":kind/user/", ["--since", "2026-12-20"]),
        (":kind/user/:timestamp/2026-12-27/", []),
        (":kind/user/:timestamp/2026-12-27 14:/", []),
    ],
)
def test_codex_resumed_rollout(tmp_path, monkeypatch, expression, options):
    path = tmp_path / "2026/08/10/rollout-resumed.jsonl"
    _log(path, (dt.datetime(2026, 8, 10, tzinfo=dt.UTC), "first"), (END, "resumed"))
    assert _query(monkeypatch, CodexSource([tmp_path]), expression, *options) == [
        {"content": "resumed"}
    ]


@pytest.mark.parametrize("adapter", [CodexSource, ClaudeSource])
def test_until_keeps_active_files(adapter, tmp_path, monkeypatch):
    path = tmp_path / "project/session.jsonl"
    _log(path, (START, "at cutoff"), (END, "later"))
    assert _query(
        monkeypatch, adapter([tmp_path]), ":kind/user/", "--until", START.isoformat()
    ) == [{"content": "at cutoff"}]


def test_codex_until_skips_only_valid_future_dates(tmp_path, opened):
    future = tmp_path / "2027/01/01/future.jsonl"
    unknown = tmp_path / "2027/02/30/unknown.jsonl"
    _log(future, (END, "future"))
    _log(unknown, (START, "unknown"))
    list(CodexSource([tmp_path]).records(parse(":kind/user/"), {"until": END}))
    assert opened == [unknown]


def test_claude_loads_sidecars_only_for_survivors(tmp_path, opened):
    base = tmp_path / "projects"
    path = base / "project/session.jsonl"
    sidecar = tmp_path / "sessions/metadata.json"
    sidecar.parent.mkdir()
    sidecar.write_text(
        json.dumps({"sessionId": "session", "startedAt": END.isoformat()})
    )
    _log(path, (END, "late"), mtime=OLD)
    source = ClaudeSource([base])
    assert list(source.records(parse("/late/"), {"since": START})) == []
    assert list(source.records(parse(":project/other/"))) == []
    assert list(source.records(parse(":session_id/other/"))) == []
    assert opened == []
    bounds = TimeBounds(until=START)
    records = source.records(parse("/late/"), {"time_bounds": bounds})
    assert list(Cursor(records, ast=parse("/late/"), bounds=bounds)) == []
    assert opened == [sidecar, path]


@pytest.mark.parametrize(
    ("flag", "timestamps", "expected"),
    [
        ("--since", [START - SECOND, START, END], ["before", "hit", "after"]),
        ("--since", [OLD, START - SECOND, START], []),
        ("--until", [OLD, START, END], ["before", "hit", "after"]),
        ("--until", [START, START + SECOND, END], []),
    ],
)
def test_context_filters_matches_only(
    tmp_path, monkeypatch, flag, timestamps, expected
):
    _log(
        tmp_path / "a.jsonl", *zip(timestamps, ["before", "hit", "after"], strict=True)
    )
    rows = _query(
        monkeypatch,
        CodexSource([tmp_path]),
        ":kind/user/ /hit/",
        "-C1",
        flag,
        START.isoformat(),
    )
    assert [r["content"] for r in rows] == expected
    if expected:
        assert [r["context"] for r in rows] == ["context", "match", "context"]


def test_context_isolated_per_interleaved_stream_and_overlapping_matches():
    events = [
        Record(tool=tool, session_id=sid, content=text)
        for tool, sid, text in [
            ("a", "one", "before"),
            ("a", "two", "unrelated"),
            ("a", "one", "hit 1"),
            ("a", "one", "hit 2"),
            ("b", "one", "unrelated"),
            ("a", "one", "after"),
        ]
    ]
    rows = list(with_context(events, parse("/hit/"), 1))
    assert [r.content for r in rows] == ["before", "hit 1", "hit 2", "after"]
    assert [r.meta["context"] for r in rows] == ["context", "match", "match", "context"]


@pytest.mark.parametrize(
    ("adapter", "fixture", "since", "match", "prior"),
    [
        (
            CursorSource,
            "cursor_db",
            "2026-08-29T20:00:02-08:00",
            "response",
            "cursor fixture request",
        ),
        (
            DevinSource,
            "devin_db",
            "2026-08-21T14:31:41-08:00",
            "hi there",
            "hello world",
        ),
    ],
)
def test_sqlite_time_pushdown_preserves_context(
    request, monkeypatch, adapter, fixture, since, match, prior
):
    source = adapter([request.getfixturevalue(fixture)])
    bounds = TimeBounds(since=dt.datetime.fromisoformat(since))
    assert not list(source.records(parse(":kind/user/"), {"time_bounds": bounds}))
    rows = _query(
        monkeypatch, source, f":kind/agent/ /{match}/", "--since", since, "-C1"
    )
    assert rows[0] == {"content": prior, "context": "context"}
    assert rows[1]["context"] == "match" and match in rows[1]["content"]


def test_devin_corrupt_database_does_not_hang(tmp_path):
    db = tmp_path / "sessions.db"
    db.write_bytes(b"corrupt sqlite database")
    errors = []

    def consume():
        try:
            list(DevinSource([db]).records(parse(":kind/user/")))
        except sqlite3.DatabaseError as exc:
            errors.append(exc)

    consumer = Thread(target=consume, daemon=True)
    consumer.start()
    consumer.join(timeout=5)
    assert not consumer.is_alive(), "stream never signaled completion"
    assert len(errors) == 1


def test_claude_until_ignores_a_resumed_sidecar_start(tmp_path, monkeypatch):
    base = tmp_path / "projects"
    _log(base / "project/session.jsonl", (OLD, "before resume"), (END, "after"))
    sidecar = tmp_path / "sessions/1234.json"
    sidecar.parent.mkdir()
    sidecar.write_text(
        json.dumps({"sessionId": "session", "startedAt": END.isoformat()})
    )
    rows = _query(
        monkeypatch,
        ClaudeSource([base]),
        ":kind/user/",
        "--until",
        START.isoformat(),
    )
    assert rows == [{"content": "before resume"}]


# -- Devin session aggregates -------------------------------------------------

_DEVIN_SINCE = "2026-08-21T22:31:41+00:00"
_DEVIN_UNTIL = "2026-08-21T22:31:42+00:00"


@pytest.fixture
def devin(request):
    return request.getfixturevalue("devin_db")


@pytest.fixture
def cursor_store(request):
    return request.getfixturevalue("cursor_db")


def _devin_rows(monkeypatch, path, *arguments):
    monkeypatch.setattr(cli, "SOURCES", [DevinSource([path])])
    out = io.StringIO()
    argv = [*arguments, "-f", "json"]
    fields = "kind,record_id,record_count,end_timestamp,content"
    assert cli.main([*argv, "-F", fields], out=out) == 0
    return [json.loads(line) for line in out.getvalue().splitlines()]


@pytest.mark.parametrize("context", [[], ["-C1"]])
@pytest.mark.parametrize(
    "arguments",
    [
        [":kind/session/", "--until", _DEVIN_UNTIL],
        [":kind/session|user/ /hello world|Test Session/"],
    ],
)
def test_devin_session_aggregates_every_event(
    devin, monkeypatch, arguments, context
):
    rows = _devin_rows(monkeypatch, devin, *arguments, *context)
    [session] = [r for r in rows if r["kind"] == "session"]
    assert int(session["record_count"]) == 4
    assert session["end_timestamp"] == "2026-08-21 22:31:43"


@pytest.mark.parametrize(
    "arguments",
    [
        [":kind/session/"],
        [":kind/session/", "--since", _DEVIN_SINCE],
        [":kind/session/", "--until", _DEVIN_UNTIL],
        ["/hi there/", "--since", _DEVIN_SINCE],
        ["/hello world/", "--until", _DEVIN_UNTIL],
        ["! /hello/", "--since", _DEVIN_SINCE],
        [":session_id/test/ /contents/"],
    ],
)
def test_devin_context_keeps_the_same_matches(devin, monkeypatch, arguments):
    plain = _devin_rows(monkeypatch, devin, *arguments)
    framed = _devin_rows(monkeypatch, devin, *arguments, "-C1")
    monkeypatch.setattr(cli, "SOURCES", [DevinSource([devin])])
    out = io.StringIO()
    fields = "record_id,kind"
    assert cli.main([*arguments, "-C1", "-f", "json", "-F", fields], out=out) == 0
    matched = {
        row["record_id"]
        for row in map(json.loads, out.getvalue().splitlines())
        if row["context"] == "match"
    }
    assert matched == {row["record_id"] for row in plain}
    assert {row["record_id"] for row in plain} <= {row["record_id"] for row in framed}


def test_devin_session_scope_skips_other_and_out_of_bounds_sessions(devin):
    source = DevinSource([devin])
    assert not list(source.records(parse(":session_id/absent/")))
    later = {"time_bounds": TimeBounds(since=END)}
    assert not list(source.records(parse(":kind/session/"), later))


# -- SQLite timestamps ----------------------------------------------------------


@pytest.mark.parametrize(
    "value",
    [
        1_798_018_357,
        1_798_018_357_658,
        1_798_018_357_658_130_000,
        "2026-12-22T23:32:37.658-08:00",
        1_798_018_357_999_900_000,
        1_798_018_357_999.9,
        -1_798_018_357_999_900_000,
        -5_000_000_000_500,
        -0.5,
        "2026-12-23T09:32:37.999900Z",
        None,
        "not a time",
    ],
)
def test_sql_timestamp_matches_record_parsing(value):
    with sqlite3.connect(":memory:") as db:
        db.create_function("slq_timestamp", 1, _sql_timestamp)
        [(key,)] = db.execute("SELECT slq_timestamp(?)", (value,))
    parsed = _parse_timestamp(value)
    if parsed is None:
        assert key == ""
        return
    utc = parsed.astimezone(dt.UTC)
    assert key == utc.strftime("%Y-%m-%d %H:%M:%S.%f")


@pytest.mark.parametrize("value", [1e300, float("inf"), "0001-01-01T00:00:00+05:00"])
def test_sql_timestamp_treats_unrepresentable_values_as_undated(value):
    assert _utc_timestamp(value) is None
    assert _sql_timestamp(value) == ""


def _ns_and_undated(created):
    return [("dated", {"created": created}), ("undated", {})]


@pytest.mark.parametrize("flag", ["--since", "--until"])
def test_devin_admits_nanosecond_and_undated_events(devin, monkeypatch, flag):
    with sqlite3.connect(devin) as db:
        db.execute("DELETE FROM message_nodes")
        for node, (text, when) in enumerate(_ns_and_undated(_ns(START))):
            metadata = {"created_at": when["created"]} if when else {}
            chat = {"role": "user", "content": text, "metadata": metadata}
            db.execute(
                "INSERT INTO message_nodes (session_id, node_id, chat_message) "
                "VALUES ('test-session', ?, ?)",
                (node, json.dumps(chat)),
            )
    rows = _query(
        monkeypatch,
        DevinSource([devin]),
        ":kind/user/",
        flag,
        START.isoformat(),
    )
    assert sorted(row["content"] for row in rows) == ["dated", "undated"]


@pytest.mark.parametrize("flag", ["--since", "--until"])
def test_cursor_admits_nanosecond_and_undated_events(cursor_store, monkeypatch, flag):
    with sqlite3.connect(cursor_store) as db:
        db.execute("DELETE FROM cursorDiskKV")
        db.execute("UPDATE composerHeaders SET lastUpdatedAt = ?", (_ns(START),))
        for text, when in _ns_and_undated(_ns(START)):
            bubble = {"type": 1, "text": text}
            if when:
                bubble["createdAt"] = when["created"]
            db.execute(
                "INSERT INTO cursorDiskKV (key, value) VALUES (?, ?)",
                (f"bubbleId:{SESSION_ID}:{text}", json.dumps(bubble)),
            )
    rows = _query(
        monkeypatch,
        CursorSource([cursor_store]),
        ":kind/user/",
        flag,
        START.isoformat(),
    )
    assert sorted(row["content"] for row in rows) == ["dated", "undated"]


# 2026-12-23 09:32:37.999900 UTC, which SQLite date functions round up to :38.
_LATE_NS = 1_798_018_357_999_900_000
_UNTIL = ["--until", "2026-12-23T09:32:37.999900Z"]
_IN_SECOND = ":kind/user/ :timestamp/09:32:37/"


def _store_events(name, path, events):
    """Replace a database fixture's events with ``(content, created)`` user turns."""
    with sqlite3.connect(path) as db:
        db.execute(
            "DELETE FROM message_nodes"
            if name == "devin"
            else "DELETE FROM cursorDiskKV"
        )
        for node, (content, created) in enumerate(events):
            if name == "devin":
                chat = {
                    "role": "user",
                    "content": content,
                    "metadata": {"created_at": created},
                }
                db.execute(
                    "INSERT INTO message_nodes (session_id, node_id, chat_message) "
                    "VALUES ('test-session', ?, ?)",
                    (node, json.dumps(chat)),
                )
            else:
                bubble = {"type": 1, "text": content, "createdAt": created}
                db.execute(
                    "INSERT INTO cursorDiskKV (key, value) VALUES (?, ?)",
                    (f"bubbleId:{SESSION_ID}:{content}", json.dumps(bubble)),
                )


@pytest.mark.parametrize("name", ["devin", "cursor"])
@pytest.mark.parametrize(
    ("created", "expression", "options"),
    [
        (_LATE_NS, ":kind/user/", _UNTIL),
        (_LATE_NS, _IN_SECOND, []),
        (_LATE_NS / 1_000_000, ":kind/user/", _UNTIL),
        (_LATE_NS / 1_000_000, _IN_SECOND, []),
        ("2026-12-23T01:32:37.999900-08:00", ":kind/user/", _UNTIL),
        ("2026-12-23T01:32:37.999900-08:00", _IN_SECOND, []),
        (-_LATE_NS, ":kind/user/ :timestamp/1913-01-09 14:27:22/", []),
        (-5_000_000_000_500, ":kind/user/ :timestamp/1811-07-23 15:06:39/", []),
        (-5_000_000_000_500, ":kind/user/", ["--until", "1811-07-24"]),
    ],
)
def test_sql_pushdown_reads_timestamps_as_records_do(
    request, monkeypatch, name, created, expression, options
):
    path = request.getfixturevalue(f"{name}_db")
    # The second event sits just past the second under test and must stay out.
    later = 1_798_018_358_000_900_000
    _store_events(name, path, [("wanted", created), ("later", later)])
    source = {"devin": DevinSource, "cursor": CursorSource}[name]([path])
    rows = _query(monkeypatch, source, expression, *options)
    assert [row["content"] for row in rows] == ["wanted"]


def _cursor_rows(path, bubbles, **headers):
    """Write a store of ``(composer, content, created)`` bubbles.

    ``headers`` maps a composer to its ``lastUpdatedAt``; rowids follow its order.
    """
    with sqlite3.connect(path) as db:
        db.execute(
            "CREATE TABLE composerHeaders (composerId TEXT PRIMARY KEY, "
            "lastUpdatedAt INTEGER, value TEXT)"
        )
        db.execute("CREATE TABLE cursorDiskKV (key TEXT UNIQUE, value BLOB)")
        db.executemany(
            "INSERT INTO composerHeaders VALUES (?, ?, '{}')", headers.items()
        )
        db.executemany(
            "INSERT INTO cursorDiskKV VALUES (?, ?)",
            [
                (
                    f"bubbleId:{composer}:{content}",
                    json.dumps({"type": 1, "text": content, "createdAt": created}),
                )
                for composer, content, created in bubbles
            ],
        )
    return CursorSource([path])


def test_cursor_orders_events_as_their_records_do(tmp_path):
    # Key order is the reverse of time order wherever two events are close.
    stamps = {
        "a-1913": -1_798_018_357_999_900_000,
        "b-1811": -5_000_000_000_500,
        "c-later": 1_798_018_358_000_100_000,
        "d-earlier": _LATE_NS,
        "e-iso": "2026-12-23T09:32:37.999950Z",
        "f-undated": None,
    }
    source = _cursor_rows(
        tmp_path / "state.vscdb",
        [("one", content, created) for content, created in stamps.items()],
        one=None,
    )
    records = list(source.records(parse(":kind/user/")))
    assert [record.content for record in records] == [
        "f-undated",
        "b-1811",
        "a-1913",
        "d-earlier",
        "e-iso",
        "c-later",
    ]
    dated = [record.timestamp for record in records[1:]]
    assert dated == sorted(dated)


def test_cursor_since_skips_only_composers_stale_beyond_the_header_lag(tmp_path):
    day = dt.timedelta(days=1)

    def millis(moment):
        return int(moment.timestamp() * 1000)

    headers = {
        "stale": millis(START - 8 * day),
        "lagging": millis(START - 6 * day),
        "missing": None,
        "text": "not a time",
        "huge": 1e300,
    }
    source = _cursor_rows(
        tmp_path / "state.vscdb",
        [(composer, composer, START.isoformat()) for composer in headers],
        **headers,
    )
    for context in (0, 1):
        env = {"since": START, "context": context}
        records = source.records(parse(":kind/user/"), env)
        assert sorted(record.content for record in records) == [
            "huge",
            "lagging",
            "missing",
            "text",
        ]
    assert len(list(source.records(parse(":kind/user/")))) == len(headers)


def test_cursor_since_stays_within_a_bounded_sqlite_budget(tmp_path):
    # Many old bubbles ahead of the recent one in composer order.
    old = int((START - dt.timedelta(days=30)).timestamp() * 1000)
    stale = {f"stale-{n}": old for n in range(10)}
    bubbles = [
        (composer, f"old-{n}", old) for composer in stale for n in range(500)
    ]
    path = tmp_path / "state.vscdb"
    _cursor_rows(
        path,
        [*bubbles, ("recent", "new", _ns(START))],
        **stale,
        recent=_ns(START) // 1_000_000,
    )
    progress = []

    class CountingCursorSource(CursorSource):
        async def _init_db(self, db):
            await super()._init_db(db)
            await db.set_progress_handler(lambda: progress.append(1), 1_000)
            return db

    source = CountingCursorSource([path])
    records = list(source.records(parse(":kind/user/"), {"since": START}))
    assert [record.content for record in records] == ["new"]
    assert len(progress) < 70


def test_cursor_reads_unrepresentable_numbers_as_undated(tmp_path):
    source = _cursor_rows(
        tmp_path / "state.vscdb", [("one", "huge", 1e300)], one=1e300
    )
    with sqlite3.connect(tmp_path / "state.vscdb") as db:
        db.execute("ALTER TABLE composerHeaders ADD createdAt")
        db.execute("ALTER TABLE composerHeaders ADD isArchived")
        db.execute("ALTER TABLE composerHeaders ADD isSubagent")
        db.execute("UPDATE composerHeaders SET createdAt = 1e300")
    [event] = source.records(parse(":kind/user/"), {"since": START})
    assert (event.content, event.timestamp) == ("huge", None)
    [session] = source.sessions()
    assert session.timestamp is session.end_timestamp is None
    assert session.duration is None


# -- Codex ordering and since-seek ----------------------------------------------

_FIRST = dt.datetime(2026, 12, 1, tzinfo=dt.UTC)
_ROLLOUT = "2026/12/01/rollout-big.jsonl"
_LINES = 3000


def _at(line):
    return _FIRST + line * dt.timedelta(minutes=1)


def _rollout(path, *, stamp=_at, padding=2000, lines=_LINES):
    """Write a multi-megabyte rollout whose line ``n`` is stamped ``stamp(n)``."""
    path.parent.mkdir(parents=True, exist_ok=True)
    meta = {"type": "session_meta", "payload": {"cwd": "/work"}}
    rows = [{"timestamp": _FIRST.isoformat(), **meta}]
    for n in range(1, lines):
        payload = {
            "type": "message",
            "role": "user" if n % 2 else "assistant",
            "content": f"line {n} " + "x" * padding,
        }
        if n % 7 == 0:
            payload["id"] = f"message-{n}"
        row = {"type": "response_item", "payload": payload}
        if stamp(n) is not None:
            row = {"timestamp": stamp(n).isoformat(), **row}
        rows.append(row)
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))
    _touch(path, END)
    return path


@pytest.fixture
def seeks(monkeypatch):
    offsets = []
    original = FileResource.seek_since

    def spy(self, *args, **kwargs):
        offsets.append(original(self, *args, **kwargs))
        return offsets[-1]

    monkeypatch.setattr(FileResource, "seek_since", spy)
    return offsets


def _scan(root, expression, *, full, context=0, **bounds):
    """Rows the CLI pipeline yields, seeking unless ``full`` reads from byte 0."""
    ast = parse(expression)
    window = TimeBounds(**bounds)
    env = {"time_bounds": window, "context": context, "disable_mtime_prune": full}
    records = CodexSource([root]).records(ast, env)
    if context:
        rows = with_context(records, ast, context, bounds=window)
    else:
        rows = Cursor(records, ast=ast, bounds=window)
    return [
        (r.record_id, r.timestamp, r.content, r.meta.get("context")) for r in rows
    ]


@pytest.mark.parametrize("context", [0, 1])
@pytest.mark.parametrize(
    "since",
    [
        _at(2000),
        _at(2000) - SECOND,
        _at(2000) + SECOND,
        _at(_LINES - 1),
        _at(1),
        _FIRST - SECOND,
    ],
    ids=["exact", "just-before", "just-after", "last", "first", "before-file"],
)
def test_codex_seek_matches_a_full_scan(tmp_path, seeks, since, context):
    path = _rollout(tmp_path / _ROLLOUT)
    assert path.stat().st_size > 4_000_000
    arguments = {"context": context, "since": since}
    full = _scan(tmp_path, ":kind/user/", full=True, **arguments)
    assert seeks == []
    assert _scan(tmp_path, ":kind/user/", full=False, **arguments) == full
    assert full
    [offset] = seeks
    if since >= _at(2000) - SECOND:
        assert offset > path.stat().st_size // 3
    else:
        assert offset == 0 or since == _at(1)


def test_codex_seek_keeps_context_wider_than_the_margin(tmp_path, seeks):
    _rollout(tmp_path / _ROLLOUT, padding=200_000, lines=60)
    arguments = {"context": 4, "since": _at(50)}
    events = ":kind/user|agent/ /line 50 /"
    full = _scan(tmp_path, events, full=True, **arguments)
    assert [row[3] for row in full] == ["context"] * 4 + ["match"] + ["context"] * 4
    assert _scan(tmp_path, events, full=False, **arguments) == full
    assert seeks[-1] is not None and seeks[-1] > 0


@pytest.mark.parametrize(
    "stamp",
    [
        lambda n: _at(5000 + n) if 1000 <= n < 2000 else _at(n),
        lambda n: None if 1000 <= n < 2000 else _at(n),
    ],
    ids=["backwards", "undated"],
)
def test_codex_seek_falls_back_on_untrusted_timestamps(tmp_path, seeks, stamp):
    _rollout(tmp_path / _ROLLOUT, stamp=stamp)
    full = _scan(tmp_path, ":kind/user/", full=True, since=_at(2500))
    assert _scan(tmp_path, ":kind/user/", full=False, since=_at(2500)) == full
    assert seeks == [0]


def test_codex_seek_skips_a_recently_touched_old_rollout(tmp_path, seeks):
    _rollout(tmp_path / _ROLLOUT)
    assert _scan(tmp_path, ":kind/user/", full=False, since=_at(_LINES + 10)) == []
    assert seeks == [None]


def test_codex_seek_reads_an_unterminated_final_line(tmp_path, seeks):
    path = _rollout(tmp_path / _ROLLOUT)
    payload = {"type": "message", "role": "user", "content": "newest"}
    row = {"timestamp": _at(_LINES + 100).isoformat(), "payload": payload}
    with path.open("a") as f:
        f.write(json.dumps(row))
    rows = _scan(tmp_path, ":kind/user/", full=False, since=_at(_LINES + 50))
    assert [row[2] for row in rows] == ["newest"]
    assert seeks[0] > 0


def _append(path, text):
    with path.open("a") as f:
        f.write(text)


_UNDATED = json.dumps(
    {"payload": {"type": "message", "role": "user", "content": "undated"}}
)


@pytest.mark.parametrize("dated_after", [False, True], ids=["last", "before-last"])
def test_codex_seek_reads_an_undated_record_after_old_ones(
    tmp_path, seeks, dated_after
):
    path = _rollout(tmp_path / _ROLLOUT)
    _append(path, _UNDATED + "\n")
    if dated_after:
        row = {"timestamp": _at(_LINES).isoformat(), "payload": {"type": "other"}}
        _append(path, json.dumps(row) + "\n")
    arguments = {"since": _at(_LINES + 10)}
    full = _scan(tmp_path, ":kind/user/", full=True, **arguments)
    assert [row[2] for row in full] == ["undated"]
    assert _scan(tmp_path, ":kind/user/", full=False, **arguments) == full
    assert seeks == [0]


def test_codex_seek_ignores_a_half_written_final_line(tmp_path, seeks):
    path = _rollout(tmp_path / _ROLLOUT)
    _append(path, _UNDATED[:30])
    assert _scan(tmp_path, ":kind/user/", full=False, since=_at(_LINES + 10)) == []
    assert seeks == [None]


@pytest.mark.parametrize(
    "since", ["0001-01-01", "0001-01-01T00:00:30Z"], ids=["minimum", "within-skew"]
)
def test_codex_since_the_earliest_date(tmp_path, monkeypatch, seeks, since):
    _rollout(tmp_path / _ROLLOUT)
    source = CodexSource([tmp_path])
    rows = _query(monkeypatch, source, ":kind/user/ /line 1 /", "--since", since)
    assert [row["content"].split()[:2] for row in rows] == [["line", "1"]]
    assert seeks == [0]


def test_codex_seek_serves_queries_that_allow_session_rows(tmp_path, seeks):
    _rollout(tmp_path / _ROLLOUT)
    full = _scan(tmp_path, "/line 2999 /", full=True, since=_at(2000))
    assert _scan(tmp_path, "/line 2999 /", full=False, since=_at(2000)) == full
    assert len(full) == 1 and seeks[0] > 0
    seeks.clear()
    assert _scan(tmp_path, ":kind/session/", full=False, since=_at(2000)) == []
    assert seeks == []
    # A session that starts inside the bounds still needs every one of its rows.
    [session] = _scan(tmp_path, ":kind/session/", full=False, since=_FIRST)
    assert session[2].startswith("line 1 ") and seeks == []


def test_codex_generated_ids_do_not_depend_on_where_reading_began(tmp_path):
    _rollout(tmp_path / _ROLLOUT)
    everything = {row[2]: row[0] for row in _scan(tmp_path, ":kind/user/", full=False)}
    recent = _scan(tmp_path, ":kind/user/", full=False, since=_at(2900))
    assert recent and all(everything[content] == rid for rid, _, content, _ in recent)
    assert len(set(everything.values())) == len(everything)


@pytest.mark.parametrize(
    ("options", "expected"),
    [
        (["-n", "1"], ["newer"]),
        (["--since", "2026-12-01"], ["newer", "older"]),
        ([], ["older", "newer"]),
    ],
)
def test_codex_reads_newest_writes_first_when_narrowed(
    tmp_path, monkeypatch, options, expected
):
    _log(tmp_path / "2026/12/20/a.jsonl", (START, "older"), mtime=START)
    _log(tmp_path / "2026/12/21/b.jsonl", (START, "newer"), mtime=END)
    rows = _query(monkeypatch, CodexSource([tmp_path]), ":kind/user/", *options)
    assert [row["content"] for row in rows] == expected
