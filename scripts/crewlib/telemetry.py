# -*- coding: utf-8 -*-
"""Token and tool usage read from the local Claude Code transcripts (docs/v2/V2_TARGET_ARCHITECTURE.md, D3).

Read on demand, from where the last import stopped. Only counts, sizes, tool and model names,
known command names and hashes salted by this store are kept: never the text of a prompt, a
command, a path or an output. The transcript format is undocumented: a file that no longer has
the expected fields is reported `unavailable` instead of giving wrong numbers.
Not in the transcripts, hence unknown: the tokens spent by a compaction, and the original size of
an output replaced by a hook or a mod.
Command: `telemetry import [--project DIR] [--transcript FILE] | summary [--since] [--session]
| snapshot --out FILE [--since] [--until]`.
"""
import argparse
import collections
import contextlib
import datetime
import functools
import hashlib
import json
import os
import pathlib
import re
import secrets
import statistics
import time

import crewlib
from crewlib import doctor, store

SHELLS = ("Bash", "PowerShell")
FORMAT = 3  # raise it when the parser reads more: every file is then read again
MAX_BAD_SHARE = 0.05
TOKENS = ("input", "output", "cache_read", "cache_write", "cache_write_1h", "cache_write_5m")
USAGE_KEYS = ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")

NAME_RE = re.compile(r"[A-Za-z0-9_.@:/\[\]-]{1,200}")
# Lines worth decoding: the others (attachments, request copies...) are most of some files.
MARKERS_RE = re.compile(rb'"assistant"|"tool_result"|"turn_duration"|"compact_boundary"')

_SEPARATOR_RE = re.compile(r"&&|\|\||[;|\n]")
_ASSIGNMENT_RE = re.compile(r"\w+=\S*")
_SUBSHELL_RE = re.compile(r"^\s*(?:(?:\w+=)?\$?\(\s*)*")  # `(cd a`, `X=$(git status`
_PREFIXES = {"sudo", "time", "env", "command", "npx", "bunx", "exec", "nohup", "do", "then", "else", "elif", "if", "while", "until", "!", "{"}
_SETUP = set("""cd export set source pushd popd for done fi case esac [ [[ } true false exit return break continue wait unset trap shift
local""".split())
# A command outside these lists is stored as `other`: its name could say something private.
_PROGRAMS = set("""awk basename bash bun cargo cat chmod claude cmake cp curl cut date deno diff dirname docker dotnet du echo eslint
find gh git go gradle grep head jest jq kubectl ls make mkdir mv mvn mypy node npm perl pip playwright pnpm poetry powershell prettier printf
psql pwd pwsh py pytest python python3 rg rm ruby ruff sed sh sleep sort sqlite3 stat tail tar tee terraform test touch tr tsc
uniq uv vite vitest wc wget which xargs yarn""".split())
_SCRIPT_RUNNERS = ("npm", "pnpm", "yarn", "bun")  # `npm run lint` is a lint
_SUBCOMMANDS = {
    "git": set("""add am apply bisect blame branch checkout cherry-pick clean clone commit config diff fetch grep init log
ls-files merge mv pull push rebase remote reset restore rev-parse rm show stash status switch tag worktree""".split()),
    "gh": {"api", "issue", "pr", "release", "repo", "run", "workflow"},
    **dict.fromkeys(_SCRIPT_RUNNERS, {"add", "build", "ci", "install", "lint", "run", "start", "test"}),
    "cargo": {"build", "check", "clippy", "fmt", "run", "test"},
    "go": {"build", "mod", "run", "test", "vet"},
    "docker": {"build", "compose", "exec", "logs", "ps", "run"},
}
# Commands that run tests, a build or a linter
_CHECKS = {"cmake", "eslint", "gradle", "jest", "make", "mvn", "mypy", "playwright", "prettier", "pytest", "ruff", "tsc", "vitest",
           "cargo build", "cargo check", "cargo clippy", "cargo fmt", "cargo test", "docker build", "go build", "go test", "go vet",
           *(f"{tool} {action}" for tool in _SCRIPT_RUNNERS for action in ("build", "lint", "test"))}
# May run some: only the name of the program is known
_UNCLEAR = {"other", "bash", "bun", "deno", "docker", "docker compose", "docker exec", "docker run", "dotnet", "node", "npm", "perl", "pnpm", "poetry",
            "powershell", "pwsh", "py", "python", "python3", "ruby", "sh", "uv", "vite", "xargs", "yarn",
            *(f"{tool} run" for tool in (*_SCRIPT_RUNNERS, "cargo", "go"))}
