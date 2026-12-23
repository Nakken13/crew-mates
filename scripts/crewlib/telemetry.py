# -*- coding: utf-8 -*-
"""Token and tool usage read from the local Claude Code transcripts (docs/v2/V2_TARGET_ARCHITECTURE.md, D3).

Read on demand, from where the last import stopped. Only counts, sizes, tool and model names,
known command names and hashes salted by this store are kept: never the text of a prompt, a
command, a path or an output. The transcript format is undocumented: a file that no longer has
the expected fields is reported `unavailable` instead of giving wrong numbers.
Not in the transcripts, hence unknown: the tokens spent by a compaction, and the original size of
an output replaced by a hook or a mod.
Command: `telemetry import [--project DIR] [--transcript FILE] | summary [--since] [--session]`.
"""
import argparse
import collections
import datetime
import functools
import hashlib
import json
import os
import pathlib
import re
import secrets
import time

import crewlib
from crewlib import store

FORMAT = 1  # raise it when the parser reads more: every file is then read again
MAX_BAD_SHARE = 0.05
TOKENS = ("input", "output", "cache_read", "cache_write", "cache_write_1h", "cache_write_5m")
USAGE_KEYS = ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")

NAME_RE = re.compile(r"[A-Za-z0-9_.@:/\[\]-]{1,200}")
# Lines worth decoding: the others (attachments, request copies...) are most of some files.
MARKERS_RE = re.compile(rb'"assistant"|"tool_result"|"turn_duration"|"compact_boundary"')

_SEPARATOR_RE = re.compile(r"&&|\|\||[;|\n]")
_ASSIGNMENT_RE = re.compile(r"\w+=\S*")
_PREFIXES = {"sudo", "time", "env", "command", "npx", "bunx", "exec", "nohup"}
_SETUP = {"cd", "export", "set", "source", "pushd"}
# A command outside these lists is stored as `other`: its name could say something private.
_PROGRAMS = set("""awk bash bun cargo cat chmod claude cmake cp curl deno diff docker dotnet echo eslint find gh git go gradle
grep head jest jq kubectl ls make mkdir mv mvn mypy node npm perl pip playwright pnpm poetry powershell prettier printf
psql pwd pwsh py pytest python python3 rg rm ruby ruff sed sh sleep sort sqlite3 tail tar tee terraform test touch tsc
uv vite vitest wc wget which xargs yarn""".split())
_SUBCOMMANDS = {
    "git": set("""add am apply bisect blame branch checkout cherry-pick clean clone commit config diff fetch grep init log
ls-files merge mv pull push rebase remote reset restore rev-parse rm show stash status switch tag worktree""".split()),
    "gh": {"api", "issue", "pr", "release", "repo", "run", "workflow"},
    **dict.fromkeys(("npm", "pnpm", "yarn", "bun"), {"add", "build", "ci", "install", "lint", "run", "start", "test"}),
    "cargo": {"build", "check", "clippy", "fmt", "run", "test"},
    "go": {"build", "mod", "run", "test", "vet"},
    "docker": {"build", "compose", "exec", "logs", "ps", "run"},
}


