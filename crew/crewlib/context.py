# -*- coding: utf-8 -*-
"""Short ranked list of the files a task is probably about (docs/v2/V2_TARGET_ARCHITECTURE.md, D6).

References only (path, symbols with their line, reason, confidence), never file contents. Seeds are
what the task writes: `Zone :` and `Context:` paths, other paths, symbols, closed tasks. One step
around them: imports, importers, tests, files that change together, nearest AGENTS.md, history. The
words of the task then match symbols and paths.
`manifest()` is a pure function of its arguments; `suggest()` reads the task and the repository.
Read-only: the index is used as `index update` left it, never built here.
Command: `context <task> [--budget 1500]`. In a task, `Context: `path`, `!path`` forces a file in or
leaves it out (a folder or a pattern too: `*` stays in one folder, `**` does not, and a pattern without
`/` is searched in every folder).
"""
import argparse
import collections
import concurrent.futures
import contextlib
import fnmatch
import itertools
import json
import math
import pathlib
import posixpath
import re
import sqlite3
import unicodedata

import crewlib
from crewlib import config, gitstate, index, store

# Kind of link -> (points, confidence). Points add up; more links of one kind give up to +50 %.
WEIGHTS = {
    "context": (120, "high"),    # `Context:` line of the task
    "zone": (100, "high"),       # `Zone :` line, a file
    "named": (90, "high"),       # path written elsewhere in the task
    "partial": (70, "medium"),   # end of a path or file name written in the task
    "symbol": (60, "medium"),    # defines a symbol written in the task
    "folder": (40, "medium"),    # in a folder or pattern of these lines, +1 per link (at most 20)
    "test": (35, "medium"),      # tests a seed, or is tested by one
    "closed": (30, "medium"),    # file of a closed task that the task names
    "import": (30, "medium"),    # imported by a seed
    "importer": (25, "medium"),  # imports a seed
    "agents": (20, "medium"),    # nearest AGENTS.md of a seed
    "history": (15, "low"),      # history entries that name a seed
    "cochange": (8, "low"),      # per commit shared with a seed, at most 5
    "words": (20, "low"),        # words in common, scaled on the best match
}
BUDGET = 1500
MIN_BUDGET = 200  # the fixed lines always fit
MAX_FILES = 25
MAX_SYMBOLS = 5
MAX_REASONS = 2
MAX_MATCHES = 3  # a name found in more files than that points to none
FOLDER_FILES = 8
WORD_FILES = 10
MIN_COCHANGES = 2
COMMITS_WITHOUT_INDEX = 200
MAX_BRACES = 100  # paths that one `{a,b}` text may stand for
FTS = "fts5"

CLOSING = "Suggestions only: read anything else you need."
NOTES = {
    "partial": "Index incomplete, confidence lowered. To complete it: crew_tools.py index update",
    "missing": "No index: paths and Git history only, confidence lowered. To build it: crew_tools.py index update",
    "unavailable": "Git cannot be used here: only what the task names, confidence lowered.",
}
_LOWER = {"high": "medium", "medium": "low", "low": "low"}

Entry = collections.namedtuple("Entry", "path new reasons confidence symbols")  # `symbols`: [(name, line)]
History = collections.namedtuple("History", "path entries")  # `entries`: [(title, line, body)]
_PATH_ONLY = index.File(None, None, [], [])

_TICKS_RE = re.compile(r"`([^`\n]+)`")
_TOKEN_RE = re.compile(r"[\w./\\@+\-\[\]]+")
_NAME_RE = re.compile(r"(?<![\w$./\\-])([A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)*)(\()?")
_CODE_NAME_RE = re.compile(r"\w_\w|[a-z\d][A-Z]")
_CONTEXT_RE = re.compile(r"^\*{0,2}Context\*{0,2}\s*:\*{0,2}(.*)$", re.MULTILINE)
_CONTEXT_ITEM_RE = re.compile(r"(!?)(?:`(!?)([^`]+)`|([^\s,`!]+))")
_META_LINE_RE = re.compile(
    r"^\W*(?:ID|Execution|Review|Verification|Spec|Blocked by|Depends on|Status|Owner)\s*\**\s*:.*$",
    re.MULTILINE | re.IGNORECASE)
