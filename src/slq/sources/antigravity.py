"""Antigravity (CLI, app, IDE) and Orca-hosted ``agy`` session logs.

Every variant writes the same ``app_data_dir`` layout.  A *store* holds
``conversation_summaries.db`` (per-conversation metadata) and/or
``brain/<uuid>/.system_generated/logs/transcript{_full,}.jsonl`` (events).  A
candidate root is either a store itself or a container of stores (Orca keeps
one store per chat under ``agy-sessions``).  Nothing else below a root is read.
"""

import contextlib
import dataclasses
import datetime
import json
import os
import re
import sqlite3
import urllib.parse
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Set, Tuple

from ..eval import allows_kind, allows_value
from ..pushdown import TimeBounds
from ..query import And, Not, Or, QueryAST, Regex
from ..resources import get_resource, get_resource_manager
from ..schema import Record, SessionRecord, SourceRecord
from . import (
    UUID_RE,
    DataSource,
    _extract_text,
    _session_sort_key,
    sqlite_store_mtime_ns,
)

_SUMMARY_DB = "conversation_summaries.db"
_TRANSCRIPTS = (("transcript_full.jsonl", "full"), ("transcript.jsonl", "compact"))

# ``raw_summary`` is an opaque BLOB and is deliberately never selected.
_SUMMARY_COLUMNS = (
    "conversation_id",
    "title",
    "preview",
    "step_count",
    "last_modified_time",
    "workspace_uris",
    "status",
    "source",
    "project_id",
    "agent_name",
    "parent_conversation_id",
    "nesting_depth",
    "not_fully_idle",
    "killed",
    "last_user_input_time",
    "last_user_input_step_index",
    "app_data_dir",
    "group_id",
)

_PROFILES = {
    "antigravity-cli": "cli",
    "antigravity": "app",
    "antigravity-ide": "ide",
    "agy-sessions": "orca",
}

_EVENT_KINDS = (
    "user",
    "agent",
    "thinking",
    "tool_call",
    "tool_output",
    "meta",
    "other",
)

_HEADER_LINES = 8
_NS = 1_000_000_000


# -- time -------------------------------------------------------------------


def _utc(value: datetime.datetime) -> datetime.datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=datetime.timezone.utc)
    return value.astimezone(datetime.timezone.utc)


def _valid_ts(value: Any) -> Optional[datetime.datetime]:
    """Parse a stored timestamp to UTC, treating zero-time sentinels as absent."""
    try:
        if isinstance(value, str):
            text = value.strip()
            if not text:
                return None
            if text.isdigit():
                value = int(text)
            else:
                parsed = datetime.datetime.fromisoformat(text.replace("Z", "+00:00"))
                # Go's zero time is year 1; check before any timezone arithmetic.
                return _utc(parsed) if parsed.year > 1970 else None
        if isinstance(value, (int, float)):
            if value > 1e15:
                value = value / 1e9
            elif value > 1e12:
                value = value / 1e3
            parsed = datetime.datetime.fromtimestamp(value, tz=datetime.timezone.utc)
            return parsed if parsed.year > 1970 else None
    except (ValueError, OverflowError, OSError):
        return None
    return None


# -- filesystem -------------------------------------------------------------


def _is_store_dir(path: Path) -> bool:
    try:
        return path.is_dir() and (
            (path / _SUMMARY_DB).is_file() or (path / "brain").is_dir()
        )
    except OSError:
        return False


def _iter_stores(root: Path) -> Iterator[Path]:
    """Yield ``root`` when it is a store, otherwise its immediate child stores."""
    if _is_store_dir(root):
        yield root
        return
    try:
        children = sorted(root.iterdir()) if root.is_dir() else []
    except OSError:
        return
    for child in children:
        if not child.name.startswith(".") and _is_store_dir(child):
            yield child


def _infer_profile(root: Path) -> str:
    try:
        resolved = root.resolve()
    except OSError:
        resolved = root
    for candidate in (root, resolved):
        if candidate.name in _PROFILES:
            return _PROFILES[candidate.name]
        if candidate.parent.name == "agy-sessions":
            return "orca"
    orca = os.environ.get("ORCA_AGY_SESSIONS_DIR", "").strip()
    if orca and root == Path(orca).expanduser():
        return "orca"
    return root.name or "default"