def tables():
    return store.Tables("telemetry", [[
        "CREATE TABLE telemetry_meta(key TEXT PRIMARY KEY, value BLOB NOT NULL)",
        # project: salted hash, as the name would give the user's folders. name: `<session>.jsonl`
        # lines/bad: assistant lines seen and those without the expected fields
        "CREATE TABLE telemetry_file(path_hash TEXT PRIMARY KEY, name TEXT, project TEXT NOT NULL, format INTEGER NOT NULL, first_hash TEXT NOT NULL,"
        " offset INTEGER NOT NULL, size INTEGER NOT NULL, lines INTEGER NOT NULL, bad INTEGER NOT NULL, results INTEGER NOT NULL,"
        " available INTEGER NOT NULL, version TEXT)",
        # agent: NULL for the main conversation
        "CREATE TABLE telemetry_request(id TEXT PRIMARY KEY, project TEXT NOT NULL, session TEXT NOT NULL, agent TEXT, agent_type TEXT,"
        " at REAL NOT NULL, model TEXT NOT NULL, effort TEXT, input INTEGER NOT NULL, output INTEGER NOT NULL, cache_read INTEGER NOT NULL,"
        " cache_write INTEGER NOT NULL, cache_write_1h INTEGER, cache_write_5m INTEGER)",
        # error: NULL until the result is seen; output_chars: also when it has no text (image). target_hash: file of a read or an edit; output_hash: reads only
        "CREATE TABLE telemetry_tool(id TEXT PRIMARY KEY, project TEXT NOT NULL, session TEXT NOT NULL, agent TEXT, request TEXT NOT NULL,"
        " at REAL NOT NULL, tool TEXT NOT NULL, family TEXT, input_hash TEXT NOT NULL, target_hash TEXT, range_start INTEGER,"
        " range_limit INTEGER, output_chars INTEGER, output_hash TEXT, error INTEGER)",
        # No id: a forked session repeats the event, only its time is sure to be kept
        "CREATE TABLE telemetry_event(kind TEXT NOT NULL, at REAL NOT NULL, duration_ms INTEGER NOT NULL, project TEXT NOT NULL,"
        " session TEXT NOT NULL, PRIMARY KEY(kind, at, duration_ms))",
        "CREATE INDEX telemetry_request_at ON telemetry_request(at)",
        "CREATE INDEX telemetry_request_agent ON telemetry_request(agent)",
        "CREATE INDEX telemetry_tool_at ON telemetry_tool(at)",
    ]], {"telemetry_request": "at", "telemetry_tool": "at", "telemetry_event": "at"})


def _enabled():
    """An unknown value means off: a privacy setting must not be ignored because of a typo."""
    value = crewlib._hook()._claims_config().get("telemetry", "").split("#")[0]
    return value.strip().lower() in ("", "on", "true", "1", "yes", "oui")


# --- values -----------------------------------------------------------------

def _name(value):
    """`value` if it looks like an identifier, else None: free text is never stored."""
    return value if isinstance(value, str) and NAME_RE.fullmatch(value) else None


def _count(value):
    """`value` if it is a plausible count, else None."""
    return value if type(value) is int and 0 <= value < 2 ** 53 else None


def _dict(value):
    return value if isinstance(value, dict) else {}


def _time(value):
    """Epoch seconds of an ISO date, None if it is not one."""
    try:
        return datetime.datetime.fromisoformat(value).timestamp()
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _hash(salt, data):
    if isinstance(data, str):
        data = data.encode("utf-8", "surrogatepass")
    return hashlib.blake2b(data, key=salt, digest_size=12).hexdigest()


def _family(command):
    """Name of the first real command (`git status`, `pytest`), `other` when it is not a known one."""
    for part in _SEPARATOR_RE.split(command[:4000]):
        words = part.split()
        while words and (_ASSIGNMENT_RE.fullmatch(words[0]) or words[0] in _PREFIXES):
            words.pop(0)
        if not words or words[0] in _SETUP or words[0].startswith("#"):
            continue
        program = re.split(r"[/\\]", words[0].strip("\"'"))[-1].lower().removesuffix(".exe")
        if program in ("python", "python3", "py") and len(words) > 2 and words[1] == "-m" and words[2] in _PROGRAMS:
            return words[2]
        if program not in _PROGRAMS:
            return "other"
        sub = next((w for w in words[1:] if w in _SUBCOMMANDS.get(program, ())), None)
        return f"{program} {sub}" if sub else program
    return "other"


def _text_of(content):
    """Text of a tool result, None when it only has something else (image, reference)."""
    if not isinstance(content, list):
        return content if isinstance(content, str) else ""
    texts = [b["text"] for b in content if isinstance(b, dict) and isinstance(b.get("text"), str)]
    return "".join(texts) if texts or not content else None


# --- parsing ----------------------------------------------------------------