_TASK_RE = re.compile(r"`?(?<![\w./\\-])[\w.\-]+\.md\b`?")  # on a `Blocked by:` line: a task, not a file
_COMMIT_RE = re.compile(r"\b[0-9a-f]{7,40}\b")
_WORD_RE = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|\d+|[^\W\d_]+")
_COMMON_WORDS = frozenset(
    "action actions acceptance after also before does each edge cases empty every file files from have init into like line "
    "lines list make more must need never none nothing only other same scope should some such task tasks test tests "
    "than that their them then there these they this those what when where which while with without your".split())


# --- text of the task -------------------------------------------------------

def _words(text):
    """Lower-case words without accents, `camelCase` and `snake_case` split."""
    plain = text if text.isascii() else "".join(
        c for c in unicodedata.normalize("NFKD", text) if not unicodedata.combining(c))
    return {w.lower() for w in _WORD_RE.findall(plain) if len(w) > 3} - _COMMON_WORDS


def _clean(token):
    """Path relative to the root as written in a task, None when it cannot be one."""
    if token.strip() in (".", "./"):
        return "./"  # the whole repository, for a zone
    path = re.sub(r"(?::\d+(?:-\d+)?|#L\d+.*)$", "", token.strip().replace("\\", "/").rstrip(".,;:"))
    if not path or path.startswith(("/", "~", "<")) or ":" in path or ".." in path.split("/"):
        return None
    clean = posixpath.normpath(path)
    return "./" if clean == "." else clean + "/" * path.endswith("/")


def _expanded(raw):
    # The expansion recurses once per group, and each level of nested braces doubles its work.
    groups = raw.split("{")[1:]
    if (len(groups) > MAX_BRACES or re.search(r"\{[^{}]*\{", raw)
            or math.prod(group.count(",") + 1 for group in groups) > MAX_BRACES):
        return [p for p in [_clean(raw)] if p]
    return [p for p in map(_clean, crewlib._hook()._expand_brace_glob(raw)) if p]


def _tokens(text):
    """Every piece of the text that may be a path, in order, without repeats."""
    found = [t for raw in _TICKS_RE.findall(text) for t in _expanded(raw)]
    return list(dict.fromkeys(found + [t for t in map(_clean, _TOKEN_RE.findall(text)) if t]))


def _names(text):
    """Names written as code: between backticks, called, or in snake_case or camelCase."""
    ticks = {t.partition("(")[0].strip() for t in _TICKS_RE.findall(text)}
    return {name for name, call in _NAME_RE.findall(text)
            if len(name) > 2 and (call or name in ticks or _CODE_NAME_RE.search(name))}


def _left_out(text):
    """Paths and patterns written with a `!` on the `Context:` lines."""
    items = [item for line in _CONTEXT_RE.findall(text) for item in _CONTEXT_ITEM_RE.findall(line)]
    return [path for no, no_too, quoted, bare in items if no or no_too for path in _expanded(quoted or bare)]



# --- ranking ----------------------------------------------------------------

def _is_pattern(path):
    return "*" in path or "?" in path


def _matches(file, pattern):
    """`*` and `?` stay in one folder, `**` crosses any number of them. Brackets are literal (`app/[id]/page.tsx`).
    Folder by folder: one regular expression for the whole path can take minutes on an odd one."""
    folders = pattern.rstrip("/").split("/")
    parts = ["**"] * (len(folders) == 1) + folders
    if pattern.endswith("/"):  # a folder: itself or what it holds, not a file of that name
        parts += ["**"] if file.endswith("/") else ["*", "**"]
    names, reached = file.rstrip("/").split("/"), {0}  # `reached`: how many names the parts so far may cover
    for part in parts:
        if part == "**":
            reached = set(range(min(reached), len(names) + 1)) if reached else reached
        else:
            literal = part.replace("[", "[[]")
            reached = {i + 1 for i in reached if i < len(names) and fnmatch.fnmatchcase(names[i], literal)}
    return len(names) in reached


def _is_inside(file, path):
    """Whether `file` is `path`, or is in this folder or pattern."""
    if _is_pattern(path):
        return _matches(file, path)
    return path == "./" or file.rstrip("/") == path.rstrip("/") or file.startswith(path.rstrip("/") + "/")