_HEREDOC_RE = re.compile(r"<<-?[ \t]*(['\"]?)(\w++)\1(.*?)^[ \t]*\2[ \t]*$", re.DOTALL | re.MULTILINE)
_QUOTED_RE = re.compile(r"'[^']*'|\"[^\"]*\"")

# What a command may change: nothing, files, or the branch or environment
READS, WRITES, MOVES = 0, 1, 2
_READERS = {*"awk basename cat cut date diff dirname du echo find grep head jest jq ls mypy playwright printf pwd pytest rg sed sleep sort stat tail"
            " tr tsc uniq vitest wc which eslint gh".split(), "docker logs", "docker ps", "go vet",
            *(f"git {action}" for action in "bisect blame diff fetch grep log ls-files remote rev-parse show status".split()),
            *(f"cargo {action}" for action in ("build", "check", "clippy", "test")), "go build", "go test", "cmake", "gradle", "make", "mvn", "prettier", "ruff",
            *(f"{tool} {action}" for tool in _SCRIPT_RUNNERS for action in ("build", "lint", "test"))}
_MOVERS = {"pip", *(f"git {action}" for action in "am apply checkout cherry-pick clean merge pull rebase reset restore revert stash switch".split()),
           *(f"{tool} {action}" for tool in _SCRIPT_RUNNERS for action in ("add", "ci", "install"))}
_WRITING_RE = re.compile(r"\s(?:--fix|--write|--?delete|-exec|-execdir|--(?:snapshot-)?update|--update-snapshots?)\b|\b(?:ruff|prettier) format\b")
_SED_WRITES_RE = re.compile(r"-[a-zA-Z]{0,9}i.*|--in-place.*")
_REDIRECT_RE = re.compile(r">>?(?!&)\s*(?!/dev/null\b|\$null\b|NUL\b)[^\s>]", re.IGNORECASE)
_DIFF_KEYS = ("changedFiles", "createdFiles", "deletedFiles")