def _session(line):
    """Session of a line; the original one when a fork copied it with a mark."""
    return _name(_dict(line.get("forkedFrom")).get("sessionId")) or _name(line.get("sessionId"))


class _Chunk:
    """What the new lines of one transcript hold."""

    def __init__(self, salt, project, agent):
        self.salt, self.project, self.agent = salt, project, agent
        self.requests, self.tools, self.results, self.events = [], [], [], []
        self.lines = self.bad = 0
        self.version = None

    def add(self, raw):
        if not MARKERS_RE.search(raw):
            return
        try:
            line = json.loads(raw)
        except (ValueError, RecursionError):
            self.lines += 1
            self.bad += 1
            return
        kind = line.get("type") if isinstance(line, dict) else None
        if kind == "assistant":
            self._assistant(line)
        elif kind == "user":
            self._results(line)
        elif kind == "system" and line.get("subtype") in ("turn_duration", "compact_boundary"):
            self._event(line)

    def _assistant(self, line):
        message = _dict(line.get("message"))
        if message.get("model") == "<synthetic>":  # written by Claude Code itself: no request was made
            return
        self.lines += 1
        usage = _dict(message.get("usage"))
        tokens = [_count(usage.get(key)) for key in USAGE_KEYS]
        mid, model, session, at = _name(message.get("id")), _name(message.get("model")), _session(line), _time(line.get("timestamp"))
        if None in (mid, model, session, at, *tokens):
            self.bad += 1
            self.version = _name(line.get("version")) or self.version
            return
        split = _dict(usage.get("cache_creation"))
        self.requests.append((mid, self.project, session, self.agent, at, model, _name(line.get("effort")), *tokens,
                              _count(split.get("ephemeral_1h_input_tokens")), _count(split.get("ephemeral_5m_input_tokens"))))
        content = message.get("content")
        for block in content if isinstance(content, list) else []:
            if isinstance(block, dict) and block.get("type") == "tool_use":
                self._tool(block, mid, session, at)

    def _tool(self, block, mid, session, at):
        tool_id, tool, data = _name(block.get("id")), _name(block.get("name")), _dict(block.get("input"))
        if not tool_id or not tool:
            return
        command, target = data.get("command"), data.get("file_path") or data.get("notebook_path")
        is_command = tool in ("Bash", "PowerShell") and isinstance(command, str)
        if is_command:  # the description is free text that changes from one call to the next
            data = {**{k: v for k, v in data.items() if k != "description"}, "command": " ".join(command.split())}
        self.tools.append((
            tool_id, self.project, session, self.agent, mid, at, tool, _family(command) if is_command else None,
            _hash(self.salt, json.dumps(data, sort_keys=True)),
            _hash(self.salt, os.path.normcase(os.path.normpath(target))) if isinstance(target, str) else None,
            _count(data.get("offset")), _count(data.get("limit"))))

    def _results(self, line):
        content = _dict(line.get("message")).get("content")
        for block in content if isinstance(content, list) else []:
            if isinstance(block, dict) and block.get("type") == "tool_result" and _name(block.get("tool_use_id")):
                text = _text_of(block.get("content"))
                self.results.append((None if text is None else len(text), int(block.get("is_error") is True),
                                     None if text is None else _hash(self.salt, text), block["tool_use_id"]))
                self.version = self.version or _name(line.get("version"))

    def _event(self, line):
        at, session = _time(line.get("timestamp")), _session(line)
        is_turn = line["subtype"] == "turn_duration"
        duration = _count(line.get("durationMs")) if is_turn else 0
        if None not in (at, session, duration):
            self.events.append(("turn" if is_turn else "compaction", at, duration, self.project, session))

    def save(self, db):
        """Write the rows; {kind: number of new ones}."""
        def requests():
            return db.execute("SELECT count(*) FROM telemetry_request").fetchone()[0]

        before = requests()  # the row count of an upsert includes the updated rows
        db.executemany(
            "INSERT INTO telemetry_request(id, project, session, agent, at, model, effort, input, output, cache_read, cache_write,"
            " cache_write_1h, cache_write_5m) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET"
            # One message is on several lines, the first ones possibly written before the end of the answer
            + ", ".join(f" {c} = max({c}, excluded.{c})" for c in ("input", "output", "cache_read", "cache_write")) + ","
            + ", ".join(f" {c} = coalesce(max({c}, excluded.{c}), {c}, excluded.{c})" for c in ("cache_write_1h", "cache_write_5m")),
            self.requests)
        tools = db.executemany("INSERT OR IGNORE INTO telemetry_tool(id, project, session, agent, request, at, tool, family, input_hash, target_hash,"
                               " range_start, range_limit) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", self.tools)
        db.executemany("UPDATE telemetry_tool SET output_chars = ?, error = ?, output_hash = CASE tool WHEN 'Read' THEN ? END WHERE id = ?",
                       self.results)
        events = db.executemany("INSERT OR IGNORE INTO telemetry_event VALUES (?,?,?,?,?)", self.events)
        return {"requests": requests() - before, "tools": max(tools.rowcount, 0), "events": max(events.rowcount, 0)}