class _Ranking:
    """What links each file to the task: `links[path][kind]` = [(rank, reason)], best rank first."""

    def __init__(self, files, pairs, left_out, blobs):
        self.files, self.left_out = files, left_out
        self.links = collections.defaultdict(lambda: collections.defaultdict(list))
        self.new, self.seeds = set(), set()
        self.importers = collections.defaultdict(set)
        for path, file in files.items():
            for _, target in file.imports:
                if target:
                    self.importers[target].add(path)
        self.together = collections.defaultdict(dict)
        for (a, b), count in pairs.items():
            if count >= MIN_COCHANGES:
                self.together[a][b] = self.together[b][a] = count
        # The same content in several places is a generated mirror; two empty files are nothing to each other.
        empty = {index._blob_id(b"", length) for length in (40, 64)}
        self.contents = {path: blob for path, blob in blobs.items() if blob not in empty}

    def allowed(self, path):
        return not any(_is_inside(path, out) for out in self.left_out)

    def add(self, path, kind, reason, rank=0):
        if self.allowed(path):
            self.links[path][kind].append((-rank, reason))
            return True
        return False

    def seed(self, path, kind, reason):
        if self.add(path, kind, reason):
            self.seeds.add(path)

    def few(self, paths):
        """`paths` when they are few enough to mean something, copies counted once."""
        return sorted(paths) if len({self.contents.get(p, p) for p in paths}) <= MAX_MATCHES else []

    def zone(self, path, kind, label, on_disk, create=True):
        """A path of a `Zone :` or `Context:` line: file, folder, pattern or file to create.
        False when it is none of these."""
        if path in self.files:
            self.seed(path, kind, f"in {label}")
            return True
        inside = [f for f in self.files if _is_inside(f, path)]
        links = {f: len({t for _, t in self.files[f].imports if t} | self.importers[f] | self.together[f].keys())
                 for f in inside if self.allowed(f)}
        for file in sorted(links, key=lambda f: (-links[f], f))[:FOLDER_FILES]:
            self.add(file, "folder", f"in {label} {path}, {links[file]} links", links[file])
        if inside or _is_pattern(path):
            return True
        there = on_disk(path)
        if there or create:
            self.seed(path, kind, f"in {label}")
            if not there:
                self.new.add(path)
        return there or create

    def context(self, line, on_disk):
        """Force in the paths of a `Context:` line; what is left of it, which may be prose or code."""
        def take(item):
            no, no_too, quoted, bare = item.groups()
            if no or no_too:
                return ""
            if not quoted and not (re.search(r"[./]", bare) and re.search(r"\w", bare)):  # word or punctuation
                return item[0]
            paths = _expanded(quoted or bare)
            create = bool(quoted) and not re.search(r"\s", quoted)
            used = [self.zone(p, "context", "Context", on_disk, create and crewlib._hook()._is_path_token(p)) for p in paths]
            return "" if used and all(used) else item[0]
        return _CONTEXT_ITEM_RE.sub(take, line)

    def expand(self):
        """One step around the seeds."""
        tests = index.test_links(self.files)
        for seed in sorted(self.seeds):
            file = self.files.get(seed, _PATH_ONLY)
            for target in sorted({t for _, t in file.imports if t}):
                self.add(target, "import", f"imported by {seed}")
            for path in sorted(self.importers.get(seed, ())):
                self.add(path, "importer", f"imports {seed}")
            for path in tests.get(seed, ()):
                self.add(path, "test", f"tests {seed}")
            for path, count in sorted(self.together.get(seed, {}).items()):
                self.add(path, "cochange", f"changed with {seed} in {count} commits", count)
            folder = posixpath.dirname(seed.rstrip("/"))
            while (agents := posixpath.join(folder, "AGENTS.md")) not in self.files and folder:
                folder = posixpath.dirname(folder)
            if agents in self.files and agents != seed:
                self.add(agents, "agents", f"nearest AGENTS.md of {seed}")
        for source, linked in tests.items():
            for seed in sorted(self.seeds & linked.keys()):
                self.add(source, "test", f"tested by {seed}")

    def points(self, kind, found):
        points, best = WEIGHTS[kind][0], -min(found)[0]
        if kind == "cochange":
            return points * min(best, 5)
        if kind == "words":
            return round(points * best)
        return points + points * min(len(found) - 1, 5) // 10 + (min(best, 20) if kind == "folder" else 0)

    def score(self, path):
        return sum(self.points(kind, found) for kind, found in self.links[path].items())

    def ordered(self):
        """Paths, best first. A copy of a listed file is left out unless the task names it."""
        ranked = sorted(self.links, key=lambda p: (-self.score(p), p))
        direct = {p for p in ranked if self.links[p].keys() & {"context", "zone", "folder", "named"}}
        kept, seen = [], {self.contents.get(p, p) for p in direct}
        for path in ranked:
            content = self.contents.get(path, path)
            if path in direct or content not in seen:
                kept.append(path)
                seen.add(content)
        return kept

    def reasons(self, path):
        links = self.links[path]
        kinds = sorted(links, key=lambda k: -self.points(k, links[k]))
        if len(kinds) > 1:
            kinds = [k for k in kinds if k != "words"]
        return [min(links[k])[1] for k in kinds[:MAX_REASONS]], WEIGHTS[min(kinds, key=lambda k: -WEIGHTS[k][0])][1]


