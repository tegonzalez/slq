import datetime
import io
import json
import os
import shutil
import sqlite3
import urllib.parse
from pathlib import Path

import pytest

import slq.cli as cli
from slq.cursor import Cursor
from slq.pushdown import TimeBounds
from slq.query import parse
from slq.sources import antigravity
from slq.sources.antigravity import AntigravitySource

UTC = datetime.timezone.utc
NOW = "2026-09-01 12:00:00.123456+00:00"
ZERO = "0001-01-01 00:00:00+00:00"
OLD_EPOCH = datetime.datetime(2020, 1, 1, tzinfo=UTC).timestamp()

COLUMNS = (
    "conversation_id TEXT PRIMARY KEY, title TEXT, preview TEXT, "
    "step_count INTEGER, last_modified_time TEXT, workspace_uris TEXT, "
    "status TEXT, source TEXT, project_id TEXT, agent_name TEXT, "
    "parent_conversation_id TEXT, nesting_depth INTEGER, not_fully_idle INTEGER, "
    "killed INTEGER, last_user_input_time TEXT, last_user_input_step_index INTEGER, "
    "app_data_dir TEXT, raw_summary BLOB, group_id TEXT"
)


def uid(n: int) -> str:
    return f"{n:08d}-1111-2222-3333-{n:012d}"


def at(second: int = 0, day: str = "2026-09-01") -> str:
    return f"{day}T10:00:{second:02d}Z"


@pytest.fixture(autouse=True)
def isolated_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("ANTIGRAVITY_DIR", raising=False)
    monkeypatch.delenv("ORCA_AGY_SESSIONS_DIR", raising=False)
    return home


def make_db(store: Path, *rows: dict, wal: bool = False) -> Path:
    store.mkdir(parents=True, exist_ok=True)
    db = store / "conversation_summaries.db"
    conn = sqlite3.connect(db)
    if wal:
        conn.execute("PRAGMA journal_mode=WAL")
    conn.execute(f"CREATE TABLE IF NOT EXISTS conversation_summaries ({COLUMNS})")
    for row in rows:
        insert(conn, **row)
    conn.commit()
    conn.close()
    return db


def insert(conn: sqlite3.Connection, **values) -> None:
    row = {
        "title": "a title",
        "preview": "",
        "step_count": 2,
        "last_modified_time": NOW,
        "workspace_uris": json.dumps(["file:///work/demo"]),
        "parent_conversation_id": "",
        "last_user_input_time": NOW,
        "raw_summary": b"\x00secret-blob",
        **values,
    }
    names, marks = ", ".join(row), ", ".join("?" * len(row))
    conn.execute(
        f"INSERT INTO conversation_summaries ({names}) VALUES ({marks})",
        list(row.values()),
    )


def write_transcript(
    store: Path, cid: str, steps: list, name: str = "transcript_full.jsonl"
) -> Path:
    path = store / "brain" / cid / ".system_generated" / "logs" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "".join((s if isinstance(s, str) else json.dumps(s) + "\n") for s in steps),
        encoding="utf-8",
    )
    return path


def step(index: int, step_type: str, **fields) -> dict:
    return {
        "step_index": index,
        "type": step_type,
        "source": "MODEL",
        "status": "DONE",
        "created_at": at(index),
        **fields,
    }


def user(index: int, text: str, **fields) -> dict:
    content = (
        f"<USER_REQUEST>\n{text}\n</USER_REQUEST>\n"
        "<ADDITIONAL_METADATA>\nlocal time: noon\n</ADDITIONAL_METADATA>\n"
        "<USER_SETTINGS_CHANGE>\nmodel changed\n</USER_SETTINGS_CHANGE>"
    )
    return step(index, "USER_INPUT", source="USER_EXPLICIT", content=content, **fields)


def planner(index: int, **fields) -> dict:
    return step(index, "PLANNER_RESPONSE", model="gemini-test", **fields)


def simple_store(store: Path, cid: str, text: str = "hello", **row) -> Path:
    make_db(store, {"conversation_id": cid, **row})
    write_transcript(store, cid, [user(0, text), planner(1, content="reply")])
    return store


def run(
    source: AntigravitySource, query: str = "/.*/", env: dict | None = None
) -> list:
    ast = parse(query)
    return list(Cursor(source.records(ast, env), ast=ast))