# --- location ---------------------------------------------------------------

def _encode(path):
    """Name Claude Code gives to the transcript folder of a directory."""
    return re.sub(r"[^A-Za-z0-9]", "-", str(path)).lower()


def _real(path):
    return os.path.normcase(os.path.realpath(path))


def _roots(root):
    """Real paths of the checkouts sharing the Git repository of `root`, the main one first.
    Read from Git's own files: starting `git` would take most of the time of an import with nothing new."""
    main = crewlib._hook()._resolve_main_root(pathlib.Path(root))
    found = [os.path.realpath(main)]
    for entry in sorted((main / ".git" / "worktrees").glob("*/gitdir")):
        try:  # `<worktree>/.git`, relative to the entry with `worktree.useRelativePaths`
            found.append(os.path.realpath((entry.parent / entry.read_text(encoding="utf-8").strip()).parent))
        except (OSError, ValueError):
            continue
    return found


def _header(path):
    """(directory where the session started or None, ids of the sessions it derives from)."""
    cwd, parents = None, set()
    with path.open("rb") as fh:
        for n, raw in enumerate(fh):
            if n >= 500 or (cwd and n >= 20):
                break
            if b'"cwd"' not in raw and b'"derived-from"' not in raw:
                continue
            try:
                line = _dict(json.loads(raw))
            except (ValueError, RecursionError):
                continue
            if cwd is None and isinstance(line.get("cwd"), str):
                cwd = line["cwd"]
            sessions = line.get("sessions") if line.get("type") == "derived-from" else None
            parents.update(s["id"] for s in (sessions if isinstance(sessions, list) else []) if isinstance(s, dict) and isinstance(s.get("id"), str))
    return cwd, parents - {path.stem}


def _checkout(path):
    """Nearest folder with a `.git` at or above `path`, None outside a repository."""
    return next((str(p) for p in (path, *path.parents) if (p / ".git").exists()), None)


def _is_ours(cwd, roots):
    """`cwd` is in one of the checkouts and not in another repository nested there (submodule, vendored
    project), or in a batch worktree removed since."""
    path = _real(cwd)
    for root in map(os.path.normcase, roots):
        if path == root or path.startswith(root.rstrip(os.sep) + os.sep):
            if _checkout(pathlib.Path(path)) == _checkout(pathlib.Path(root)):
                return True
    return path.startswith(os.path.normcase(roots[0]) + "-batch-") and not os.path.exists(cwd)


def _folders(root, roots):
    """[(folder, whether its name is exactly that of a checkout)] of the transcript folders that may be ours."""
    base = pathlib.Path(os.environ.get("CLAUDE_CONFIG_DIR") or pathlib.Path.home() / ".claude") / "projects"
    exact = {_encode(p) for p in (root, *roots)}
    starts = tuple(name[:200] for name in exact)  # Claude Code shortens the longest names
    base = base.resolve()  # a transcript has one path, hence one key
    return [(folder, folder.name.lower() in exact) for folder in (sorted(base.iterdir()) if base.is_dir() else [])
            if folder.name.lower().startswith(starts) and folder.is_dir()]