def _find_transcript(
    store: Path, cid: str
) -> Optional[Tuple[Path, str, os.stat_result]]:
    """Return the single transcript to read for ``cid``: full, else compact."""
    # ``cid`` comes from the database; only a UUID may be joined into a path.
    if not UUID_RE.fullmatch(cid):
        return None
    logs = store / "brain" / cid / ".system_generated" / "logs"
    for filename, variant in _TRANSCRIPTS:
        path = logs / filename
        try:
            st = path.stat()
        except OSError:
            continue
        if st.st_size > 0:
            return path, variant, st
    return None


# -- SQLite -----------------------------------------------------------------


def _read_summaries(
    db_path: Path, keep: Callable[[str, Optional[str]], bool]
) -> List[Dict[str, Any]]:
    """Read the rows ``keep(conversation_id, last_modified_time)`` accepts.

    Rows are read without locking a live writer; ``[]`` if unreadable.

    ``immutable=1`` is not used because it would hide rows still in the WAL.
    """
    uri = f"file:{urllib.parse.quote(str(db_path), safe='/')}?mode=ro"
    try:
        with contextlib.closing(sqlite3.connect(uri, uri=True, timeout=2.0)) as db:
            db.execute("PRAGMA query_only = ON")
            db.execute("PRAGMA busy_timeout = 2000")
            db.text_factory = lambda raw: raw.decode("utf-8", errors="replace")
            # Arguments arrive as blobs so that bad UTF-8 cannot fail the query.
            db.create_function(
                "slq_keep",
                2,
                lambda *args: keep(
                    *(a.decode("utf-8", "replace") if a else None for a in args)
                ),
            )
            present = {
                row[1]
                for row in db.execute("PRAGMA table_info(conversation_summaries)")
            }
            columns = [name for name in _SUMMARY_COLUMNS if name in present]
            if "conversation_id" not in columns:
                return []
            modified = "last_modified_time" if "last_modified_time" in present else "''"
            cursor = db.execute(
                f"SELECT {', '.join(columns)} FROM conversation_summaries "
                "WHERE slq_keep(CAST(conversation_id AS BLOB), "
                f"CAST({modified} AS BLOB))"
            )
            return [dict(zip(columns, row, strict=True)) for row in cursor]
    except (sqlite3.Error, OSError, ValueError):
        return []


def _workspace_uris(value: Any) -> List[str]:
    if isinstance(value, str) and value.strip():
        try:
            value = json.loads(value)
        except ValueError:
            return []
    if not isinstance(value, list):
        return []
    return [uri for uri in value if isinstance(uri, str) and uri]


def _uri_path(uri: str) -> str:
    try:
        return urllib.parse.unquote(urllib.parse.urlparse(uri).path)
    except ValueError:
        return ""


def _primary_cwd(uris: List[str]) -> Optional[str]:
    paths = [path for path in map(_uri_path, uris) if path]
    for path in paths:
        if "/orca/chat-scratch/" not in path and "/acp-listing-sessions/" not in path:
            return path
    return paths[0] if paths else None


# -- conversations ----------------------------------------------------------


@dataclasses.dataclass
class _Conversation:
    cid: str
    store: Path
    profile: str
    row: Optional[Dict[str, Any]]
    transcript: Optional[Path]
    variant: Optional[str]
    identity: Optional[Tuple[int, int]]
    mtime_ns: Optional[int]

    def value(self, key: str) -> Any:
        return (self.row or {}).get(key)

    @property
    def path(self) -> str:
        return str(self.transcript or self.store / _SUMMARY_DB)

    @property
    def cwd(self) -> Optional[str]:
        return _primary_cwd(_workspace_uris(self.value("workspace_uris")))

    @property
    def project(self) -> Optional[str]:
        cwd = self.cwd
        if cwd:
            return Path(cwd).name or None
        project_id = self.value("project_id")
        if project_id and project_id != "default-cli-project":
            return str(project_id)
        return None

    @property
    def parent_id(self) -> Optional[str]:
        return self.value("parent_conversation_id") or None