# Full test suites: a run without a file, a name or another filter
_SUITES = {"pytest", "jest", "vitest", "playwright", "cargo test", "go test", "gradle", "mvn", *(f"{tool} test" for tool in _SCRIPT_RUNNERS)}
_FILTERS = {"-k", "-m", "-t", "-g", "-h", "-run", "--lf", "--last-failed", "--grep", "--filter", "--project", "--testNamePattern", "--testPathPattern",
            "--testPathPatterns", "--collect-only", "--co", "--help", "--version", "--list", "--lib", "--bin", "--bins", "--doc", "--example", "--examples", "--test", "--tests", "--no-run",
            "-Dtest"}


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
    ], [
        # NULL: imported before this migration, or without object. changes: READS, WRITES or MOVES, commands only.
        # suite: the full test suite run by a command. before_hash, after_hash: text replaced and written by an edit
        "ALTER TABLE telemetry_tool ADD COLUMN changes INTEGER",
        *(f"ALTER TABLE telemetry_tool ADD COLUMN {name} TEXT" for name in ("suite", "before_hash", "after_hash")),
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
    """Name of the first command that runs tests, a build or a linter (`pytest`): its output is what a digest would shorten.
    Else of the first one that may do so (`python`, `other`), else of the first real command (`git status`)."""
    plain = _plain(command)
    if plain is None:
        return "other"
    names = [name for name in map(_part_family, _SEPARATOR_RE.split(plain)) if name]
    return min(names, key=lambda n: 0 if n in _CHECKS else 1 if n in _UNCLEAR else 2, default="other")  # the first one of the best rank


def _plain(command):
    """The command without the text given to it nor its quoted arguments, which are not commands; None when it is too long to be taken apart."""
    if len(command) >= 20_000 or command.count("<<") >= 100:
        return None
    plain = _HEREDOC_RE.sub(lambda m: m[3].split("\n")[0] + "\n", command.replace("\\\n", " "))
    return _QUOTED_RE.sub(lambda m: "_" if re.search(r"[\s;|&>]", m[0]) else m[0], plain)


def _changes(command):
    """What a command may change. One that is not known to only read counts as writing."""
    plain = _plain(command)
    if plain is None:
        return WRITES
    parts = [_unwrapped(part) for part in _SEPARATOR_RE.split(plain)]
    names = {name for name in map(_part_family, parts) if name}
    if names & _MOVERS:
        return MOVES
    if names - _READERS or _WRITING_RE.search(plain) or _REDIRECT_RE.search(plain):
        return WRITES
    return WRITES if any(words[:1] == ["sed"] and any(map(_SED_WRITES_RE.fullmatch, words)) for words in map(_words, parts)) else READS


def _unwrapped(part):
    """A simple command without the queue for heavy commands it may go through (`heavy.py CMD`, `crew_tools.py heavy run -- CMD`)."""
    words = part.split()
    for n, word in enumerate(words[:3]):
        if word.endswith("heavy.py"):
            return " ".join(words[n + 1:])
        if word.endswith("crew_tools.py") and words[n + 1:n + 3] == ["heavy", "run"] and "--" in words:
            return " ".join(words[words.index("--") + 1:])
    return part


def _suite(command, cwd):
    """Identity of the full test suite that a command runs: folder, program and folders given to it. None without one.
    A runner started by a script that is not known is not seen."""
    plain, folders = _plain(command), []
    for part in map(_unwrapped, _SEPARATOR_RE.split(plain or "")):
        words = _words(part)
        if words[:1] in (["cd"], ["pushd"]):
            folders += words[1:]
        family = _part_family(part)
        if family not in _SUITES:
            continue
        # After the name of the program: `python -m pytest`, `npm run test`, `cargo test`
        name = family.split()[-1]
        start = next((n for n, word in enumerate(words) if re.split(r"[/\\]", word)[-1].split(":")[0].removesuffix(".exe") == name), None)
        if start is None:
            continue
        given, skip, options = [], False, set()
        for word in words[start + 1:]:
            if skip or ">" in word:
                skip = word.endswith(">")
            elif word.startswith("-"):
                options.add(word.split("=")[0])
            else:
                given.append(word)
        if name == "pytest":
            targeted = any("::" in word or word.endswith(".py") for word in given)
        else:  # a file or a name; the last three are goals of gradle and mvn
            targeted = set(given) - {".", "./...", "test", "verify", "check"}
        if not targeted and not options & _FILTERS:
            return json.dumps([cwd, folders, family, given])
    return None


def _words(part):
    """Words of one simple command, without what only introduces it."""
    words = _SUBSHELL_RE.sub("", part).rstrip(") \t\r").split()
    while words:
        if words[0] == "timeout":  # `timeout -k 5 110 pytest`
            words = words[1:]
            while words and re.fullmatch(r"-.*|[\d.]+[smhd]?", words[0]):
                words.pop(0)
        elif words[:2] in (["uv", "run"], ["poetry", "run"]) and len(words) > 2 and not words[2].startswith("-"):
            words = words[2:]
        elif words[0] in _PREFIXES or _ASSIGNMENT_RE.fullmatch(words[0]):
            words.pop(0)
        else:
            break
    return words


def _part_family(part):
    """Name of one simple command, `other` when it is not a known one, None when it is only shell syntax or setup."""
    words = _words(part)
    if not words or words[0] in _SETUP or words[0].startswith("#"):
        return None
    program = re.split(r"[/\\]", words[0].strip("\"'"))[-1].lower().removesuffix(".exe")
    if program in ("python", "python3", "py") and len(words) > 2 and words[1] == "-m" and words[2] in _PROGRAMS:
        return words[2]
    if program not in _PROGRAMS:
        return "other"
    known = _SUBCOMMANDS.get(program)
    if not known:
        return program
    subs = [w for w in (word.split(":")[0] for word in words[1:]) if w in known]
    if program in _SCRIPT_RUNNERS and subs[:1] == ["run"]:
        subs = subs[1:] or subs  # `npm run lint` is a lint
    return f"{program} {subs[0]}" if subs else program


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
        self.version = self.version or _name(line.get("version"))
        split = _dict(usage.get("cache_creation"))
        self.requests.append((mid, self.project, session, self.agent, at, model, _name(line.get("effort")), *tokens,
                              _count(split.get("ephemeral_1h_input_tokens")), _count(split.get("ephemeral_5m_input_tokens"))))
        content = message.get("content")
        for block in content if isinstance(content, list) else []:
            if isinstance(block, dict) and block.get("type") == "tool_use":
                self._tool(block, mid, session, at, line.get("cwd"))

    def _tool(self, block, mid, session, at, cwd):
        tool_id, tool, data = _name(block.get("id")), _name(block.get("name")), _dict(block.get("input"))
        if not tool_id or not tool:
            return
        command, target = data.get("command"), data.get("file_path") or data.get("notebook_path")
        is_command = tool in SHELLS and isinstance(command, str)
        changes = suite = None
        if is_command:
            changes, suite = _changes(command), _suite(command, cwd if isinstance(cwd, str) else "")
        before, after = (data.get(key) for key in {"Edit": ("old_string", "new_string"), "Write": ("", "content")}.get(tool, ("", "")))
        if is_command:  # the description is free text that changes from one call to the next
            data = {**{k: v for k, v in data.items() if k != "description"}, "command": " ".join(command.split())}
        self.tools.append((
            tool_id, self.project, session, self.agent, mid, at, tool, _family(command) if is_command else None,
            _hash(self.salt, json.dumps(data, sort_keys=True)),
            _hash(self.salt, os.path.normcase(os.path.normpath(target))) if isinstance(target, str) else None,
            _count(data.get("offset")), _count(data.get("limit")), changes,
            *(_hash(self.salt, text) if isinstance(text, str) else None for text in (suite, before, after))))

    def _results(self, line):
        content = _dict(line.get("message")).get("content")
        diff = _dict(_dict(line.get("toolUseResult")).get("bashEditDiff"))
        wrote = WRITES if any(diff.get(key) for key in _DIFF_KEYS) else READS
        for block in content if isinstance(content, list) else []:
            if isinstance(block, dict) and block.get("type") == "tool_result" and _name(block.get("tool_use_id")):
                text = _text_of(block.get("content"))
                self.results.append((None if text is None else len(text), int(block.get("is_error") is True),
                                     None if text is None else _hash(self.salt, text), wrote, block["tool_use_id"]))
                self.version = self.version or _name(line.get("version"))

    def _event(self, line):
        at, session = _time(line.get("timestamp")), _session(line)
        is_turn = line["subtype"] == "turn_duration"
        duration = _count(line.get("durationMs")) if is_turn else 0
        if None not in (at, session, duration):
            self.events.append(("turn" if is_turn else "compaction", at, duration, self.project, session))

    def save(self, db):
        """Write the rows; {kind: number of new ones}."""
        def count(table):
            return db.execute(f"SELECT count(*) FROM telemetry_{table}").fetchone()[0]

        before = count("request"), count("tool")  # the row count of an upsert includes the updated rows
        db.executemany(
            "INSERT INTO telemetry_request(id, project, session, agent, at, model, effort, input, output, cache_read, cache_write,"
            " cache_write_1h, cache_write_5m) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET"
            # One message is on several lines, the first ones possibly written before the end of the answer
            + ", ".join(f" {c} = max({c}, excluded.{c})" for c in ("input", "output", "cache_read", "cache_write")) + ","
            + ", ".join(f" {c} = coalesce(max({c}, excluded.{c}), {c}, excluded.{c})" for c in ("cache_write_1h", "cache_write_5m")),
            self.requests)
        db.executemany("INSERT INTO telemetry_tool(id, project, session, agent, request, at, tool, family, input_hash, target_hash,"
                       " range_start, range_limit, changes, suite, before_hash, after_hash) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)"
                       # Only the reading of a command and the figures added since change from one format to the next
                       " ON CONFLICT(id) DO UPDATE SET family = excluded.family, changes = excluded.changes, suite = excluded.suite,"
                       " before_hash = excluded.before_hash, after_hash = excluded.after_hash", self.tools)
        db.executemany("UPDATE telemetry_tool SET output_chars = ?, error = ?, output_hash = CASE tool WHEN 'Read' THEN ? END,"
                       " changes = max(changes, ?) WHERE id = ?",
                       self.results)
        events = db.executemany("INSERT OR IGNORE INTO telemetry_event VALUES (?,?,?,?,?)", self.events)
        return {"requests": count("request") - before[0], "tools": count("tool") - before[1], "events": max(events.rowcount, 0)}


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
                                 version=known.version or chunk.version if available else chunk.version or known.version)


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