def _originals_first(sessions, parents):
    """{session: rank}: in the given order, except that the sessions it derives from come before.
    Each one is visited once, without recursion: a chain of `/clear` has no length limit."""
    rank, seen, known = {}, set(), set(sessions)
    for start in sessions:
        stack = [start]
        while stack:
            session = stack[-1]
            seen.add(session)
            before = [p for p in parents.get(session, ()) if p in known and p not in seen]  # `seen`: also ends a cycle
            if before:
                stack.append(before[0])
            else:
                rank.setdefault(session, len(rank))
                stack.pop()
    return rank


def _transcripts(folders, roots):
    """[(path, name in its folder, agent id or None)] of our sessions, a copied session always after
    its original: the first one imported keeps the messages they share."""
    found, parents = [], {}
    is_ours = functools.lru_cache(None)(lambda cwd: _is_ours(cwd, roots))  # most sessions start in the same place
    for folder, exact in folders:
        ours = {}  # session -> bool: `a/b`, `a_b` and `a-b` share the same folder
        for path in [*folder.glob("*.jsonl"), *folder.glob("*/subagents/**/*.jsonl")]:
            rel = path.relative_to(folder)
            is_agent = len(rel.parts) > 1
            session = rel.parts[0] if is_agent else path.stem
            try:
                info = path.stat()
                if session not in ours:
                    cwd, parents[session] = _header(path)
                    ours[session] = is_ours(cwd) if cwd else exact
            except OSError:  # purged meanwhile
                continue
            if ours[session]:
                created = getattr(info, "st_birthtime", info.st_ctime if os.name == "nt" else info.st_mtime)
                found.append((session, is_agent, created, path, rel.as_posix()))

    found.sort(key=lambda f: f[2])
    rank = _originals_first([f[0] for f in found if not f[1]], parents)
    found.sort(key=lambda f: (rank.get(f[0], -1), *f[1:]))
    return [(path, name, _name(path.stem.removeprefix("agent-")) if is_agent else None) for _, is_agent, _, path, name in found]


# --- import -----------------------------------------------------------------

_FILE_COLUMNS = "path_hash, name, project, format, first_hash, offset, size, lines, bad, results, available, version"
_File = collections.namedtuple("_File", _FILE_COLUMNS)


def _read_new(path, known, fresh, agent, salt):
    """(chunk, new file state), None when nothing changed. `fresh`: state of a file never read."""
    with path.open("rb") as fh:
        size = os.fstat(fh.fileno()).st_size
        first = fh.readline()
        if not first.endswith(b"\n"):
            return None
        first_hash = _hash(salt, first)
        same = known is not None and (known.first_hash, known.format) == (first_hash, FORMAT)
        if same and known.size == size:
            return None
        if not same or size < known.size or not known.available:
            known = fresh._replace(first_hash=first_hash)
        chunk, offset = _Chunk(salt, known.project, agent), known.offset
        fh.seek(offset)
        for raw in fh:
            if not raw.endswith(b"\n"):  # still being written
                break
            offset += len(raw)
            chunk.add(raw)
    lines, bad, results = known.lines + chunk.lines, known.bad + chunk.bad, known.results + len(chunk.results)
    available = bad <= MAX_BAD_SHARE * lines and (lines > 0 or results == 0)
    return chunk, known._replace(offset=offset, size=size, lines=lines, bad=bad, results=results, available=int(available),
                                 version=None if available else chunk.version or known.version)


def _salt(st):
    """Key of the hashes, made once per store. None when the store is unavailable."""
    query = "SELECT value FROM telemetry_meta WHERE key = 'salt'"
    rows = st.read(query)
    if rows == []:  # written only then: a summary must not wait for another session's import
        st.write(lambda db: db.execute("INSERT OR IGNORE INTO telemetry_meta VALUES ('salt', ?)", (secrets.token_bytes(32),)))
        rows = st.read(query)
    return rows[0][0] if rows else None