def _conversation(
    cid: str,
    store: Path,
    profile: str,
    row: Optional[Dict[str, Any]],
    found: Optional[Tuple[Path, str, os.stat_result]],
    store_mtime_ns: Optional[int],
) -> _Conversation:
    modified = _valid_ts((row or {}).get("last_modified_time"))
    times = [int(modified.timestamp() * _NS)] if modified else []
    path = variant = identity = None
    if found:
        path, variant, st = found
        identity = (st.st_dev, st.st_ino)
        # The database can lag a transcript that is still being appended to.
        times.append(st.st_mtime_ns)
    return _Conversation(
        cid=cid,
        store=store,
        profile=profile,
        row=row,
        transcript=path,
        variant=variant,
        identity=identity,
        mtime_ns=max(times, default=store_mtime_ns),
    )


def _scan_store(
    store: Path,
    profile: str,
    bounds: TimeBounds,
    prune: bool,
    include_empty: bool,
    ast: Optional[QueryAST],
) -> List[_Conversation]:
    transcripts: Dict[str, Tuple[Path, str, os.stat_result]] = {}
    try:
        with os.scandir(store / "brain") as entries:
            names = sorted(
                entry.name
                for entry in entries
                if allows_value(ast, "session_id", entry.name)
            )
    except OSError:
        names = []
    for name in names:
        found = _find_transcript(store, name)
        if found:
            transcripts[name] = found

    db_path = store / _SUMMARY_DB
    store_mtime_ns = sqlite_store_mtime_ns(db_path)
    # A store with no recent write anywhere cannot match; skip opening SQLite.
    if (
        prune
        and store_mtime_ns is not None
        and not bounds.admits_mtime_ns(store_mtime_ns)
        and not any(
            bounds.admits_mtime_ns(st.st_mtime_ns) for _, _, st in transcripts.values()
        )
    ):
        return []

    fresh = {
        cid
        for cid, (_, _, st) in transcripts.items()
        if bounds.admits_mtime_ns(st.st_mtime_ns)
    }

    def keep(cid: Optional[str], modified: Optional[str]) -> bool:
        if not cid or not allows_value(ast, "session_id", cid):
            return False
        # The database can lag a transcript, so either one being recent counts.
        if not prune or cid in fresh:
            return True
        stamp = _valid_ts(modified)
        return stamp is None or bounds.admits_mtime_ns(int(stamp.timestamp() * _NS))

    rows = _read_summaries(db_path, keep) if store_mtime_ns is not None else []
    result: List[_Conversation] = []
    listed: Set[str] = set()
    for row in rows:
        cid = str(row.get("conversation_id") or "")
        if not cid:
            continue
        # Recorded even when filtered, so the orphan scan cannot resurrect it.
        listed.add(cid)
        found = transcripts.get(cid)
        if not include_empty:
            uris = _workspace_uris(row.get("workspace_uris"))
            if any("/acp-listing-sessions/" in uri for uri in uris):
                continue
            steps = row.get("step_count")
            empty = (
                (steps or 0) <= 0 and not row.get("title") and not row.get("preview")
            )
            if empty and not found:
                continue
        result.append(_conversation(cid, store, profile, row, found, store_mtime_ns))

    for cid, found in transcripts.items():
        if cid not in listed:
            result.append(
                _conversation(cid, store, profile, None, found, store_mtime_ns)
            )

    if prune:
        result = [conv for conv in result if bounds.admits_mtime_ns(conv.mtime_ns)]
    return result


# -- transcript mapping -----------------------------------------------------


@dataclasses.dataclass
class _Header:
    first_ts: Optional[datetime.datetime] = None
    model: Optional[str] = None
    parent_id: Optional[str] = None


def _sender(obj: Dict[str, Any]) -> Optional[str]:
    """Return the parent announced by a subagent's step-0 system message."""
    if obj.get("type") != "SYSTEM_MESSAGE" or obj.get("step_index") != 0:
        return None
    match = re.search(
        rf"sender=({UUID_RE.pattern})", _extract_text(obj.get("content")), re.IGNORECASE
    )
    return match.group(1) if match else None


def _peek_header(path: Path) -> _Header:
    header = _Header()
    seen = 0

    def _visit(obj: Any) -> bool:
        nonlocal seen
        seen += 1
        if isinstance(obj, dict):
            header.first_ts = header.first_ts or _valid_ts(obj.get("created_at"))
            header.model = header.model or obj.get("model") or None
            header.parent_id = header.parent_id or _sender(obj)
        # Keep looking for a date past leading undated steps, so a session is
        # dated the same whether or not its events are streamed.
        dated = header.first_ts is not None
        return dated and (header.model is not None or seen >= _HEADER_LINES)

    get_resource(path).first_object(_visit)
    return header