def _match_words(words, files):
    """[(path, share of the best match, words in common)], best first: FTS5, else LIKE."""
    if not words or not files:
        return []
    documents = [(path, " ".join(sorted(_words(" ".join([path, *(s.name for s in file.symbols)])))))
                 for path, file in sorted(files.items())]
    with contextlib.closing(sqlite3.connect(":memory:")) as db:
        try:
            db.execute(f"CREATE VIRTUAL TABLE doc USING {FTS}(path UNINDEXED, words)")
            sql, params = ("SELECT path, words, -bm25(doc) AS score FROM doc WHERE doc MATCH ?",
                           [" OR ".join(f'"{w}"' for w in sorted(words))])
        except sqlite3.OperationalError:  # SQLite built without it
            db.execute("CREATE TABLE doc(path, words)")
            sql, params = ("SELECT path, words, (SELECT count(*) FROM json_each(?) WHERE doc.words LIKE '%' || value || '%')"
                           " AS score FROM doc WHERE score > 0", [json.dumps(sorted(words))])
        db.executemany("INSERT INTO doc VALUES (?, ?)", documents)
        rows = db.execute(f"{sql} ORDER BY score DESC, path LIMIT {WORD_FILES}", params).fetchall()
    best = max((score for *_, score in rows), default=0)
    return [(path, score / best if best > 0 else 0, [w for w in sorted(words) if w in found]) for path, found, score in rows]


def _symbols(file, names, words):
    """The symbols that the task names, then those that share words with it, by line. The name of a
    test function is a sentence: it shares words with every task."""
    def interest(symbol):
        named = symbol.name in names or symbol.name.rpartition(".")[2] in names
        return named, 0 if symbol.name.startswith("test_") else len(_words(symbol.name) & words)
    found = sorted((s for s in file.symbols if any(interest(s))), key=lambda s: (*(-int(x) for x in interest(s)), s.line))
    return sorted(((s.name, s.line) for s in found[:MAX_SYMBOLS]), key=lambda s: s[1])


def manifest(text, files, pairs=None, history=None, closed=None, batch_zone=(), on_disk=lambda path: False, blobs=None):
    """Every candidate for the task `text`, best first: [Entry]. `files`: {path: index.File},
    `pairs`: result of `index.cochanges`, `closed`: {path: reason} for the closed tasks it names,
    `batch_zone`: used when the task has no zone, `on_disk`: tells whether a path unknown to Git exists,
    `blobs`: {path: blob id}, to leave out the copies of a listed file."""
    files = {p: _PATH_ONLY if index._sensitive(p) else f for p, f in files.items()}
    hook = crewlib._hook()
    r = _Ranking(files, pairs or {}, _left_out(text), blobs or {})
    body = _CONTEXT_RE.sub(lambda m: r.context(m[1], on_disk), text)
    own = hook._zone_paths(hook._zone_raw(text))
    if own:  # else the line stays in the text, it may name files without backticks
        body = hook.ZONE_LINE_RE.sub("", body, count=1)
    for raw in sorted(own or batch_zone):
        for path in _expanded(raw):
            r.zone(path, "zone", "Zone" if own else "Zone of its batch", on_disk)

    body = "\n".join(_TASK_RE.sub("", line) if hook.BLOCKED_BY_RE.match(line) else line for line in body.split("\n"))
    by_name, folders = collections.defaultdict(list), {posixpath.dirname(p) for p in files}
    for path in files:
        by_name[posixpath.basename(path)].append(path)
    for token in _tokens(body):
        found, kind, reason = [token], "named", "named in the task"
        if token not in files:
            kind, reason = "partial", f"matches {token} in the task"
            found = r.few([p for p in by_name.get(posixpath.basename(token), ()) if p.endswith("/" + token)]
                          if "." in token or "/" in token else [])
            if (not found and ("/" in token or index._sensitive(token)) and not token.endswith("/")
                    and token not in folders and on_disk(token)):
                found, kind, reason = [token], "named", "named in the task"
        for path in found:
            if not r.links.get(path, {}).keys() & {"context", "zone", "named", "partial"}:
                r.seed(path, kind, reason)

    names, defined = _names(body), collections.defaultdict(set)
    for path, file in files.items():
        for symbol in file.symbols:
            for name in {symbol.name, symbol.name.rpartition(".")[2]} & names:
                defined[name].add(path)
    defines = collections.defaultdict(list)
    for name in sorted(defined):
        for path in r.few(defined[name]):
            defines[path].append(name)
    for path, found in defines.items():
        r.seed(path, "symbol", "defines " + ", ".join(found[:3]))

    for path, reason in (closed or {}).items():
        r.add(path, "closed", reason)
    r.expand()
    words = _words(_META_LINE_RE.sub("", body))
    for path, share, common in _match_words(words, files):
        r.add(path, "words", "words: " + ", ".join(common[:3]), share)
    titles = _naming(history, r.seeds)
    if titles:
        r.add(history.path, "history", "entries that name these files")

    entries = []
    for path in r.ordered():
        reasons, confidence = r.reasons(path)
        symbols = _symbols(files.get(path, _PATH_ONLY), names, words)
        if index._sensitive(path):
            reasons = [reasons[0], "sensitive name, path only"]
        elif titles and path == history.path:
            symbols = titles
        entries.append(Entry(path, path in r.new, reasons, confidence, symbols))
    return entries