def _since(text, option="--since"):
    """Epoch seconds of `YYYY-MM-DD` (local midnight), an ISO date and time, or `<n>d` (last n days)."""
    days = re.fullmatch(r"(\d{1,5})d", text)
    at = time.time() - int(days[1]) * store.DAY_SEC if days else _time(text)
    if at is None:
        raise ValueError(f"{option}: expected YYYY-MM-DD or <n>d, got {text!r}")
    return at


@contextlib.contextmanager
def _reader(root):
    """(store, rows(sql, args), project hash); OSError when the store cannot tell."""
    with store.open(tables) as st:
        def rows(sql, args=()):
            found = st.read(sql, args)
            if found is None:
                raise OSError(st.reason)
            return found

        salt = _salt(st)
        if not salt:
            raise OSError(st.reason or "local store unavailable")
        yield st, rows, _hash(salt, _real(_roots(root)[0]))


def summary(root, since=None, session=None):
    """Totals of the imported rows. A figure that is not known is None or `unknown`, never 0."""
    try:
        after = _since(since) if since else None
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    # None when a request does not give the figure: a partial sum would look complete
    sums = ", ".join(f"CASE WHEN count({c}) = count(*) THEN sum({c}) END" for c in TOKENS)
    try:
        with _reader(root) as (st, rows, project):
            def per(column):
                return {name: {"requests": n, **dict(zip(TOKENS, tokens))} for name, n, *tokens in
                        rows(f"SELECT {column} AS name, count(*), {sums} FROM telemetry_request WHERE {where} GROUP BY name ORDER BY name", params)}

            where, params = "project = ?", [project]
            if after is not None:
                where += " AND at >= ?"
                params.append(after)
            if session:
                where += " AND session = ?"
                params.append(session)
            requests, sessions, *tokens = rows(f"SELECT count(*), count(DISTINCT session), {sums} FROM telemetry_request WHERE {where}", params)[0]
            tools = {}
            for tool, family, *values in rows("SELECT tool, family, count(*), total(error), total(output_chars), sum(output_chars IS NULL)"
                                              f" FROM telemetry_tool WHERE {where} GROUP BY tool, family ORDER BY tool, family", params):
                figures = dict(zip(("calls", "errors", "output_chars", "unknown_size"), map(int, values)))
                entry = tools.setdefault(tool, {**dict.fromkeys(figures, 0), "families": {}})
                for name, value in figures.items():
                    entry[name] += value
                if family:
                    entry["families"][family] = figures
            events = {kind: (n, ms) for kind, n, ms in
                      rows(f"SELECT kind, count(*), sum(duration_ms) FROM telemetry_event WHERE {where} GROUP BY kind", params)}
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