_FENCED_HEADERS = (
    "[Orca: your other chats",
    "[Orca: your live work now",
    "[Orca: your items in Needs you",
    "[Orca: your MEMORY.md",
    "[Orca: your topic files",
    "[Orca: the latest lines of memory",
    "[Orca: your owner's lines",
    "[Your MEMORY.md changed",
)
_NOTICE_HEADERS = (
    "[Orca: you have no live work now",
    "[Orca: if you asked your owner",
    "[Orca: some saved chat messages",
)
_RULES_HEADER = "[Orca rules update"


def _skip_blank(lines: List[str], i: int) -> int:
    while i < len(lines) and not lines[i].strip():
        i += 1
    return i


def _skip_fence(lines: List[str], i: int) -> int:
    """Return the index after the fence opening at ``lines[i]``.

    An unclosed fence (truncated compact transcript) runs to the end.
    """
    if ">>>" in lines[i].split("<<<", 1)[1]:
        return i + 1
    depth = 1
    first_close = None
    for j in range(i + 1, len(lines)):
        token = lines[j].strip()
        if token == "<<<":
            depth += 1
        elif token == ">>>":
            first_close = first_close or j
            depth -= 1
            if depth == 0:
                return j + 1
    return first_close + 1 if first_close else len(lines)


def _skip_block(lines: List[str], i: int, fenced: bool) -> int:
    """Return the index after a bracketed header and, if ``fenced``, its fence."""
    end = i
    for j in range(i, min(i + 6, len(lines))):
        if fenced and "<<<" in lines[j]:
            return _skip_fence(lines, j)
        if lines[j].rstrip().endswith(("]", ":")):
            end = j
            break
    after = _skip_blank(lines, end + 1)
    if fenced and after < len(lines) and lines[after].lstrip().startswith("<<<"):
        return _skip_fence(lines, after)
    return end + 1


def _skip_rules(lines: List[str], i: int) -> int:
    """Return the index after a rules update, which ends with its guide lists."""
    heading = next(
        (
            j
            for j in range(i + 1, len(lines))
            if lines[j].startswith("## On-demand guides")
        ),
        None,
    )
    if heading is None:
        following = next(
            (j for j in range(i + 1, len(lines)) if lines[j].startswith("[Orca")),
            None,
        )
        return following if following is not None else i + 1
    j = heading
    while True:
        j = _skip_blank(lines, j + 1)
        bulleted = False
        while (
            j < len(lines)
            and lines[j].strip()
            and not lines[j].startswith(("[", "## "))
        ):
            bulleted = bulleted or lines[j].startswith("- ")
            j += 1
        if not bulleted:
            j = _skip_blank(lines, j)
            while (
                j < len(lines)
                and lines[j].startswith(("- ", "  "))
                and lines[j].strip()
            ):
                j += 1
        j = _skip_blank(lines, j)
        if j >= len(lines) or not lines[j].startswith("## Skills from linked projects"):
            return j


def _strip_orca_preambles(text: str) -> str:
    if "[Orca" not in text and "[Your MEMORY.md" not in text:
        return text
    lines = text.split("\n")
    kept: List[str] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        if line.startswith(_FENCED_HEADERS):
            i = _skip_block(lines, i, fenced=True)
            # The Needs-you block is followed by a one-line reading instruction.
            if line.startswith("[Orca: your items") and i < len(lines):
                if lines[i].startswith("If your owner's message answers one"):
                    i += 1
        elif line.startswith(_NOTICE_HEADERS):
            i = _skip_block(lines, i, fenced=False)
        elif line.startswith(_RULES_HEADER):
            i = _skip_rules(lines, i)
        else:
            kept.append(line)
            i += 1
    return re.sub(r"\n{3,}", "\n\n", "\n".join(kept))


def _clean_user_input(text: str) -> str:
    """Reduce a ``USER_INPUT`` body to what the sender actually asked."""
    opening, closing = "<USER_REQUEST>", "</USER_REQUEST>"
    start = text.find(opening)
    if start >= 0:
        start += len(opening)
        end = text.rfind(closing)
        if end >= start:
            text = text[start:end]
        else:
            text = re.split(
                r"<ADDITIONAL_METADATA>|<USER_SETTINGS_CHANGE>", text[start:]
            )[0]
    else:
        text = re.sub(
            r"<(ADDITIONAL_METADATA|USER_SETTINGS_CHANGE)>.*?</\1>",
            "",
            text,
            flags=re.DOTALL,
        )
    return _strip_orca_preambles(text).strip()