def _naming(history, seeds):
    """[(title, line)] of the first history entries whose text names one of the seeds."""
    found = []
    for title, line, body in history.entries if history else ():
        if len(found) < MAX_SYMBOLS and not seeds.isdisjoint(_tokens(body)):
            found.append((title, line))
    return found


# --- rendering --------------------------------------------------------------

def _shown(text):
    """A file name cannot forge a line of the list."""
    return text if text.isprintable() else ascii(text)


def _line(entry, state, symbols=True):
    parts = [_shown(entry.path) + (" (new)" if entry.new else "")]
    if symbols and entry.symbols:
        parts.append(", ".join(f"{_shown(name)}:{line}" for name, line in entry.symbols))
    parts += ["; ".join(map(_shown, entry.reasons)), entry.confidence if state == "ok" else _LOWER[entry.confidence]]
    return " | ".join(parts)


def render(entries, budget=BUDGET, state="ok"):
    """Answer of the command. Its whole JSON text stays within `budget` tokens (characters / 4):
    a line too long loses its symbols, then is left out."""
    def answer(lines):
        text = "\n".join(([NOTES[state]] if state in NOTES else []) + lines + [CLOSING])
        out = {"ok": True, "state": state, "listed": len(lines), "candidates": len(entries),
               "estimated_tokens": budget, "text": text}
        size = math.ceil(len(json.dumps(out, ensure_ascii=False)) / 4)
        return size, {**out, "estimated_tokens": size}
    lines = []
    for entry in entries:
        if len(lines) == MAX_FILES:
            break
        for line in (_line(entry, state), _line(entry, state, symbols=False)):
            if answer([*lines, line])[0] <= budget:
                lines.append(line)
                break
    return answer(lines)[1]


# --- reading the project ----------------------------------------------------

def _repository(root, blobs):
    """(state, files, pairs), `blobs` being the result of `gitstate.blobs` to come. The store is not opened
    before `index update` has created its tables: a report must not create it."""
    if store.info()["schema"].get("index") == len(index.tables().migrations):
        view = index.view(root)
        notes = [f.note for f in view.get("files", {}).values() if f.language]
        if view["state"] != "unavailable" and set(notes) != {"not indexed"}:
            return view["state"], view["files"], index.cochanges(view["files"], root=root)
    past, found = _last_commits(root), blobs.result()
    if found is None:
        return "unavailable", {}, {}
    files = {path: _PATH_ONLY for path in sorted(found) if not index._sensitive(path)}
    pairs = collections.Counter()
    for paths in past:
        pairs.update(itertools.combinations(sorted(p for p in paths if p in files), 2))
    return "missing", files, pairs


def _last_commits(root):
    commits = index._commits(root)[:COMMITS_WITHOUT_INDEX]
    return index._read_commits(root, commits).values() if commits else ()