# --- snapshot ---------------------------------------------------------------

SNAPSHOT_FORMAT = 1
MIN_SESSIONS = 10
LONG_CONTEXT = 150_000
BIG_OUTPUT = 10_000
WRITERS = ("Edit", "MultiEdit", "NotebookEdit", "Write")
# Any other name may be that of a private tool, agent or model: counted under `mcp` or `other`.
_KNOWN_TOOLS = {*SHELLS, *WRITERS, "Agent", "AskUserQuestion", "Glob", "Grep", "LSP", "Monitor", "Read", "SendMessage", "Skill", "Task",
                "TaskStop", "TodoWrite", "ToolSearch", "WebFetch", "WebSearch", "Workflow"}
_KNOWN_AGENTS = {"Explore", "Plan", "claude", "claude-code-guide", "fork", "general-purpose", "statusline-setup", "web-fetch", "architect", "ceo",
                 "comms", "designer", "manager", "reviewer", "seo", "social"}
_MODEL_RE = re.compile(r"claude-[a-z0-9.-]{1,40}")
_FAMILY_GROUPS = {
    "read": set("awk cat cut find grep head jq ls rg sed sort tail tr uniq wc".split()),
    "check": _CHECKS,
    "unclear": _UNCLEAR,
}


def _group(family):
    """Kind of command: `git`, `read`, `check` (test, build, lint), `unclear` or `rest`."""
    family = family or "other"
    if family.split()[0] == "git":
        return "git"
    return next((group for group, names in _FAMILY_GROUPS.items() if family in names), "rest")


def _agent_label(kind):
    kind = (kind or "unknown").removeprefix("crew-mates:")
    return kind if kind in _KNOWN_AGENTS or kind == "unknown" else "other"


def _day(at):
    return None if at is None else datetime.date.fromtimestamp(at).isoformat()


def _figure(value, n, kind="measured"):
    """`n`: sample size. Without any sample there is no figure, not a zero."""
    if not n or value is None:
        return {"value": None, "n": n, "kind": "unavailable"}
    return {"value": round(value, 4) if isinstance(value, float) else value, "n": n, "kind": kind}


def _share(part, whole, n, kind="measured"):
    return _figure(part / whole if whole else None, n, kind)


