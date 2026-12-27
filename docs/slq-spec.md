---
doc-graph: "When there is an intention to amend this document, first Adhere to [dc-doc-spec]; otherwise, do not modify."
---

# SLQ Product Specification

## Purpose

Specify the consumer-visible behavior of the `slq` command, the FBR query language, and the `Record` schema.

## Public Surface

### CLI

| Surface    | Syntax                                 | Default     | Notes                                                    |
| ---------- | -------------------------------------- | ----------- | -------------------------------------------------------- |
| query      | `slq query [flags] <fbr-expr>`         | —           | all positional arguments joined into one expression      |
|            | `slq <fbr-expr>`                       | —           | shortcut for recognized FBR prefixes                     |
| help       | `slq`                                  | —           | print usage and exit                                     |
| list       | `slq ls`                               | all sources | list data sources and the record fieldspec               |
|            | `slq ls [source]`                      | all sources | list source sessions                                     |
|            | `slq ls fields`                        | —           | list the record fields (field name and format)           |
| context    | `-C N`, `--context N`                  | disabled    | grep-style output with N lines of context around matches |
| stats      | `--stats`                              | disabled    | consume cursor and emit `kind='stats'` records           |
| width      | `-w`, `--width`                        | `ls`        | pre-calculate column widths and align `plain` TTY output |
| stream     | `-s`, `--stream`                       | `query`     | stream `plain` TTY output without pre-calculating widths |
| format     | `-f {plain,json,text}`                 | `plain`     | global output format for every command                   |
| fields     | `-F FIELDS`, `--fields FIELDS`         | default set | comma-separated display projection                       |
| time range | `--since`, `--until`                   | —           | filter by `timestamp`                                    |
| limit      | `-n N`, `--limit N`                    | no limit    | stop after N records                                     |

The implicit query shortcut recognizes expressions beginning with `:`, `/`, `(`, `!`, or the word `not`.

### FBR Grammar

```text
expr      := or_expr
or_expr   := and_expr (('|' | 'or' | ',') and_expr)*
and_expr  := not_expr (('&' | 'and' | ws)? not_expr)*
not_expr  := ('!' | 'not')? primary
primary   := fbr | global | '(' expr ')'
fbr       := ':' field? delim regex delim
global    := delim regex delim
field     := [A-Za-z_][A-Za-z0-9_]*
delim     := any non-whitespace, non-alphanumeric, non-underscore char
             except: ! & | ( ) , :
regex     := any non-empty string not containing the chosen delim
ws        := one or more whitespace characters
```

`!` and `not` are NOT; `|` and `,` are OR; `&` and adjacency are AND. Precedence: `!`/`not` > `&`/adjacency > `|`/`or`/`,`.

A `field` is a canonical `Record` field name or an unambiguous prefix. If a prefix matches more than one field, the parser reports an error listing the possible matches. A field name with no regex (e.g. `:kind`) is a display-only term: it selects that column for output without filtering.

### Record Fields

Every source and every output record uses:

- `tool`, `session_id`, `record_id`, `parent_id`, `short_hash` (computed)
- `timestamp`, `end_timestamp`
- `kind`, `role`, `rec_type`, `subtype`
- `content`, `path`, `cwd`, `profile`, `project`, `model`
- `record_count`, `duration` (session rows)
- `meta`, `raw`

### Default Output

Plain output selects columns from the query by default. If the query contains only filter terms, those fields are displayed. If the query contains display-only terms (`:<field>` with no regex), the output shows exactly those selected fields, in order. `-F/--fields` overrides this auto-projection.

`content` is sanitized before truncation: embedded newlines expand to `[lf]`, tabs become spaces, and terminal escape sequences and unsafe controls are removed. This keeps each record on one output line and prevents captured controls from affecting a TTY. The displayed content is then limited to 240 characters, with ` ... [truncated]` appended when necessary. When a query supplies a raw match offset, `slq` converts it to the corresponding sanitized display offset before selecting the window, so the matched text remains at position 0. `timestamp` renders as `YYYY-MM-DD HH:MM:SS`.

When `plain` output is written to a TTY, it is rendered as an aligned, headerless table. For `slq ls` and `slq ls <source>` the table is pre-calculated so every row is aligned globally. For `query` output the table is streamed by default: each record is emitted as it is produced, and column widths may increase (but never decrease) as wider records arrive. Long content that would exceed a column is wrapped, with very long tokens broken at the column boundary. `-w`/`--width` opts out of streaming and pre-calculates column widths from the full result set; `-s`/`--stream` opts into streaming even for `ls`. When it is piped or redirected, it is tab-separated.