def _unquote_arg(value: Any) -> Any:
    if isinstance(value, str) and len(value) >= 2 and value[0] == value[-1] == '"':
        try:
            decoded = json.loads(value)
        except ValueError:
            return value
        if isinstance(decoded, str):
            return decoded
    return value


def _normalize_tool_calls(calls: List[Any], compact: bool) -> List[Any]:
    """Undo the compact transcript's second JSON encoding of string arguments."""
    if not compact:
        return calls
    result: List[Any] = []
    for call in calls:
        if isinstance(call, dict) and isinstance(call.get("args"), dict):
            args = {key: _unquote_arg(value) for key, value in call["args"].items()}
            call = {**call, "args": args}
        result.append(call)
    return result


def _generic_duration(content: str) -> Optional[float]:
    head = "\n".join(content.split("\n", 6)[:6])
    created = re.search(r"^Created At: *(\S+)", head, re.MULTILINE)
    completed = re.search(r"^Completed At: *(\S+)", head, re.MULTILINE)
    if not created or not completed:
        return None
    start, end = _valid_ts(created.group(1)), _valid_ts(completed.group(1))
    if start is None or end is None or end < start:
        return None
    return (end - start).total_seconds()


def _step_records(
    obj: Dict[str, Any],
    idx: int,
    conv: _Conversation,
    parent_id: Optional[str],
    session_model: Optional[str],
) -> List[Record]:
    """Map one transcript step to its normalized records."""
    step = obj.get("step_index")
    step = idx if step is None else step
    step_type = obj.get("type")
    source = obj.get("source")
    status = obj.get("status")
    error = obj.get("error")
    timestamp = _valid_ts(obj.get("created_at"))
    cwd, project = conv.cwd, conv.project

    meta: Dict[str, Any] = {
        "step_index": step,
        "status": status,
        "transcript_variant": conv.variant,
    }
    if obj.get("truncated_fields"):
        meta["truncated_fields"] = obj["truncated_fields"]

    def make(
        kind: str,
        role: str,
        subtype: Optional[str],
        content: str,
        suffix: str = "",
        model: Optional[str] = session_model,
        duration: Optional[float] = None,
        extra: Optional[Dict[str, Any]] = None,
    ) -> Record:
        return Record(
            tool=AntigravitySource.name,
            profile=conv.profile,
            session_id=conv.cid,
            record_id=f"{conv.cid}-{step}{suffix}",
            parent_id=parent_id,
            timestamp=timestamp,
            kind=kind,
            role=role,
            rec_type=step_type,
            subtype=subtype,
            content=content,
            path=conv.path,
            cwd=cwd,
            project=project,
            model=model,
            duration=duration,
            meta={**meta, **(extra or {})},
            raw=obj,
        )

    content = _extract_text(obj.get("content"))

    if step_type == "USER_INPUT":
        return [make("user", "user", source, _clean_user_input(content))]

    if step_type == "PLANNER_RESPONSE":
        model = obj.get("model") or session_model
        tokens = {
            key: obj[key]
            for key in ("input_tokens", "cache_read_tokens", "output_tokens")
            if obj.get(key) is not None
        }
        if error:
            tokens["error"] = error
        facets: List[Tuple[str, str, str, str]] = []
        thinking = _extract_text(obj.get("thinking"))
        if thinking:
            facets.append(("thinking", "thinking", thinking, "-thinking"))
        if content:
            facets.append(("agent", "response", content, ""))
        calls = obj.get("tool_calls")
        if isinstance(calls, list) and calls:
            calls = _normalize_tool_calls(calls, conv.variant == "compact")
            encoded = json.dumps(calls, ensure_ascii=False)
            facets.append(("tool_call", "tool_call", encoded, "-tool_call"))
        # Token counts belong to the step, so only its first record carries them.
        records = [
            make(
                kind,
                "assistant",
                subtype,
                text,
                suffix,
                model,
                extra=None if n else tokens,
            )
            for n, (kind, subtype, text, suffix) in enumerate(facets)
        ]
        if not records and error:
            records.append(
                make(
                    "meta",
                    "assistant",
                    "error",
                    _extract_text(error),
                    model=model,
                    extra=tokens,
                )
            )
        return records

    if step_type == "GENERIC":
        extra = {
            key: obj[key]
            for key in ("exit_code", "error", "status")
            if obj.get(key) is not None
        }
        return [
            make(
                "tool_output",
                "tool",
                "error" if error else status,
                content or _extract_text(error),
                duration=_generic_duration(content),
                extra=extra,
            )
        ]

    if step_type == "SYSTEM_MESSAGE":
        return [make("meta", "system", source, content)]

    if step_type in ("ERROR_MESSAGE", "CHECKPOINT"):
        subtype = "error" if error else source
        return [make("meta", "system", subtype, content or _extract_text(error))]

    return [make("other", "system", source, content)] if content else []