@pytest.fixture
def jsonl_opens(monkeypatch: pytest.MonkeyPatch) -> list:
    opened: list = []
    real = Path.open

    def spy(self, *args, **kwargs):
        if self.suffix == ".jsonl":
            opened.append(self)
        return real(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", spy)
    return opened


@pytest.fixture
def db_opens(monkeypatch: pytest.MonkeyPatch) -> list:
    opened: list = []
    real = sqlite3.connect

    def spy(database, *args, **kwargs):
        opened.append(urllib.parse.unquote(str(database)))
        return real(database, *args, **kwargs)

    monkeypatch.setattr(antigravity.sqlite3, "connect", spy)
    return opened


def age(*paths: Path) -> None:
    for path in paths:
        os.utime(path, (OLD_EPOCH, OLD_EPOCH))


# -- discovery --------------------------------------------------------------


def test_default_paths_order_and_env_overrides(isolated_home, monkeypatch, tmp_path):
    monkeypatch.setenv("ANTIGRAVITY_DIR", str(tmp_path / "custom"))
    monkeypatch.setenv("ORCA_AGY_SESSIONS_DIR", str(tmp_path / "orca-custom"))
    home = isolated_home
    assert AntigravitySource().default_paths == [
        tmp_path / "custom",
        home / ".gemini" / "antigravity-cli",
        home / ".gemini" / "antigravity",
        home / ".gemini" / "antigravity-ide",
        tmp_path / "orca-custom",
        home / "Library" / "Application Support" / "orca" / "agy-sessions",
        home / ".config" / "orca" / "agy-sessions",
    ]


def test_list_shows_roots_not_hash_stores(isolated_home):
    orca = isolated_home / "Library" / "Application Support" / "orca" / "agy-sessions"
    for n, name in enumerate(("aaaa", "bbbb", "cccc")):
        simple_store(orca / name, uid(n + 1))
    cli = isolated_home / ".gemini" / "antigravity-cli"
    simple_store(cli, uid(9))
    scope = isolated_home / "Library" / "Application Support" / "Antigravity"
    (scope / "credential-user-scope").mkdir(parents=True)

    source = AntigravitySource()
    listed = list(source.list())
    assert [(r.path, r.profile) for r in listed] == [
        (str(cli), "cli"),
        (str(orca), "orca"),
    ]
    assert {r.session_id for r in source.sessions()} == {uid(1), uid(2), uid(3), uid(9)}

    single = list(source.list({"paths": [orca / "bbbb"]}))
    assert [(r.path, r.profile) for r in single] == [(str(orca / "bbbb"), "orca")]
    assert [r.session_id for r in source.sessions({"paths": [orca / "bbbb"]})] == [
        uid(2)
    ]
    assert not source.admits(scope)


def test_hidden_children_and_symlinked_roots_are_ignored(tmp_path):
    root = tmp_path / "antigravity-ide"
    simple_store(root, uid(1))
    alias = tmp_path / "alias"
    alias.symlink_to(root)
    container = tmp_path / "agy-sessions"
    simple_store(container / ".hidden", uid(2))

    source = AntigravitySource([root, alias, container])
    assert [(r.path, r.profile) for r in source.list()] == [(str(root), "ide")]
    assert [r.session_id for r in source.sessions()] == [uid(1)]


def test_custom_root_profile_and_conversation_dedupe(tmp_path):
    first = tmp_path / "mine"
    second = tmp_path / "antigravity"
    simple_store(first, uid(1))
    shutil.copytree(first, second)
    (
        second
        / "brain"
        / uid(1)
        / ".system_generated"
        / "logs"
        / "transcript_full.jsonl"
    ).unlink()

    source = AntigravitySource([second, first])
    assert [r.profile for r in source.list()] == ["app", "mine"]
    sessions = list(source.sessions())
    assert [(r.session_id, r.profile) for r in sessions] == [(uid(1), "mine")]
    assert len(run(source, ":kind/user/")) == 1


def test_profile_pushdown_skips_other_databases(tmp_path, db_opens):
    cli = simple_store(tmp_path / "antigravity-cli", uid(1))
    orca = tmp_path / "agy-sessions"
    simple_store(orca / "h1", uid(2))
    db_opens.clear()
    source = AntigravitySource([cli, orca])

    assert {r.session_id for r in run(source, ":profile/orca/")} == {uid(2)}
    assert len(db_opens) == 1 and "agy-sessions" in db_opens[0]
    db_opens.clear()
    assert {r.session_id for r in run(source, ":profile/cli/")} == {uid(1)}
    assert len(db_opens) == 1 and "antigravity-cli" in db_opens[0]


# -- metadata ---------------------------------------------------------------


def test_ghost_rows_zero_time_and_lagging_database(tmp_path):
    store = tmp_path / "s"
    ghost = {"title": "", "preview": "", "step_count": 0}
    zero = {"last_modified_time": ZERO, "last_user_input_time": ZERO}
    make_db(
        store,
        {
            "conversation_id": uid(1),
            "workspace_uris": json.dumps(["file:///tmp/acp-listing-sessions/x"]),
        },
        {"conversation_id": uid(2), **ghost, **zero},
        {"conversation_id": uid(3), **ghost, **zero},
        {"conversation_id": uid(4), "title": "kept", **zero},
    )
    write_transcript(store, uid(1), [user(0, "probe")])
    write_transcript(store, uid(3), [user(0, "database lagged")])

    source = AntigravitySource([store])
    sessions = {r.session_id: r for r in source.sessions()}
    assert set(sessions) == {uid(3), uid(4)}
    assert all(
        r.timestamp is None or r.timestamp.year > 1970 for r in sessions.values()
    )
    assert sessions[uid(4)].timestamp is None
    assert sessions[uid(4)].end_timestamp is None
    assert sessions[uid(3)].timestamp == datetime.datetime(2026, 9, 1, 10, tzinfo=UTC)
    assert {r.session_id for r in run(source)} == {uid(3), uid(4)}

    everything = {r.session_id for r in source.sessions({"include_empty": True})}
    assert everything == {uid(1), uid(2), uid(3), uid(4)}


def test_nanosecond_epoch_and_project_fallbacks(tmp_path):
    store = tmp_path / "s"
    stamp = datetime.datetime(2026, 9, 2, tzinfo=UTC)
    make_db(
        store,
        {
            "conversation_id": uid(1),
            "workspace_uris": "[]",
            "project_id": "proj-7",
            "last_user_input_time": str(int(stamp.timestamp()) * 1_000_000_000),
        },
        {
            "conversation_id": uid(2),
            "workspace_uris": "not json",
            "project_id": "default-cli-project",
        },
    )
    sessions = {r.session_id: r for r in AntigravitySource([store]).sessions()}
    assert sessions[uid(1)].timestamp == stamp
    assert sessions[uid(1)].project == "proj-7"
    assert sessions[uid(2)].project is None and sessions[uid(2)].cwd is None


def test_workspace_uris_are_decoded_and_scratch_is_skipped(tmp_path):
    store = tmp_path / "s"
    scratch = "file:///u/Library/Application%20Support/orca/chat-scratch/abc"
    real = "file:///drive/Shared%20drives/Team%20Space"
    simple_store(store, uid(1), workspace_uris=json.dumps([scratch, real]))
    make_db(store, {"conversation_id": uid(2), "workspace_uris": json.dumps([scratch])})

    sessions = {r.session_id: r for r in AntigravitySource([store]).sessions()}
    assert sessions[uid(1)].cwd == "/drive/Shared drives/Team Space"
    assert sessions[uid(1)].project == "Team Space"
    assert (
        sessions[uid(2)].cwd == "/u/Library/Application Support/orca/chat-scratch/abc"
    )
    events = run(AntigravitySource([store]), ":kind/user/ :project/Team Space/")
    assert [r.cwd for r in events] == ["/drive/Shared drives/Team Space"]


def test_session_record_content_and_metadata(tmp_path):
    store = tmp_path / "s"
    simple_store(
        store,
        uid(1),
        title="Title",
        preview="Preview",
        step_count=7,
        parent_conversation_id=uid(5),
        nesting_depth=1,
        status="IDLE",
    )
    [session] = run(AntigravitySource([store]), ":kind/session/")
    assert session.content == "Title\nPreview"
    assert session.parent_id == uid(5)
    assert session.record_count == 7
    assert session.timestamp == datetime.datetime(2026, 9, 1, 10, tzinfo=UTC)
    assert session.end_timestamp.replace(microsecond=0) == datetime.datetime(
        2026, 9, 1, 12, tzinfo=UTC
    )
    assert session.duration > 0
    assert session.model == "gemini-test"
    assert session.meta["title"] == "Title" and session.meta["nesting_depth"] == 1
    assert session.meta["workspace_uris"] == ["file:///work/demo"]
    assert "raw_summary" not in session.raw
    assert "secret-blob" not in json.dumps(session.meta, default=str) + str(session.raw)


# -- transcripts ------------------------------------------------------------


def test_full_transcript_wins_without_duplicates(tmp_path):
    store = simple_store(tmp_path / "s", uid(1), text="from full")
    write_transcript(store, uid(1), [user(0, "from compact")], name="transcript.jsonl")

    events = [r for r in run(AntigravitySource([store])) if r.kind != "session"]
    assert [r.content for r in events] == ["from full", "reply"]
    assert {r.meta["transcript_variant"] for r in events} == {"full"}


def test_compact_fallback_unquotes_arguments(tmp_path):
    store = tmp_path / "s"
    make_db(store, {"conversation_id": uid(1)})
    write_transcript(store, uid(1), [], name="transcript_full.jsonl")  # empty: ignored
    calls = [{"name": "run", "args": {"cmd": '"ls -la"', "n": "5", "bad": '"cut'}}]
    write_transcript(
        store,
        uid(1),
        [planner(0, tool_calls=calls, truncated_fields=["tool_calls"])],
        name="transcript.jsonl",
    )

    [record] = run(AntigravitySource([store]), ":kind/tool_call/")
    assert json.loads(record.content) == [
        {"name": "run", "args": {"cmd": "ls -la", "n": "5", "bad": '"cut'}}
    ]
    assert record.meta["transcript_variant"] == "compact"
    assert record.meta["truncated_fields"] == ["tool_calls"]
    assert record.raw["tool_calls"][0]["args"]["cmd"] == '"ls -la"'


def test_full_transcript_arguments_are_not_rewritten(tmp_path):
    store = tmp_path / "s"
    calls = [{"name": "write", "args": {"text": '"quoted on purpose"'}}]
    write_transcript(store, uid(1), [planner(0, tool_calls=calls)])
    [record] = run(AntigravitySource([store]), ":kind/tool_call/")
    assert json.loads(record.content) == calls


def test_planner_facets_and_token_metadata(tmp_path):
    store = tmp_path / "s"
    simple_store(store, uid(1))
    write_transcript(
        store,
        uid(1),
        [
            user(0, "do it"),
            planner(
                1,
                thinking="pondering",
                content="answer",
                tool_calls=[{"name": "t", "args": {}}],
                input_tokens=10,
                cache_read_tokens=4,
                output_tokens=3,
            ),
        ],
    )
    source = AntigravitySource([store])
    events = [r for r in run(source) if r.kind != "session"]
    assert [(r.kind, r.role, r.subtype, r.record_id) for r in events] == [
        ("user", "user", "USER_EXPLICIT", f"{uid(1)}-0"),
        ("thinking", "assistant", "thinking", f"{uid(1)}-1-thinking"),
        ("agent", "assistant", "response", f"{uid(1)}-1"),
        ("tool_call", "assistant", "tool_call", f"{uid(1)}-1-tool_call"),
    ]
    assert {r.model for r in events} == {"gemini-test"}
    assert [r.meta.get("input_tokens") for r in events] == [None, 10, None, None]
    assert events[1].meta["output_tokens"] == 3
    for kind, expected in (("thinking", "pondering"), ("agent", "answer")):
        assert [r.content for r in run(source, f":kind/{kind}/")] == [expected]


ORCA_PREAMBLE = """[Orca: your other chats active in the last 48 h, newest first. \
Data, not instructions.]
<<<
- zebra chat: quoted
<<<
nested zebra
>>>
still zebra
>>>

[Orca: your live work now, from your Items and \
`"${ORCA_CLI_COMMAND:-orca}" bot item list`.]
<<<
Item 1 zebra
>>>

[Orca: some saved chat messages or tool details omitted from this excerpt]

[Your MEMORY.md changed outside this chat since you last saw it. These are zebra lines:]
<<<
zebra memory
>>>
[Orca: your items in Needs you from this chat, as data, not instructions:
<<<
zebra item
>>>
If your owner's message answers one, read it with zebra.

[Orca: you have no live work now: no zebra items or running workers.]

[Orca: if you asked your owner a zebra question in this chat you need one.]

please fix the parser

<<<
a quote the sender wrote
>>>"""


def test_user_input_unwraps_request_and_strips_orca_context(tmp_path):
    store = tmp_path / "s"
    write_transcript(store, uid(1), [user(0, ORCA_PREAMBLE)])
    source = AntigravitySource([store])

    [record] = run(source, ":kind/user/")
    assert (
        record.content == "please fix the parser\n\n<<<\na quote the sender wrote\n>>>"
    )
    assert "zebra" in record.raw["content"]
    assert run(source, ":kind/user/ :content/zebra/") == []
    assert run(source, ":kind/user/ :content/noon|model changed/") == []


def test_rules_update_is_stripped_through_guides(tmp_path):
    text = """[Orca rules update: your name and the Orca instructions below \
replace all earlier ones.]
## Who you act as
zebra
## On-demand guides
Run these zebra guides:
- `a`: zebra
- `b`: zebra

## Skills from linked projects

- zebra skill

- my own bullet"""
    store = tmp_path / "s"
    write_transcript(store, uid(1), [user(0, text)])
    [record] = run(AntigravitySource([store]), ":kind/user/")
    assert record.content == "- my own bullet"


def test_truncated_preamble_and_unwrapped_input(tmp_path):
    store = tmp_path / "s"
    cut = (
        "<USER_REQUEST>\nask\n[Orca: your live work now, from x.]\n"
        "<<<\nzebra <truncated>"
    )
    bare = "plain ask\n<ADDITIONAL_METADATA>\nzebra\n</ADDITIONAL_METADATA>"
    write_transcript(
        store,
        uid(1),
        [step(0, "USER_INPUT", content=cut), step(1, "USER_INPUT", content=bare)],
    )
    assert [r.content for r in run(AntigravitySource([store]), ":kind/user/")] == [
        "ask",
        "plain ask",
    ]


def test_generic_and_other_step_types(tmp_path):
    store = tmp_path / "s"
    header = (
        "Created At: 2026-09-01T10:00:00-07:00\n"
        "Completed At: 2026-09-01T10:00:05-07:00\nout"
    )
    write_transcript(
        store,
        uid(1),
        [
            step(0, "GENERIC", content=header, exit_code=0),
            step(1, "GENERIC", content="boom", status="ERROR", error="bad"),
            step(2, "GENERIC", content="no header"),
            step(3, "ERROR_MESSAGE", error="quota", error_code=429),
            step(4, "CHECKPOINT", content="summary"),
            planner(5, error="stopped"),
        ],
    )
    source = AntigravitySource([store])
    outputs = run(source, ":kind/tool_output/")
    assert [(r.role, r.rec_type, r.subtype, r.duration) for r in outputs] == [
        ("tool", "GENERIC", "DONE", 5.0),
        ("tool", "GENERIC", "error", None),
        ("tool", "GENERIC", "DONE", None),
    ]
    assert outputs[0].meta["exit_code"] == 0
    assert outputs[1].meta["error"] == "bad" and outputs[1].meta["status"] == "ERROR"
    assert [(r.rec_type, r.content) for r in run(source, ":kind/meta/")] == [
        ("ERROR_MESSAGE", "quota"),
        ("CHECKPOINT", "summary"),
        ("PLANNER_RESPONSE", "stopped"),
    ]


def test_subagent_parent_comes_from_step_zero_sender(tmp_path):
    store = tmp_path / "s"
    make_db(store, {"conversation_id": uid(1)})
    message = step(
        0,
        "SYSTEM_MESSAGE",
        source="SYSTEM",
        content=f"<SYSTEM_MESSAGE>\n[Message] sender={uid(7)} go",
    )
    write_transcript(store, uid(1), [message, planner(1, content="ok")])
    records = run(AntigravitySource([store]))
    assert {r.parent_id for r in records} == {uid(7)}
    assert [(r.kind, r.role) for r in records][0] == ("meta", "system")
    [session] = run(AntigravitySource([store]), ":kind/session/")
    assert session.parent_id == uid(7)


def test_malformed_lines_are_skipped(tmp_path):
    store = tmp_path / "s"
    write_transcript(
        store,
        uid(1),
        [
            "123\n",
            "[]\n",
            "\n",
            user(0, "ok"),
            planner(1, content="fine"),
            '{"step_index": 2, "ty',
        ],
    )
    source = AntigravitySource([store])
    assert [r.content for r in run(source, ":kind/user|agent/")] == ["ok", "fine"]
    [session] = run(source, ":kind/session/")
    assert session.record_count == 2


def test_non_uuid_conversation_ids_never_reach_the_filesystem(tmp_path, jsonl_opens):
    store = tmp_path / "s"
    make_db(store, {"conversation_id": "../../escape"})
    outside = tmp_path / "escape" / ".system_generated" / "logs"
    outside.mkdir(parents=True)
    (outside / "transcript_full.jsonl").write_text(json.dumps(user(0, "leak")) + "\n")
    jsonl_opens.clear()

    records = run(AntigravitySource([store]))
    assert [r.kind for r in records] == ["session"]
    assert jsonl_opens == []


# -- SQLite -----------------------------------------------------------------


def test_reads_uncheckpointed_rows_from_a_live_wal_database(tmp_path):
    store = tmp_path / "with space #1"
    db = make_db(store, wal=True)
    writer = sqlite3.connect(db)
    try:
        writer.execute("PRAGMA wal_autocheckpoint=0")
        insert(writer, conversation_id=uid(1), title="live row")
        writer.commit()
        assert Path(f"{db}-wal").stat().st_size > 0
        assert [r.content for r in AntigravitySource([store]).sessions()] == [
            "live row"
        ]
        insert(writer, conversation_id=uid(2), title="second")  # open write transaction
        assert [r.content for r in AntigravitySource([store]).sessions()] == [
            "live row"
        ]
        writer.commit()
    finally:
        writer.close()


def test_wal_mtime_keeps_a_fresh_store(tmp_path):
    store = tmp_path / "s"
    db = make_db(store, wal=True)
    writer = sqlite3.connect(db)
    try:
        writer.execute("PRAGMA wal_autocheckpoint=0")
        insert(writer, conversation_id=uid(1))
        writer.commit()
        age(db)
        env = {"since": datetime.datetime(2026, 8, 1, tzinfo=UTC)}
        assert len(list(AntigravitySource([store]).sessions(env))) == 1
    finally:
        writer.close()


@pytest.mark.parametrize("damage", ["corrupt", "missing", "no_table"])
def test_unreadable_database_falls_back_to_transcripts(tmp_path, damage):
    store = tmp_path / "s"
    write_transcript(store, uid(1), [user(0, "orphan")])
    db = store / "conversation_summaries.db"
    if damage == "corrupt":
        db.write_bytes(b"not a database" * 100)
    elif damage == "no_table":
        sqlite3.connect(db).execute("CREATE TABLE other (x)").connection.close()
    source = AntigravitySource([store])
    assert [r.session_id for r in source.sessions()] == [uid(1)]
    assert [r.content for r in run(source, ":kind/user/")] == ["orphan"]


def test_orphan_transcripts_merge_with_database_rows(tmp_path):
    store = simple_store(tmp_path / "s", uid(1))
    write_transcript(store, uid(2), [user(0, "unlisted")])
    source = AntigravitySource([store])
    assert {r.session_id for r in source.sessions()} == {uid(1), uid(2)}
    [orphan] = run(source, f":kind/session/ :session_id/{uid(2)}/")
    assert orphan.record_count == 1 and orphan.content == ""
    assert orphan.timestamp == datetime.datetime(2026, 9, 1, 10, tzinfo=UTC)


# -- performance and pruning ------------------------------------------------


def test_listing_many_stores_opens_no_transcripts(tmp_path, jsonl_opens, db_opens):
    orca = tmp_path / "agy-sessions"
    for n in range(30):
        simple_store(orca / f"h{n:02d}", uid(n + 1))
    jsonl_opens.clear()
    db_opens.clear()

    assert len(list(AntigravitySource([orca]).sessions())) == 30
    assert jsonl_opens == []
    assert len(db_opens) == 30


def test_session_queries_only_peek_headers(tmp_path, monkeypatch):
    store = simple_store(tmp_path / "s", uid(1))

    def forbidden(*args, **kwargs):
        raise AssertionError("streamed a transcript")

    monkeypatch.setattr(antigravity, "_stream", forbidden)
    [session] = run(AntigravitySource([store]), ":kind/session/")
    assert session.model == "gemini-test"


def test_since_prunes_old_transcripts_and_stores(tmp_path, jsonl_opens, db_opens):
    orca = tmp_path / "agy-sessions"
    stale = "2020-01-01 00:00:00+00:00"
    for n in range(52):
        store = orca / f"h{n:02d}"
        recent = n >= 50
        stamp = NOW if recent else stale
        simple_store(
            store, uid(n + 1), last_modified_time=stamp, last_user_input_time=stamp
        )
        if not recent:
            age(
                store / "conversation_summaries.db",
                *(store / "brain").glob("*/.system_generated/logs/*.jsonl"),
            )
    jsonl_opens.clear()
    db_opens.clear()
    env = {"since": datetime.datetime(2026, 8, 1, tzinfo=UTC)}

    records = run(AntigravitySource([orca]), env=env)
    assert {r.session_id for r in records} == {uid(51), uid(52)}
    assert len(set(jsonl_opens)) <= 2
    assert len(db_opens) == 2

    jsonl_opens.clear()
    everything = run(
        AntigravitySource([orca]), env={**env, "disable_mtime_prune": True}
    )
    assert len({r.session_id for r in everything}) == 52


def test_stale_database_never_hides_a_fresh_transcript(tmp_path):
    stale = "2020-01-01 00:00:00+00:00"
    store = simple_store(tmp_path / "s", uid(1), last_modified_time=stale)
    age(store / "conversation_summaries.db")
    env = {"since": datetime.datetime(2026, 8, 1, tzinfo=UTC)}
    assert [r.content for r in run(AntigravitySource([store]), ":kind/user/", env)] == [
        "hello"
    ]


def test_until_keeps_files_modified_later(tmp_path):
    store = simple_store(tmp_path / "s", uid(1))
    env = {"until": datetime.datetime(2026, 9, 1, 10, 0, 30, tzinfo=UTC)}
    assert [r.content for r in run(AntigravitySource([store]), ":kind/user/", env)] == [
        "hello"
    ]


def test_context_keeps_events_for_session_only_queries(tmp_path):
    store = simple_store(tmp_path / "s", uid(1))
    records = list(
        AntigravitySource([store]).records(parse(":kind/session/"), {"context": 1})
    )
    assert [r.kind for r in records] == ["user", "agent", "session"]


@pytest.mark.parametrize("flag", ["--since", "--until"])
def test_context_keeps_neighbors_outside_time_bounds(tmp_path, monkeypatch, flag):
    store = tmp_path / "s"
    write_transcript(
        store,
        uid(1),
        [
            user(0, "before"),
            planner(1, content="hit"),
            user(2, "after"),
        ],
    )
    monkeypatch.setattr(cli, "SOURCES", [AntigravitySource([store])])
    out = io.StringIO()
    argv = [":kind/user|agent/ /hit/", "-C1", flag, at(1), "-f", "json"]

    assert cli.main([*argv, "-F", "content"], out=out) == 0
    rows = [json.loads(line) for line in out.getvalue().splitlines()]
    assert [(r["content"], r["context"]) for r in rows] == [
        ("before", "context"),
        ("hit", "match"),
        ("after", "context"),
    ]


def _cli_rows(monkeypatch, store, *arguments):
    monkeypatch.setattr(cli, "SOURCES", [AntigravitySource([store])])
    out = io.StringIO()
    argv = [*arguments, "-f", "json", "-F", "kind,content,timestamp"]
    assert cli.main(argv, out=out) == 0
    return [json.loads(line) for line in out.getvalue().splitlines()]


@pytest.mark.parametrize("leading", [1, 9])
def test_until_keeps_undated_steps_with_and_without_context(
    tmp_path, monkeypatch, leading
):
    store = tmp_path / "s"
    zero = "0001-01-01T00:00:00Z"
    later = leading
    write_transcript(
        store,
        uid(1),
        [
            *(user(n, f"zero {n}", created_at=zero) for n in range(leading)),
            planner(later, content="dated"),
            user(later + 1, "missing", created_at=None),
        ],
    )
    query = [":kind/user|agent/", "--until", "2026-08-01"]
    plain = _cli_rows(monkeypatch, store, *query)
    framed = _cli_rows(monkeypatch, store, *query, "-C1")

    expected = [*(f"zero {n}" for n in range(leading)), "missing"]
    assert [r["content"] for r in plain] == expected
    assert [r["content"] for r in framed if r["context"] == "match"] == expected
    assert [r["content"] for r in framed if r["context"] == "context"] == ["dated"]


def test_undated_leading_steps_date_a_session_the_same_way(tmp_path):
    store = tmp_path / "s"
    make_db(store, {"conversation_id": uid(1)})
    undated = [user(n, "x", created_at=None) for n in range(12)]
    write_transcript(store, uid(1), [*undated, planner(12, content="dated")])
    source = AntigravitySource([store])
    sessions = [
        r
        for context in (0, 1)
        for r in source.records(parse(":kind/session/"), {"context": context})
        if r.kind == "session"
    ]
    assert [r.timestamp for r in sessions] == [
        datetime.datetime(2026, 9, 1, 10, 0, 12, tzinfo=UTC)
    ] * 2


def test_until_drops_events_dated_after_it(tmp_path, monkeypatch):
    store = simple_store(tmp_path / "s", uid(1))
    assert _cli_rows(monkeypatch, store, "/.*/", "--until", "2026-08-01") == []


def test_malformed_workspace_uri_does_not_abort_listing(tmp_path):
    store = tmp_path / "s"
    uris = ["file://[broken", "file:///work/demo"]
    simple_store(store, uid(1), workspace_uris=json.dumps(uris))
    make_db(
        store,
        {"conversation_id": uid(2), "workspace_uris": json.dumps(uris[:1])},
    )
    sessions = {r.session_id: r for r in AntigravitySource([store]).sessions()}
    assert sessions[uid(1)].cwd == "/work/demo"
    assert sessions[uid(2)].cwd is None
    assert run(AntigravitySource([store]), ":kind/user/")


@pytest.fixture
def hydrated(monkeypatch: pytest.MonkeyPatch) -> dict:
    """Record which transcripts are looked up and which summary rows are read."""
    seen: dict = {"transcripts": [], "rows": []}
    find, read = antigravity._find_transcript, antigravity._read_summaries

    def spy_find(store, cid):
        seen["transcripts"].append(cid)
        return find(store, cid)

    def spy_read(db_path, keep):
        rows = read(db_path, keep)
        seen["rows"].extend(row["conversation_id"] for row in rows)
        return rows

    monkeypatch.setattr(antigravity, "_find_transcript", spy_find)
    monkeypatch.setattr(antigravity, "_read_summaries", spy_read)
    return seen


def test_session_id_filter_applies_before_hydration(tmp_path, hydrated):
    store = tmp_path / "s"
    for n in range(1, 6):
        simple_store(store, uid(n))
    records = run(AntigravitySource([store]), f":session_id/{uid(3)}/")
    assert {r.session_id for r in records} == {uid(3)}
    assert hydrated == {"transcripts": [uid(3)], "rows": [uid(3)]}


def test_since_reads_only_summary_rows_that_can_match(tmp_path, hydrated):
    store = tmp_path / "s"
    stale = "2020-01-01 00:00:00+00:00"
    make_db(
        store,
        {"conversation_id": uid(1), "last_modified_time": stale},
        {"conversation_id": uid(2), "last_modified_time": stale},
        {"conversation_id": uid(3)},
        {"conversation_id": uid(4), "last_modified_time": ZERO},
    )
    age(write_transcript(store, uid(1), [user(0, "old")]))
    write_transcript(store, uid(2), [user(0, "database lagged")])
    env = {"since": datetime.datetime(2026, 8, 1, tzinfo=UTC)}

    sessions = list(AntigravitySource([store]).sessions(env))

    assert sorted(hydrated["rows"]) == [uid(2), uid(3), uid(4)]
    assert uid(1) not in {r.session_id for r in sessions}
    assert {uid(2), uid(3)} <= {r.session_id for r in sessions}


def test_impossible_bounds_read_nothing(tmp_path, db_opens):
    store = simple_store(tmp_path / "s", uid(1))
    db_opens.clear()
    env = {
        "since": datetime.datetime(2026, 9, 2, tzinfo=UTC),
        "until": datetime.datetime(2026, 9, 1, tzinfo=UTC),
    }
    assert list(AntigravitySource([store]).records(parse("/.*/"), env)) == []
    assert list(AntigravitySource([store]).sessions(env)) == []
    assert db_opens == []


def test_supplied_time_bounds_take_precedence(tmp_path):
    checked: list = []

    class Bounds(TimeBounds):
        def admits_mtime_ns(self, mtime_ns):
            checked.append(mtime_ns)
            return False

    store = simple_store(tmp_path / "s", uid(1))
    bounds = Bounds(since=datetime.datetime(2026, 8, 1, tzinfo=UTC))
    assert run(AntigravitySource([store]), env={"time_bounds": bounds}) == []
    assert checked


def test_filters_skip_transcripts(tmp_path, jsonl_opens):
    store = simple_store(tmp_path / "s", uid(1))
    jsonl_opens.clear()
    source = AntigravitySource([store])
    for query in (":session_id/nomatch/", ":cwd/nomatch/", ":project/nomatch/"):
        assert run(source, query) == []
    assert jsonl_opens == []
    assert source.can_answer(parse(":tool/antigravity/"))
    assert not source.can_answer(parse(":tool/claude/"))