`slq ls` (source listing) defaults to the fields `tool` and `path`. `slq ls <source>` defaults to the fields `timestamp` and `short_hash`, giving a compact, human-readable session index. The `short_hash` is a source-specific short identifier computed on demand; codex, claude, cursor, and antigravity use the first eight characters of the session or conversation UUID, while devin uses a 12-16 character hyphen-bounded slug.

### Field Discovery

`slq ls fields` lists every canonical `Record` field as `field_name` and `field_type` (the renderer/format used by `record_value`). `slq ls` (bare `ls`) lists the configured data sources and then the field spec, so users can see both the source names and the field names available for FBR queries.

## Behavior

### Default Query Semantics

A query evaluates to a lazy `Cursor` of `Record`s. By default both event and session records are materialized unless the AST proves a row type cannot match. For event-only searches the user adds `! :kind/session/` or selects event kinds explicitly.

A field name with no regex (`:<field>`) is a display-only term. It selects the field for output but does not constrain records. If a query contains any display-only terms, the output shows exactly those fields; otherwise it shows the fields used by the filter terms.

### Source Availability and Discovery

`slq` supports Linux and macOS. Windows is not supported.

A source declares candidate discovery roots without testing the host. A candidate root becomes an admitted path when it exists, satisfies the source's admission predicate, and is distinct from its other roots by filesystem identity. A source is available when it has at least one admitted path.

`slq ls` emits one row per admitted path. An unavailable source contributes no rows. `slq ls <source>` on a known but unavailable source warns on stderr, emits no rows, and exits 0; an unknown source exits 2. Queries skip unavailable sources without a diagnostic.

The `antigravity` source reads the session logs written by the Antigravity CLI, app, and IDE, and by Orca-hosted `agy` chats. Its candidate roots are, in order:

1. `$ANTIGRAVITY_DIR`, when set
2. `~/.gemini/antigravity-cli`, `~/.gemini/antigravity`, and `~/.gemini/antigravity-ide`
3. `$ORCA_AGY_SESSIONS_DIR`, when set
4. `~/Library/Application Support/orca/agy-sessions` and `~/.config/orca/agy-sessions`

A root is at most two levels deep. It is either a *store* itself or a container whose immediate, non-hidden child directories are stores. A store holds `conversation_summaries.db`, a `brain/` directory, or both. `slq ls` lists admitted roots, not the stores inside a container.

`profile` is `cli`, `app`, `ide`, or `orca` according to the root; any other root uses its directory name. A `:profile/.../` filter skips non-matching roots before any database is opened.

Session metadata comes from the summary database and events come from the conversation's transcript. `transcript_full.jsonl` is preferred and `transcript.jsonl` is the fallback; the two are never merged. A conversation with a transcript but no database row is still reported. A conversation found in more than one store is reported once, from the copy that has a transcript and the latest activity.

A session row's `content` is the conversation title and preview, not the concatenated event text. User `content` is reduced to what the sender asked: the request wrapper, injected metadata and settings blocks, and Orca context preambles are removed, while `raw` keeps the original step. Conversations with no title, preview, steps, or transcript are hidden, as are ACP listing probes.

The source is private and read-only:

- It opens the summary database in SQLite read-only mode and never modifies rows or the database file. SQLite may create `-wal` and `-shm` sidecars beside a database in WAL mode.
- It never selects the opaque `raw_summary` column.
- It reads only the summary database and the two transcript files of each conversation. A conversation id must be a UUID before it is used in a path.
- It makes no network connection and starts no process.

### Platform Primitives

`src/slq/platform.py` exposes the POSIX process and path primitives used by the package:

- `logical_cwd()` returns the working directory, preserving the absolute `PWD` spelling when it names the process working directory.
- `same_path(a, b)` returns true when two paths name the same filesystem object, including a symlink and its target.
- `compatible_python(root)` returns `<root>/.venv/bin/python` only when it is the running interpreter or can execute and report the same machine, byte order, word size, Python version, and implementation; otherwise it returns `sys.executable`.
- `exec_or_run(argv)` currently runs `argv` as a child process. It is reserved for a future interactive process-replacement path.

`uv sync` installs the project into a host-owned virtual environment. `uv run slq` and `uv tool install` invoke `slq.cli:main` through the generated console script.

### Source Pushdown

