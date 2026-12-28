import io
import tomllib
from pathlib import Path

import slq.cli as cli
from slq.query import parse
from slq.sources.antigravity import AntigravitySource
from slq.sources.claude import ClaudeSource
from slq.sources.codex import CodexSource
from slq.sources.devin import DevinSource
from slq.sources.registry import DEFAULT_SOURCES

BASE = Path(__file__).parent / "fixtures"
MISSING = BASE / "missing"


def test_admitted_paths_returns_existing_roots():
    source = CodexSource([BASE / "codex" / "sessions"])
    assert source.admitted_paths() == [BASE / "codex" / "sessions"]


def test_default_paths_keep_missing_declared_roots():
    present = BASE / "codex" / "sessions"
    source = CodexSource([present, MISSING])
    assert source.default_paths == [present, MISSING]
    assert source.admitted_paths() == [present]


def test_admitted_paths_skips_missing_roots():
    source = CodexSource([MISSING])
    assert source.admitted_paths() == []


def test_admitted_paths_dedupes_same_path(tmp_path: Path) -> None:
    target = tmp_path / "sessions"
    target.mkdir()
    (target / "a.jsonl").write_text("{}")
    link = tmp_path / "codex"
    link.symlink_to(target)
    source = CodexSource([target, link])
    assert len(source.admitted_paths()) == 1


def test_available_only_when_admitted():
    source = CodexSource([BASE / "codex" / "sessions"])
    assert source.available() is True

    source = CodexSource([MISSING])
    assert source.available() is False


def test_can_answer_gated_by_availability():
    source = CodexSource([BASE / "codex" / "sessions"])
    ast = parse(":tool/codex/")
    assert source.can_answer(ast) is True

    source = CodexSource([MISSING])
    assert source.can_answer(ast) is False


def test_list_emits_one_record_per_admitted_path():
    source = CodexSource([BASE / "codex" / "sessions"])
    records = list(source.list())
    assert len(records) == 1
    assert records[0].tool == "codex"
    assert str(BASE / "codex" / "sessions") in records[0].path


def test_list_is_empty_when_no_paths_admitted():
    source = CodexSource([MISSING])
    assert list(source.list()) == []


def test_ls_unknown_source_exits_2():
    original = cli.SOURCES
    cli.SOURCES = [CodexSource([BASE / "codex" / "sessions"])]
    try:
        out = io.StringIO()
        err = io.StringIO()
        rc = cli.main(["ls", "nosuch"], out=out, err=err)
    finally:
        cli.SOURCES = original
    assert rc == 2
    assert "unknown" in err.getvalue()


def test_ls_unavailable_source_warns_and_exits_0():
    original = cli.SOURCES
    cli.SOURCES = [CodexSource([MISSING])]
    try:
        out = io.StringIO()
        err = io.StringIO()
        rc = cli.main(["ls", "codex"], out=out, err=err)
    finally:
        cli.SOURCES = original
    assert rc == 0
    assert "not available" in err.getvalue()
    assert "codex" in err.getvalue()


def test_env_paths_override_default_paths():
    source = CodexSource()
    env = {"paths": [BASE / "codex" / "sessions"]}
    assert source.admitted_paths(env) == [BASE / "codex" / "sessions"]


def test_claude_source_adopts_base_predicate():
    source = ClaudeSource(
        [BASE / "claude" / "projects"],
        sessions_dir=BASE / "claude" / "sessions",
    )
    assert source.available() is True

    source = ClaudeSource([MISSING])
    assert source.available() is False


def test_devin_source_adopts_base_predicate() -> None:
    source = DevinSource(paths=[MISSING / "sessions.db"])
    assert source.available() is False


CONVERSATION_ID = "12345678-1111-2222-3333-444444444444"


def _antigravity_store(store: Path) -> Path:
    logs = store / "brain" / CONVERSATION_ID / ".system_generated" / "logs"
    logs.mkdir(parents=True)
    (logs / "transcript_full.jsonl").write_text(
        '{"step_index": 0, "type": "USER_INPUT", '
        '"created_at": "2026-09-01T10:00:00Z", "content": "hello"}\n'
    )
    return store


def test_antigravity_source_admits_stores_and_containers(tmp_path: Path) -> None:
    store = _antigravity_store(tmp_path / "agy-sessions" / "chat")
    database_only = tmp_path / "database-only"
    database_only.mkdir()
    (database_only / "conversation_summaries.db").touch()
    empty = tmp_path / "empty"
    empty.mkdir()

    source = AntigravitySource([MISSING])
    assert source.admits(store)
    assert source.admits(store.parent)
    assert source.admits(database_only)
    assert not source.admits(empty)
    assert source.available() is False
    assert source.can_answer(parse(":tool/antigravity/")) is False


def test_antigravity_list_emits_one_record_per_admitted_path(tmp_path: Path) -> None:
    store = _antigravity_store(tmp_path / "antigravity-cli")
    alias = tmp_path / "alias"
    alias.symlink_to(store)

    records = list(AntigravitySource([store, alias, MISSING]).list())
    assert [(r.tool, r.path, r.profile) for r in records] == [
        ("antigravity", str(store), "cli")
    ]


def test_ls_antigravity(tmp_path: Path, monkeypatch) -> None:
    store = _antigravity_store(tmp_path / "store")
    monkeypatch.setattr(cli, "SOURCES", [AntigravitySource([store])])
    out = io.StringIO()
    err = io.StringIO()

    assert cli.main(["ls", "antigravity"], out=out, err=err) == 0
    assert out.getvalue() == "2026-09-01 10:00:00\t12345678\n"
    assert err.getvalue() == ""


def test_ls_unavailable_antigravity_warns_and_exits_0(monkeypatch) -> None:
    monkeypatch.setattr(cli, "SOURCES", [AntigravitySource([MISSING])])
    out = io.StringIO()
    err = io.StringIO()

    assert cli.main(["ls", "antigravity"], out=out, err=err) == 0
    assert out.getvalue() == ""
    assert "not available" in err.getvalue()
    assert "antigravity" in err.getvalue()


def test_descriptions_name_every_default_source() -> None:
    root = Path(__file__).parent.parent
    project = tomllib.loads((root / "pyproject.toml").read_text())["project"]
    intro = next(
        line
        for line in (root / "README.md").read_text().splitlines()
        if line.startswith("`slq` is")
    )
    for source in DEFAULT_SOURCES:
        assert source.name in project["description"].lower()
        assert source.name in intro.lower()