def _fill_agent_types(st, transcripts):
    """The type of a subagent is in a side file, which may be written after its first lines."""
    missing = {r[0] for r in st.read("SELECT DISTINCT agent FROM telemetry_request WHERE agent IS NOT NULL AND agent_type IS NULL") or []}
    found = []
    for path, _, agent in transcripts:
        if agent in missing:
            try:
                kind = _name(_dict(json.loads(path.with_suffix(".meta.json").read_bytes())).get("agentType"))
            except (OSError, ValueError):
                continue
            if kind:
                found.append((kind, agent))
    if found:
        st.write(lambda db: db.executemany("UPDATE telemetry_request SET agent_type = ? WHERE agent = ?", found))


def _unavailable(st, project):
    """Files whose format is not known; raises OSError when the store cannot tell."""
    rows = st.read("SELECT name, version FROM telemetry_file WHERE project = ? AND NOT available ORDER BY name", (project,))
    if rows is None:
        raise OSError(st.reason)
    return [{"file": name, "version": version} for name, version in rows]


def import_new(root, transcript=None):
    """Import what the transcripts of the project at `root` have gained since the last time."""
    roots = _roots(root)
    folders = _folders(root, roots)
    if transcript:
        path = pathlib.Path(transcript).resolve()
        if not path.is_file():
            return {"ok": False, "error": f"no such transcript: {path}"}
        if not _is_ours(_header(path)[0] or os.devnull, roots):
            return {"ok": False, "error": f"not a session of {roots[0]}: {path} (for another project, use --project)"}
        # `<folder>/<session>.jsonl`, or `<folder>/<session>/subagents/**/agent-*.jsonl`
        folder = next((p.parent.parent for p in path.parents if p.name == "subagents"), path.parent)
        folders += [(folder, False)] if _real(folder) not in [_real(f) for f, _ in folders] else []
    transcripts = _transcripts(folders, roots)
    added, read, unreadable = collections.Counter(requests=0, tools=0, events=0), 0, []
    with store.open(tables) as st:
        salt = _salt(st)
        known = {r[0]: _File(*r) for r in st.read(f"SELECT {_FILE_COLUMNS} FROM telemetry_file") or []} if salt else {}
        if st.reason or not salt:
            return {"ok": False, "error": st.reason or "local store unavailable"}
        project = _hash(salt, _real(roots[0]))
        for path, name, agent in transcripts:
            key = _hash(salt, os.path.normcase(path))
            fresh = _File(key, _name(name), project, FORMAT, "", 0, 0, 0, 0, 0, 1, None)
            try:
                new = _read_new(path, known.get(key), fresh, agent, salt)
            except OSError as exc:
                unreadable.append({"file": name, "error": type(exc).__name__})
                continue
            if new is None:
                continue
            chunk, state = new
            gained = {}

            def save(db):
                if state.available:
                    gained.update(chunk.save(db))
                db.execute(f"INSERT OR REPLACE INTO telemetry_file({_FILE_COLUMNS}) VALUES ({','.join('?' * len(state))})", state)

            if not st.write(save):
                return {"ok": False, "error": st.reason, "added": dict(added)}
            read += 1
            added.update(gained)
        _fill_agent_types(st, transcripts)
        try:
            unavailable = _unavailable(st, project)
        except OSError as exc:
            return {"ok": False, "error": str(exc), "added": dict(added)}
        return {"ok": True, "state": "ok", "added": dict(added), "files": {"seen": len(transcripts), "read": read},
                "unavailable": unavailable, "unreadable": unreadable}


# --- summary ----------------------------------------------------------------

def _since(text):
    """Epoch seconds of `YYYY-MM-DD` (local midnight), an ISO date and time, or `<n>d` (last n days)."""
    days = re.fullmatch(r"(\d{1,5})d", text)
    at = time.time() - int(days[1]) * store.DAY_SEC if days else _time(text)
    if at is None:
        raise ValueError(f"--since: expected YYYY-MM-DD or <n>d, got {text!r}")
    return at