A `DataSource` may skip files or rows based on `tool`, `session`, `date`, `path`, `cwd`, `project`, `kind`, and `content` constraints. File-based sources read files through the `ResourceManager`, which opens each file once and provides a seekable cursor and line-offset cache. Database-backed sources translate applicable AST filters into source-specific queries; the Devin and Cursor sources build parameterized SQLite predicates so regex, kind, timestamp, and session filters run in the database. When a Devin query needs session rows or `-C` context, the database narrows only to whole sessions, so a session row always aggregates every one of its events and context changes no matches.

`--since` and `--until` are inclusive UTC bounds on each record's `timestamp`; a value without an offset is read as UTC, and a record without a timestamp is not excluded. Sources also use the bounds to avoid reading storage:

- `--since` skips a JSONL session file, or an Antigravity conversation, last written more than 60 seconds before the bound.
- `--since` skips the events of a Cursor composer whose `lastUpdatedAt` is more than 7 days before the bound, undated events included; a header can trail its newest event, hence the margin. A composer without a readable `lastUpdatedAt` is always read.
- `--until` never skips anything by modification time or session start time, because a recently written file or a resumed session can still hold early events. Codex skips date directories that begin well after the bound.
- A `--since` later than `--until` matches nothing and reads no logs.
- With `-C`, the bounds select matches only. Context records may fall outside them.

With `--since` or `-n`, Codex reads the most recently written rollouts first, so results are not in path order. Within a rollout larger than 4 MB, `--since` also starts reading near the first event inside the bound and skips a rollout whose last events precede it. It reads the whole rollout when the query needs a session row that can match, or when the timestamps it samples are missing or run backwards.

A Codex record without its own `id` is identified as `<session_id>-<byte offset of its line>`.

### Parallel Listing

File-based `DataSource.sessions()` partitions the sorted file list and runs each chunk through the `WorkQueue`, a process-wide scheduler. The queue starts with one worker. If a queued chunk waits longer than the default quantum (10 ms) without an idle worker, a new worker is spawned, up to `nproc - 1`. The default worker cap can be overridden with the `SLQ_WORKERS` environment variable. Database-backed sources use their own metadata queries and do not need the `WorkQueue`.

### Output

- `plain`: default fields or selected fields. On a TTY it is an aligned, headerless table; when piped or redirected it is tab-separated. `content` is limited after display sanitization and `timestamp` is rendered in `YYYY-MM-DD HH:MM:SS` form.
- `json`: JSON objects for each record, optionally field-projected.
- `text`: TTY-aware aligned table rendering with headers using the `present` text-format library.

### Stats Overlay

`-s`/`--stats` consumes the cursor and yields a summary `Record` with `kind='stats'` and `meta.total`, `meta.by_tool`, `meta.by_kind`, `meta.by_day`. The summary is itself a record and can be output in any format.

### Diagnostics

- Unknown field, in a query or in `-F`: error listing valid field names; exit 2.
- Invalid regex: error with the failing pattern.
- Empty regex: error; use `/.*/` to match all values.
- Invalid timestamp: error naming the rejected `--since` or `--until` value; exit 2.
- Unavailable source: `slq ls <source>` warns with the unmatched candidate roots and exits 0.
- Unknown source: error naming the source; exit 2.

## Precision and Gaps

- `record_count` and `duration` are available only on `kind=session` records.
- Multi-GB single session files are read once per process through the `ResourceManager`, which maintains line byte-offsets for seeking and an in-memory cache of parsed objects. Full content is still parsed for queries, but `ls` reads only metadata.
- Database-backed sources (such as devin) open one connection per query and push applicable filters down to the database. A custom SQLite `REGEXP` UDF supports FBR regex terms.
- Cursor stores conversations in `state.vscdb` under macOS and Linux candidate paths. Its ISO-8601 and epoch-millisecond timestamps normalize to UTC in SQL pushdown and Python records, including ISO values with an explicit offset.
- A Cursor event-stream database failure is re-raised to the iterator consumer instead of leaving the consumer waiting for a completion marker.
- Discovery is owned by `DataSource.default_paths` and the source's admission predicate; there are no per-source path flags.
- `--since` pruning trusts file modification times. A log that was copied, restored, or synced with an older modification time can be skipped although it holds events inside the range. There is no CLI flag to turn this pruning off.
- Starting inside a Codex rollout assumes it is append-only, with timestamps that do not run backwards by more than 60 seconds. Only sampled lines are checked, and an undated line before the starting point is not returned.
- Antigravity token counts and other per-step extras are available in `meta`. The layout is not a published format and may change between Antigravity releases.
- Date matching is regex against the rendered `YYYY-MM-DD HH:MM:SS` timestamp string; no numeric comparison operators exist yet.