def _token_sums(requests):
    """Totals by class; None when a request does not give the figure."""
    values = {name: [getattr(r, name) for r in requests] for name in TOKENS}
    return {name: None if not v or None in v else sum(v) for name, v in values.items()}


def _repeats(tools):
    """Calls already made by the same conversation in the same session: commands (all, and those without
    a file edited in between) and reads of a file not edited since (same range, overlapping range)."""
    found = collections.Counter()
    last_edit, edited, commands, reads = {}, {}, {}, collections.defaultdict(list)
    for n, call in enumerate(tools):  # in time order
        if call.tool in WRITERS:
            last_edit[call.session] = edited[call.session, call.target_hash] = n
        elif call.tool in SHELLS:
            key = (call.session, call.agent, call.input_hash)
            if key in commands:
                found["commands"] += 1
                found["commands_without_edit"] += commands[key] > last_edit.get(call.session, -1)
            commands[key] = n
        elif call.tool == "Read" and call.target_hash and not call.error:
            start = call.range_start or 1
            end = start + call.range_limit if call.range_limit else float("inf")
            since = edited.get((call.session, call.target_hash), -1)
            before = reads[call.session, call.agent, call.target_hash]
            valid = [r for r in before if r[0] > since]
            if any(r[1:] == (start, end, call.output_hash) for r in valid):
                found["reads"] += 1
            elif any(r[1] < end and start < r[2] for r in valid):
                found["overlapping_reads"] += 1
            before.append((n, start, end, call.output_hash))
    return found


def _tool_output(tools):
    """Sizes in characters by tool and by kind of command."""
    by_tool, families = {}, {}
    for call in tools:
        name = call.tool if call.tool in _KNOWN_TOOLS else "mcp" if call.tool.startswith("mcp__") else "other"
        places = [by_tool.setdefault(name, collections.Counter())]
        if call.tool in SHELLS:
            places.append(families.setdefault(_group(call.family), collections.Counter()))
        for place in places:
            place.update(calls=1, chars=call.output_chars or 0)
    return {"by_tool": {k: dict(by_tool[k]) for k in sorted(by_tool)}, "shell_families": {k: dict(families[k]) for k in sorted(families)},
            "unknown_size": sum(call.output_chars is None for call in tools)}