def summary(root, since=None, session=None):
    """Totals of the imported rows. A figure that is not known is None or `unknown`, never 0."""
    try:
        after = _since(since) if since else None
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    # None when a request does not give the figure: a partial sum would look complete
    sums = ", ".join(f"CASE WHEN count({c}) = count(*) THEN sum({c}) END" for c in TOKENS)
    with store.open(tables) as st:
        def rows(sql, args=None):
            found = st.read(sql, params if args is None else args)
            if found is None:
                raise OSError(st.reason)
            return found

        def per(column):
            return {name: {"requests": n, **dict(zip(TOKENS, tokens))} for name, n, *tokens in
                    rows(f"SELECT {column} AS name, count(*), {sums} FROM telemetry_request WHERE {where} GROUP BY name ORDER BY name")}

        try:
            salt = _salt(st)
            if not salt:
                raise OSError(st.reason or "local store unavailable")
            project = _hash(salt, _real(_roots(root)[0]))
            where, params = "project = ?", [project]
            if after is not None:
                where += " AND at >= ?"
                params.append(after)
            if session:
                where += " AND session = ?"
                params.append(session)
            requests, sessions, *tokens = rows(f"SELECT count(*), count(DISTINCT session), {sums} FROM telemetry_request WHERE {where}")[0]
            tools = {}
            for tool, family, *values in rows("SELECT tool, family, count(*), total(error), total(output_chars), sum(output_chars IS NULL)"
                                              f" FROM telemetry_tool WHERE {where} GROUP BY tool, family ORDER BY tool, family"):
                figures = dict(zip(("calls", "errors", "output_chars", "unknown_size"), map(int, values)))
                entry = tools.setdefault(tool, {**dict.fromkeys(figures, 0), "families": {}})
                for name, value in figures.items():
                    entry[name] += value
                if family:
                    entry["families"][family] = figures
            events = {kind: (n, ms) for kind, n, ms in
                      rows(f"SELECT kind, count(*), sum(duration_ms) FROM telemetry_event WHERE {where} GROUP BY kind")}
            by_model = per("model")
            by_agent = per("CASE WHEN agent IS NULL THEN 'main' ELSE coalesce(agent_type, 'unknown agent') END")
            unavailable = _unavailable(st, project)
            skipped = rows("SELECT total(bad) FROM telemetry_file WHERE project = ? AND available", (project,))
        except OSError as exc:
            return {"ok": False, "error": str(exc)}
    turns, active_ms = events.get("turn", (None, None))  # some sessions do not record them
    state = ("partial" if unavailable else "ok") if requests else ("unavailable" if unavailable else "empty")
    return {"ok": True, "state": state, "requests": requests, "sessions": sessions,
            "tokens": dict(zip(TOKENS, tokens)) if requests else None, "by_model": by_model, "by_agent": by_agent, "tools": tools,
            "turns": turns, "active_ms": active_ms,
            "compactions": {"count": events.get("compaction", (0, 0))[0], "tokens": "unknown"},
            "skipped_lines": int(skipped[0][0]), "unavailable": unavailable}


def cli(argv):
    parser = argparse.ArgumentParser(prog="crew_tools.py telemetry")
    actions = parser.add_subparsers(dest="action", required=True)
    load = actions.add_parser("import", help="read what the transcripts gained since the last import")
    load.add_argument("--transcript", help="a transcript of this project, when its folder is not the usual one")
    show = actions.add_parser("summary", help="totals of what was imported")
    show.add_argument("--since", help="YYYY-MM-DD or <n>d")
    show.add_argument("--session", help="session id")
    for action in (load, show):
        action.add_argument("--project", help="another project (default: this one, with its worktrees)")
    args = parser.parse_args(argv)
    if not _enabled():
        return {"ok": True, "state": "off"}
    root = pathlib.Path(args.project or crewlib.main_root())
    return import_new(root, args.transcript) if args.action == "import" else summary(root, args.since, args.session)