def _stream(
    conv: _Conversation,
    header: _Header,
    totals: Dict[str, Any],
) -> Iterator[Record]:
    """Yield a transcript's event records, filling ``totals`` as it goes."""
    parent_id = conv.parent_id or header.parent_id
    model = header.model

    def mapper(idx: int, obj: Any) -> Optional[List[Record]]:
        nonlocal parent_id, model
        # Partial trailing lines and non-object lines are not steps.
        if not isinstance(obj, dict):
            return None
        parent_id = parent_id or _sender(obj)
        model = model or obj.get("model") or None
        records = _step_records(obj, idx, conv, parent_id, model)
        ts = _valid_ts(obj.get("created_at"))
        if ts is not None:
            totals["first"] = totals.get("first") or ts
            totals["last"] = ts
        totals["steps"] = totals.get("steps", 0) + 1
        totals["parent_id"] = parent_id
        totals["model"] = model
        return records or None

    for records in get_resource(conv.transcript).iter_records(mapper):
        yield from records


def _session_record(
    conv: _Conversation,
    header: _Header,
    totals: Dict[str, Any],
) -> Record:
    title = str(conv.value("title") or "")
    preview = str(conv.value("preview") or "")
    content = title or preview
    if title and preview and preview != title:
        content = f"{title}\n{preview}"

    modified = _valid_ts(conv.value("last_modified_time"))
    start = (
        header.first_ts
        or totals.get("first")
        or _valid_ts(conv.value("last_user_input_time"))
        or modified
    )
    if start is None and conv.transcript is not None and conv.mtime_ns is not None:
        start = _valid_ts(conv.mtime_ns / _NS)
    end = modified or totals.get("last")
    duration = (end - start).total_seconds() if start and end and end >= start else None

    meta = {
        key: conv.value(key)
        for key in ("title", "preview", "status", "nesting_depth", "app_data_dir")
    }
    meta["workspace_uris"] = _workspace_uris(conv.value("workspace_uris"))
    if conv.variant:
        meta["transcript_variant"] = conv.variant

    return SessionRecord(
        tool=AntigravitySource.name,
        profile=conv.profile,
        session_id=conv.cid,
        record_id=conv.cid,
        parent_id=conv.parent_id or header.parent_id or totals.get("parent_id"),
        timestamp=start,
        end_timestamp=end,
        kind="session",
        role="session",
        rec_type="session",
        subtype="session",
        content=content,
        path=conv.path,
        cwd=conv.cwd,
        project=conv.project,
        model=header.model or totals.get("model"),
        record_count=conv.value("step_count") or totals.get("steps"),
        duration=duration,
        meta=meta,
        raw=conv.row,
    )


def _constrains(ast: Optional[QueryAST], field: str) -> bool:
    if isinstance(ast, Regex):
        return ast.field == field and ast.raw != ""
    if isinstance(ast, Not):
        return _constrains(ast.operand, field)
    if isinstance(ast, (And, Or)):
        return any(_constrains(op, field) for op in ast.operands)
    return False