def _tool_figures(tools, output, scope):
    shell = [call for call in tools if call.tool in SHELLS]
    reads = sum(call.tool == "Read" for call in tools)
    total = sum(entry["chars"] for entry in output["by_tool"].values())
    shell_total = sum(entry["chars"] for entry in output["shell_families"].values())
    check, unclear = (output["shell_families"].get(group, {}).get("chars", 0) for group in ("check", "unclear"))
    sizes = sorted((call.output_chars or 0 for call in shell), reverse=True)
    repeats = _repeats(tools)
    return {f"{name}_{scope}": figure for name, figure in {
        # heuristic: the whole output of a call that also runs a check is counted as check output
        "check_output_share": _share(check, total, len(tools), "heuristic"),
        "check_output_share_of_shell": _share(check, shell_total, len(shell), "heuristic"),
        "check_output_share_ceiling": _share(check + unclear, total, len(tools), "heuristic"),
        "largest_tenth_of_shell_calls_share": _share(sum(sizes[:-(-len(sizes) // 10)]), shell_total, len(shell)),
        "shell_calls_above_10k_chars": _figure(sum(size > BIG_OUTPUT for size in sizes), len(shell)),
        "repeated_commands": _figure(repeats["commands"], len(shell)),
        # heuristic: an edit made by a command is not seen
        "repeated_commands_without_edit": _figure(repeats["commands_without_edit"], len(shell), "heuristic"),
        "repeated_reads": _figure(repeats["reads"], reads),
        "overlapping_reads": _figure(repeats["overlapping_reads"], reads, "heuristic"),
    }.items()}


def _context(request):
    return request.input + request.cache_read + request.cache_write


def _context_figures(requests):
    """Figures on the size of the context; `requests`: those of the main conversations, in time order."""
    contexts, first, longest = [], {}, collections.Counter()
    for r in requests:
        size = _context(r)
        contexts.append(size)
        first.setdefault(r.session, size)
        longest[r.session] = max(longest[r.session], size)
    above = [size for size in contexts if size > LONG_CONTEXT]
    return {
        "context_per_request": _figure(round(statistics.fmean(contexts)) if contexts else None, len(contexts)),
        "first_request_context_median": _figure(round(statistics.median(first.values())) if first else None, len(first)),
        "requests_above_150k_share": _share(len(above), len(contexts), len(contexts)),
        "input_above_150k_share": _share(sum(above), sum(contexts), len(contexts)),
        "sessions_above_150k": _figure(sum(size > LONG_CONTEXT for size in longest.values()), len(longest)),
    }


def history(root):
    """[(task, date, text)] of the task history then its archive, newest first; None when there is no history."""
    hook = crewlib._hook()
    folder = hook._resolve_main_root(pathlib.Path(root)) / "crew" / "CLAUDE_CONTEXT"
    files = [path for new in ("HISTORY.md", "HISTORY_ARCHIVE.md") for path in (folder / new, folder / hook.LEGACY_NAMES[new]) if path.is_file()]
    if not files:
        return None
    entries = []
    for path in files:
        text = hook._HISTORIQUE_COMMENT_RE.sub("", hook._read_task(path))
        headers = list(hook._HISTORIQUE_HEADER_RE.finditer(text))
        for header, following in zip(headers, [*headers[1:], None]):
            m = hook._HISTORIQUE_DATE_RE.match(header["rest"])
            if m:
                task = next(iter(m["title"].split()), "").strip("`*").removesuffix(".md")  # as crew_hook._history_slugs
                entries.append((task, m["date"], text[header.end():following.start() if following else None]))
    return entries


def _versions(files, sessions):
    """Version of this engine, and those of Claude Code that started the transcripts; `files`: their (name, version)."""
    found = {version for name, version in files if name and name.split("/")[0].removesuffix(".jsonl") in sessions
             and version and re.fullmatch(r"\d[\w.-]{0,30}", version)}
    return {"crew_mates": _name(doctor._plugin_version(doctor.ENGINE.parent)),
            "claude_code": sorted(found, key=lambda v: [int(n) for n in re.findall(r"\d+", v)]), "collector_format": FORMAT}


_Request = collections.namedtuple("_Request", ("session", "agent", "agent_type", "at", "model", *TOKENS, "id"))
_Call = collections.namedtuple(
    "_Call", "session agent at tool family input_hash target_hash range_start range_limit output_chars output_hash error"
             " request changes suite before_hash after_hash")


def load(root, after=None, before=None):
    """(requests, tool calls, [(kind, at, duration_ms, session)], [(name, version)] of the files, number of unavailable files)
    of a period, in time order. Raises OSError when the store cannot tell."""
    with _reader(root) as (st, rows, project):
        where = "WHERE project = ? AND at >= ? AND at < ?"
        params = (project, after if after is not None else 0, before if before is not None else 1e12)
        requests, tools = ([kind(*r) for r in rows(f"SELECT {', '.join(kind._fields)} FROM {table} {where} ORDER BY at, id", params)]
                           for kind, table in ((_Request, "telemetry_request"), (_Call, "telemetry_tool")))
        events = rows(f"SELECT kind, at, duration_ms, session FROM telemetry_event {where} ORDER BY at", params)
        files = rows("SELECT name, version FROM telemetry_file WHERE project = ? AND available", (project,))
        return requests, tools, events, files, len(_unavailable(st, project))


def _measure(root, after, before, unreadable):
    """Content of a snapshot, its date excepted. `unreadable`: number of transcripts that could not be opened. Raises OSError when the store cannot tell."""
    requests, tools, events, files, unavailable = load(root, after, before)
    main, others = [r for r in requests if r.agent is None], [r for r in requests if r.agent is not None]
    sessions = {r.session for r in main}
    agents = {}
    for r in others:
        agents.setdefault(_agent_label(r.agent_type), []).append(r)
    subagents = {kind: {"runs": len({r.agent for r in found}), "requests": len(found), "tokens": _token_sums(found)}
                 for kind, found in sorted(agents.items())}
    models = collections.Counter(r.model if _MODEL_RE.fullmatch(r.model) else "other" for r in requests)
    main_tools = [call for call in tools if call.agent is None]
    output = {"main": _tool_output(main_tools), "all": _tool_output(tools)}
    turns = [ms for kind, _, ms, _ in events if kind == "turn"]
    from crewlib import loops  # it reads the rows of this module
    looped = loops.detect(requests, tools, events)["total"]

    first_agent = _day(others[0].at) if others else None
    entries, days = history(root), None
    if entries is not None:  # a day is in the period when it starts before the end
        end = None if before is None else _day(before - 1)
        days = [d for _, d, _ in entries if (after is None or d >= _day(after)) and (end is None or d <= end)]
    reviewer = subagents.get("reviewer", {"runs": 0, "tokens": {}})
    # Subagent transcripts are purged earlier: older closures would lower the ratio
    comparable = [d for d in days or [] if first_agent and d >= first_agent]
    agent_writes = sum(r.cache_write for r in others)
    return {
        "enough_data": len(sessions) >= MIN_SESSIONS,
        "period": {"since": _iso(after), "until": _iso(before), "first_main": _day(main[0].at) if main else None, "first_subagent": first_agent,
                   "last": _day(requests[-1].at) if requests else None},
        "versions": _versions(files, {r.session for r in requests}),
        "samples": {"sessions": len(sessions), "main_requests": len(main), "subagent_runs": len({r.agent for r in others}),
                    "subagent_requests": len(others), "tool_calls": len(tools), "unavailable_transcripts": unavailable, "unreadable_transcripts": unreadable},
        "tokens": {"main": _token_sums(main), "subagents": _token_sums(others)},
        "requests_by_model": dict(sorted(models.items())),
        "subagents": subagents,
        "tool_output": output,
        "figures": {
            **_context_figures(main),
            "compactions": _figure(sum(kind == "compaction" for kind, *_ in events), len(sessions)),
            "active_ms": _figure(sum(turns), len(turns)),
            **_tool_figures(main_tools, output["main"], "main"),
            **_tool_figures(tools, output["all"], "all"),
            "loops_all": looped["loops"],
            "loop_tokens_share_all": looped["share"],
            # A history without any entry in the period is a known zero
            "closures": _figure(None, 0) if days is None else {"value": len(days), "n": len(days), "kind": "measured"},
            "reviewer_runs_per_closure": _figure(reviewer["runs"] / len(comparable) if comparable else None, len(comparable), "heuristic"),
            "reviewer_share_of_subagent_cache_write": _share(reviewer["tokens"].get("cache_write") or 0, agent_writes, len(others)),
        },
    }


def _iso(at):
    return None if at is None else datetime.datetime.fromtimestamp(at, datetime.timezone.utc).isoformat(timespec="seconds")


def snapshot(root, out, since=None, until=None):
    """Write the aggregates of a period to a new file, after an import. Nothing in it names the project."""
    path = pathlib.Path(out)
    exists = {"ok": False, "error": f"{path} exists: a snapshot is never replaced, choose another name"}
    if path.exists():
        return exists
    try:
        after = _since(since) if since else None
        before = _since(until, "--until") if until else None
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    done = import_new(root)
    if not done["ok"]:
        return done
    try:
        content = {"format": SNAPSHOT_FORMAT, "created_at": _iso(time.time()), **_measure(root, after, before, len(done["unreadable"]))}
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("x", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(content, indent=2) + "\n")
    except FileExistsError:  # written meanwhile
        return exists
    except OSError as exc:
        return {"ok": False, "error": str(exc)}
    return {"ok": True, "file": str(path), "enough_data": content["enough_data"], "samples": content["samples"], "unreadable": done["unreadable"]}


def cli(argv):
    parser = argparse.ArgumentParser(prog="crew_tools.py telemetry")
    actions = parser.add_subparsers(dest="action", required=True)
    load = actions.add_parser("import", help="read what the transcripts gained since the last import")
    load.add_argument("--transcript", help="a transcript of this project, when its folder is not the usual one")
    show = actions.add_parser("summary", help="totals of what was imported")
    show.add_argument("--since", help="YYYY-MM-DD or <n>d")
    show.add_argument("--session", help="session id")
    snap = actions.add_parser("snapshot", help="write the aggregates of a period to a new file")
    snap.add_argument("--out", required=True, help="JSON file to create, never replaced")
    snap.add_argument("--since", help="YYYY-MM-DD or <n>d")
    snap.add_argument("--until", help="end of the period, excluded: same forms as --since")
    for action in (load, show, snap):
        action.add_argument("--project", help="another project (default: this one, with its worktrees)")
    args = parser.parse_args(argv)
    if not _enabled():
        return {"ok": True, "state": "off"}
    root = pathlib.Path(args.project or crewlib.main_root())
    if args.action == "snapshot":
        return snapshot(root, args.out, args.since, args.until)
    return import_new(root, args.transcript) if args.action == "import" else summary(root, args.since, args.session)