def _history(root, canonical):
    """`History` of a file of crew/CLAUDE_CONTEXT (its former French name too), None without it."""
    hook = crewlib._hook()
    path = config._find(f"CLAUDE_CONTEXT/{canonical}", f"CLAUDE_CONTEXT/{hook.LEGACY_NAMES[canonical]}")
    if path is None:
        return None
    text = hook._HISTORIQUE_COMMENT_RE.sub(lambda m: "\n" * m[0].count("\n"), hook._read_task(path))
    heads = [m for m in hook._HISTORIQUE_HEADER_RE.finditer(text) if m["rest"].strip()]
    ends = [m.start() for m in heads[1:]] + [len(text)]
    entries = [(m["rest"].split()[0].strip("`*").removesuffix(".md"), text.count("\n", 0, m.start()) + 1,
                text[m.end():end]) for m, end in zip(heads, ends)]
    shown = path.relative_to(root) if path.is_relative_to(root) else path  # a worktree may not have it
    return History(shown.as_posix(), entries)


def _closed_files(text, entries, root):
    """{path: reason} for the closed tasks that the task names: files of the commits written in their
    history entry, then paths written there."""
    named = {t.strip(".").removesuffix(".md") for t in re.findall(r"[\w.\-]+", text) if "-" in t or t.endswith(".md")}
    entries = [e for e in entries if e[0] in named]
    changed = _commit_files(root, [i for *_, body in entries for i in _COMMIT_RE.findall(body)])
    found = {}
    for title, _, body in entries:
        for path in (p for i in _COMMIT_RE.findall(body) for p in changed.get(i, ())):
            found.setdefault(path, f"changed by closed task {title}")
        for path in _tokens(body):
            found.setdefault(path, f"named in the history of {title}")
    return found


def _commit_files(root, ids):
    """{id as written: paths changed}; what is not a commit of this repository is left out."""
    if not ids:
        return {}
    ids = list(dict.fromkeys(ids))
    r = gitstate._git(root, "cat-file", "--batch-check", stdin="".join(f"{i}^{{commit}}\n" for i in ids).encode("ascii"))
    lines = r.stdout.decode("utf-8", "replace").splitlines() if r is not None and r.returncode == 0 else ()
    full = {i: line.split()[0] for i, line in zip(ids, lines) if re.fullmatch(r"[0-9a-f]+ commit \d+", line)}
    paths = index._read_commits(root, list(dict.fromkeys(full.values()))) if full else {}
    return {i: paths.get(commit, []) for i, commit in full.items()}


def suggest(task, budget=BUDGET):
    """The list for an open task, by name or path."""
    root, hook = pathlib.Path(crewlib.project_root()), crewlib._hook()
    name = posixpath.basename(task.replace("\\", "/")).removesuffix(".md") + ".md"
    path = config._find(*(f"{folder}/{name}" for folder in config.TASK_FOLDERS))
    if path is None:
        return {"ok": False, "error": f"task not found: {name}"}
    text = hook._read_task(path)
    batches = config._find("CLAUDE_BATCH.md")
    section = hook.task_owners(hook.slugs_by_batch_section(hook._read_task(batches))).get(name) if batches else None
    history, archive = _history(root, "HISTORY.md"), _history(root, "HISTORY_ARCHIVE.md")
    past = [e for h in (history, archive) if h for e in h.entries]
    with concurrent.futures.ThreadPoolExecutor(2) as pool:  # starting Git is slow on Windows
        blobs = pool.submit(gitstate.blobs, root)
        closed = pool.submit(_closed_files, text, past, root)
        state, files, pairs = _repository(root, blobs)
        closed = {path: reason for path, reason in closed.result().items() if path in files}

    def on_disk(relative):
        try:
            return (root / relative).exists()
        except (OSError, ValueError):
            return False
    entries = manifest(text, files, pairs, history, closed,
                       section["zone_paths"] if section else (), on_disk, blobs.result())
    return render(entries, budget, state)


def _budget(value):
    number = int(value)
    if number < MIN_BUDGET:
        raise argparse.ArgumentTypeError(f"at least {MIN_BUDGET}")
    return number


def cli(argv):
    parser = argparse.ArgumentParser(prog="crew_tools.py context")
    parser.add_argument("task", help="open task: my-task or my-task.md")
    parser.add_argument("--budget", type=_budget, default=BUDGET, metavar="TOKENS",
                        help=f"size of the answer, characters / 4 (default %(default)s, at least {MIN_BUDGET})")
    args = parser.parse_args(argv)
    return suggest(args.task, args.budget)