class AntigravitySource(DataSource):
    """Source adapter for Antigravity and Orca ``agy`` session stores."""

    name = "antigravity"

    @property
    def default_paths(self) -> List[Path]:
        if self._paths:
            return self._paths
        home = Path.home()
        roots: List[Path] = []
        override = os.environ.get("ANTIGRAVITY_DIR", "").strip()
        if override:
            roots.append(Path(override).expanduser())
        gemini = home / ".gemini"
        roots.extend(
            gemini / name
            for name in ("antigravity-cli", "antigravity", "antigravity-ide")
        )
        orca = os.environ.get("ORCA_AGY_SESSIONS_DIR", "").strip()
        if orca:
            roots.append(Path(orca).expanduser())
        roots.append(home / "Library" / "Application Support" / "orca" / "agy-sessions")
        roots.append(home / ".config" / "orca" / "agy-sessions")
        return roots

    def admits(self, path: Path) -> bool:
        return any(True for _ in _iter_stores(path))

    def list(self, env: Optional[Dict[str, Any]] = None) -> Iterator[Record]:
        for path in self.admitted_paths(env):
            yield SourceRecord(
                tool=self.name,
                kind="source",
                record_id=self.name,
                path=str(path),
                profile=_infer_profile(path),
                content="",
            )

    def _conversations(
        self,
        env: Dict[str, Any],
        bounds: TimeBounds,
        ast: Optional[QueryAST] = None,
    ) -> List[_Conversation]:
        """Return distinct conversations across stores, oldest activity first."""
        stores: List[Tuple[Path, str]] = []
        seen_stores: Set[Tuple[int, int]] = set()
        for root in self.admitted_paths(env):
            profile = _infer_profile(root)
            # Decided per root, before any database is opened.
            if not allows_value(ast, "profile", profile):
                continue
            for store in _iter_stores(root):
                try:
                    st = store.stat()
                except OSError:
                    continue
                if (st.st_dev, st.st_ino) not in seen_stores:
                    seen_stores.add((st.st_dev, st.st_ino))
                    stores.append((store, profile))

        prune = bounds.since is not None and not env.get("disable_mtime_prune")
        include_empty = bool(env.get("include_empty"))

        def scan(item: Tuple[Path, str]) -> List[_Conversation]:
            return _scan_store(*item, bounds, prune, include_empty, ast)

        # A copied conversation is taken from whichever store has the most of it.
        def rank(conv: _Conversation) -> Tuple[bool, int]:
            return conv.transcript is not None, conv.mtime_ns or 0

        best: Dict[str, _Conversation] = {}
        for found in get_resource_manager().map(scan, stores):
            for conv in found:
                current = best.get(conv.cid)
                if current is None or rank(conv) > rank(current):
                    best[conv.cid] = conv

        result: List[_Conversation] = []
        seen_files: Set[Tuple[int, int]] = set()
        for conv in sorted(best.values(), key=lambda c: (c.mtime_ns or 0, c.cid)):
            if conv.identity is not None:
                if conv.identity in seen_files:
                    continue
                seen_files.add(conv.identity)
            result.append(conv)
        return result

    def sessions(self, env: Optional[Dict[str, Any]] = None) -> Iterator[Record]:
        env = env or {}
        bounds = self.time_bounds(env)
        if bounds.is_impossible:
            return
        records: List[Record] = []
        for conv in self._conversations(env, bounds):
            header = _Header()
            dated = _valid_ts(conv.value("last_user_input_time")) or _valid_ts(
                conv.value("last_modified_time")
            )
            # Listings stay on database metadata; open a log only to date a row.
            if dated is None and conv.transcript is not None:
                header = _peek_header(conv.transcript)
            records.append(_session_record(conv, header, {}))
        records.sort(key=_session_sort_key)
        yield from records

    def records(
        self, ast: QueryAST, env: Optional[Dict[str, Any]] = None
    ) -> Iterator[Record]:
        env = env or {}
        bounds = self.time_bounds(env)
        if bounds.is_impossible:
            return
        context = env.get("context") or 0
        need_session = allows_kind(ast, "session")
        need_events = context > 0 or any(
            allows_kind(ast, kind) for kind in _EVENT_KINDS
        )
        metadata_only = not need_events and not _constrains(ast, "content")

        for conv in self._conversations(env, bounds, ast):
            if conv.cwd is not None and not allows_value(ast, "cwd", conv.cwd):
                continue
            if conv.project is not None and not allows_value(
                ast, "project", conv.project
            ):
                continue

            header = _peek_header(conv.transcript) if conv.transcript else _Header()
            totals: Dict[str, Any] = {}
            if conv.transcript and not (metadata_only and conv.row is not None):
                for record in _stream(conv, header, totals):
                    if need_events:
                        yield record
            if need_session:
                yield _session_record(conv, header, totals)
