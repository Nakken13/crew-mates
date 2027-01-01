# -*- coding: utf-8 -*-
"""Stop/SessionEnd/SessionStart/PreToolUse hook — project task management.
At the end of every turn (Stop):
  1. regenerates crew/<dir>/INDEX.md (titles + links),
  2. logs transitions (started / finished / added) in
     crew/CLAUDE_CONTEXT/CHANGELOG_TACHES.md,
  3. blocks the end of the turn if a task is in TODO/, CURRENT_TASKS/ and/or
     PAUSED/ at the same time (never two folders at once),
  4. reminds to log into the history + extract the tests when a task has just been finished,
  5. maintains live PER-SESSION locks (crew_lock.json, multi-Claude
     anti-collision, writes protected by LocksMutex) and blocks the turn if a
     started task has a batch neighbour already locked by another
     session, or if two active batches with overlapping zones are locked
     by different sessions (see crew/CLAUDE_CONTEXT/BATCH_LOCKS.md,
     regenerated every turn),
  6. LOCAL-ONLY git commit (never a push, see `auto_commit_closure`)
     scoped to `crew/` when a task has actually been closed in this
     same turn (file gone from `CURRENT_TASKS/` + `HISTORY.md`
     actually modified) — systematic git trace of every closure without
     pushing anything automatically, the push stays a human decision.
  7. removes from crew/CLAUDE_BATCH.md every `## Batch`/`### Batch` section
     whose listed tasks are ALL struck through (~~`slug.md`~~) — fully
     closed batch (see `prune_closed_batches`) — to keep the
     file from growing indefinitely; the full history stays in
     HISTORY.md, already written when each task is closed. Empty/
     placeholder sections (0 referenced tasks) are never touched.
On PreToolUse (matcher Bash|Edit|Write|MultiEdit, see gate_pretooluse):
  - `Edit`/`Write`/`MultiEdit`: blocks before writing if `file_path` falls
    under a batch `Zone:` locked by ANOTHER session.
  - `Bash`: preventive check before running a `git mv` TODO->CURRENT_TASKS
    (categorized task + no collision), plus a best-effort scan of mutating
    commands (`rm`/`mv`/`cp`/`>` redirection) against the same locked
    zones — Layer 2, a safety net complementing the physical isolation
    by worktree (Layer 1, handled by `/crew-start`).
On PreCompact: saves a checkpoint of the session's task and asks the summary to
keep what a checkpoint cannot know (see precompact).
Never breaks the turn: any internal error -> silent exit 0 (except the
deliberate exit(2) block of gate_pretooluse).
"""
import collections, functools, json, os, re, sys, shlex, time, datetime, pathlib, shutil, fnmatch, subprocess, hashlib, importlib, threading

# Windows looks for `git` in the current folder first: never run one that came with the project.
os.environ.setdefault("NoDefaultCurrentDirectoryInExePath", "1")


def _project_root(start):
    """Project root for `start`: the outermost crew project (`crew/CLAUDE_CONTEXT`)
    between `start` and its git root (`.git` folder or worktree file), else that
    git root, else `start`. A session launched in a subfolder (backend/) must not
    create a phantom `crew/` there, nor be captured by one left by older versions;
    a crew project below the git root (monorepo) keeps its own root."""
    chain = []
    for candidate in (start, *start.parents):
        chain.append(candidate)
        if (candidate / ".git").exists():
            break
    crew = [c for c in chain if (c / "crew" / "CLAUDE_CONTEXT").is_dir()]
    if crew:
        return crew[-1]
    return chain[-1] if (chain[-1] / ".git").exists() else start


ROOT = _project_root(pathlib.Path(os.environ["CLAUDE_PROJECT_DIR"])) if os.environ.get("CLAUDE_PROJECT_DIR") else pathlib.Path(__file__).resolve().parent.parent  # project root


def _resolve_main_root(root):
    """Root of the main checkout for `root`, without spawning git: `root/.git`
    folder -> `root`; file (worktree) -> `gitdir:` line then `commondir`
    of that gitdir, whose parent (`.git`) gives the main checkout. Silent fallback
    to `root` if reading fails, bare repo, or no `crew/CLAUDE_CONTEXT/` in the
    resolved main checkout — never raises."""
    try:
        git = root / ".git"
        if not git.is_file():
            return root
        line = next((l for l in git.read_text(encoding="utf-8").splitlines()
                     if l.startswith("gitdir:")), None)
        if line is None:
            return root
        gitdir = pathlib.Path(line[len("gitdir:"):].strip().replace("\\", "/"))
        if not gitdir.is_absolute():
            gitdir = root / gitdir
        common_rel = (gitdir / "commondir").read_text(encoding="utf-8").strip().replace("\\", "/")
        common = (gitdir / common_rel).resolve()
        if common.name != ".git":
            return root
        main = common.parent
        return main if (main / "crew" / "CLAUDE_CONTEXT").is_dir() else root
    except Exception:
        return root


def _shared_lock_paths(root):
    """(MAIN_ROOT, crew_lock.json, mutex) of the lock shared between the main
    checkout and all its batch worktrees."""
    main = _resolve_main_root(root)
    ctx = main / "crew" / "CLAUDE_CONTEXT"
    return main, ctx / "crew_lock.json", ctx / ".crew_lock.mutex"


MAIN_ROOT, LOCKS_FILE, LOCKS_MUTEX = _shared_lock_paths(ROOT)


def has_project():
    """Whether there is a crew project here (same rule as `crewlib.has_project`): a repository may have a `crew/`
    folder of its own, or none. A worktree may have no crew/ (ignored by Git): the main checkout tells."""
    return LOCKS_FILE.parent.is_dir()


# TODO tasks from other devs that /crew-start must ignore (local, not versioned).
IGNORED_FILE = LOCKS_FILE.with_name("crew_ignored.json")
CREW = ROOT / "crew"
DIRS = {
    "PROBLEMS": CREW / "PROBLEMS",
    "TODO": CREW / "TODO",
    "ICEBOX": CREW / "ICEBOX",
    "CURRENT_TASKS": CREW / "CURRENT_TASKS",
    "PAUSED": CREW / "PAUSED",
    "TESTS": CREW / "TESTS",
    "TESTS/IA": CREW / "TESTS" / "IA",
    "TESTS/DEV": CREW / "TESTS" / "DEV",
}
CTX = CREW / "CLAUDE_CONTEXT"
SNAP = CTX / ".task_state.json"
BATCH_FILE = CREW / "CLAUDE_BATCH.md"
# LOCKS_FILE/LOCKS_MUTEX: lock shared in the main checkout (see
# _shared_lock_paths above), schema session->{batch,tasks,worktree,branch,since,
# starts?: {task: number of claims that rely on its lock, see _try_claim_lock}}.
BATCH_LOCKS_MD = CTX / "BATCH_LOCKS.md"
HISTORIQUE_ROTATE_MONTHS = 6  # beyond this, an entry leaves the live file (see rotate_historique)

# On-disk names. English is canonical (new projects); the former French names stay
# readable so projects created earlier keep working untouched. A legacy file is used only
# while its English twin does not exist (English wins if both are present). Migrate with
# `python crew_update.py <project> --migrate-names` (see the /crew-update skill).
LEGACY_NAMES = {
    "HISTORY.md": "HISTORIQUE.md",
    "HISTORY_ARCHIVE.md": "HISTORIQUE_ARCHIVE.md",
    "TASK_CHANGELOG.md": "CHANGELOG_TACHES.md",
    "LIFECYCLE.md": "CYCLE_DE_VIE.md",
}


def _ctx_file(canonical):
    """Path of a CLAUDE_CONTEXT file, resolved at call time (CTX may be re-pointed)."""
    new, old = CTX / canonical, CTX / LEGACY_NAMES[canonical]
    return old if (old.exists() and not new.exists()) else new


def history_file():
    return _ctx_file("HISTORY.md")


def history_archive_file():
    """The archive follows the naming of the history file it comes from: a legacy-named
    project (HISTORY.md) keeps getting HISTORY_ARCHIVE.md, never a mixed pair."""
    found = _ctx_file("HISTORY_ARCHIVE.md")
    if not found.exists() and history_file().name == LEGACY_NAMES["HISTORY.md"]:
        return CTX / LEGACY_NAMES["HISTORY_ARCHIVE.md"]
    return found


def changelog_file():
    return _ctx_file("TASK_CHANGELOG.md")


def lifecycle_doc_rel():
    """POSIX path (relative to the repo root) of the lifecycle doc, for messages."""
    return f"crew/CLAUDE_CONTEXT/{_ctx_file('LIFECYCLE.md').name}"

LOCK_TTL = datetime.timedelta(hours=6)
# While a failed `start` is undone, its lock belongs to `<session>:undo`, for UNDO_TTL at most (see _undo_start).
UNDO_OWNER = ":undo"
UNDO_TTL = datetime.timedelta(minutes=10)
MUTEX_TTL_SEC = 30  # mutex held longer -> session crashed mid-write, we clear it
MUTEX_WAIT_SEC = 2.0  # max wait before continuing without the mutex (best-effort, never blocks the turn)
SHARED_IO_WAIT_SEC = 0.5  # how long a refused access to a file shared by the sessions is tried again (see _shared_io)
LOCKS_UNAVAILABLE = ("crew/CLAUDE_CONTEXT/crew_lock.json cannot be read or written, so no lock was taken or changed. "
                     "Try again; if it lasts, check the access rights of that file and the disk space.")

INTRO = {
    "PROBLEMS": "Problems. Resolved → move the context to `{history}`.\n\n",
    "TODO": "Tasks not started yet. Start = move the file to `crew/CURRENT_TASKS/` (see `CLAUDE.md`).\n\n",
    "ICEBOX": "Ideas/tasks deliberately parked (distinct from TODO). To resume: move to `crew/TODO/` first.\n\n",
    "CURRENT_TASKS": "Tasks in progress. Done → delete + `crew/CLAUDE_CONTEXT/{history}` entry + `crew/TESTS/<chantier>.md`.\n\n",
    "PAUSED": "Tasks started but blocked on a visual/dev validation the AI cannot do alone. To resume: move to `crew/CURRENT_TASKS/` once the validation is done.\n\n",
    "TESTS": ("Validation checklists for finished features (see `README.md`). "
              "Sorted by who runs them:\n"
              "- [IA](IA/INDEX.md) — tests the AI can run on its own (🤖 auto + 🔍 config/curl/DB/logs)\n"
              "- [DEV](DEV/INDEX.md) — tests that need the dev (🖱️ manual/visual + items without tooling)\n\n"),
    "TESTS/IA": "Tests the AI can run (🤖 auto + 🔍 config/direct request). Single source per chantier; its 🖱️ counterpart is in `../DEV/`.\n\n",
    "TESTS/DEV": "Tests that need the dev (🖱️ manual/visual in the browser, or an item with no AI tooling). The automatable counterpart is in `../IA/`.\n\n",
}


def title_of(f):
    try:
        for line in f.read_text(encoding="utf-8").splitlines():
            if line.startswith("# "):
                return line[2:].strip()
    except Exception:
        pass
    return f.stem


def task_files(d):
    out = {}
    if d.exists():
        for f in sorted(d.glob("*.md")):
            if f.name in ("INDEX.md", "README.md") or f.name.startswith("_"):
                continue
            out[f.name] = title_of(f)
    return out


def regen_index(name, d):
    files = task_files(d)
    lines = [f"# Index {name}\n\n", INTRO.get(name, "").replace("{history}", history_file().name)]
    for fn, t in files.items():
        lines.append(f"- [{t}]({fn})\n")
    if d.exists():
        (d / "INDEX.md").write_text("".join(lines), encoding="utf-8")
    return list(files.keys())


def _test_checklists(d):
    """Test checklist files of a TESTS/ folder: top-level `.md`, INDEX/README and `_*` templates
    excluded. Single rule shared by the TESTS_DONE archiver and `/crew-status`."""
    if not d.exists():
        return []
    return sorted(f for f in d.glob("*.md")
                  if f.name not in ("INDEX.md", "README.md") and not f.name.startswith("_"))


def process_completed_tests():
    """Checks the test files in TESTS/IA/. If they are fully checked
    ([x] present, 0 [ ]), moves them to CLAUDE_CONTEXT/TESTS_DONE/."""
    done_dir = CTX / "TESTS_DONE"
    done_dir.mkdir(parents=True, exist_ok=True)
    moved = []
    ia_dir = DIRS["TESTS/IA"]
    if ia_dir.exists():
        for f in _test_checklists(ia_dir):
            content = f.read_text(encoding="utf-8")
            if "[ ]" not in content and ("[x]" in content.lower() or "[X]" in content):
                # Use replace() to overwrite if the file already exists
                f.replace(done_dir / f.name)
                moved.append(f.name)
    return moved


_TASK_LINE_HEAD = r"^[ \t]*(?:\d+\.|[-*])\s*"  # list marker of a CLAUDE_BATCH.md line
_TASK_REF_DIR = r"`(?:[\w\-./]*/)?"            # opening backtick + optional dir prefix
TASK_LINE_RE = re.compile(
    _TASK_LINE_HEAD + r"(~~)?" + _TASK_REF_DIR + r"([\w\-.]+\.md)`(~~)?",
    re.MULTILINE,
)


def check_batches():
    """Warns (non-blocking) if a TODO/CURRENT/PAUSED task is not categorized
    in CLAUDE_BATCH.md, or if the file references a task that no longer exists. Refs = slugs
    of the list lines only (TASK_LINE_RE) → header prose (`CLAUDE.md`), the
    Zone line and `<...>.md` placeholders are ignored. Struck-through refs
    (~~`slug.md`~~) mark a task already finished/removed by project
    convention: its file has normally been deleted, so they are excluded from the
    scan to avoid a false positive on every closure."""
    warnings = []
    if not BATCH_FILE.exists():
        return warnings
    text = BATCH_FILE.read_text(encoding="utf-8")
    referenced = {
        m.group(2) for m in TASK_LINE_RE.finditer(text) if not (m.group(1) and m.group(3))
    }
    actual = active_task_slugs()  # same TODO/CURRENT_TASKS/PAUSED scan, single source
    for f in sorted(actual - referenced):
        warnings.append(f"[batch] Task not categorized in CLAUDE_BATCH.md: `{f}`")
    for f in sorted(referenced - actual):
        warnings.append(f"[batch] CLAUDE_BATCH.md references a task that does not exist: `{f}`")
    return warnings


def _task_line_counts(body):
    """Counts, over the list lines of a batch section (`- `/`N. ` followed
    by a `slug.md` ref), how many reference a task and how many are
    struck through (~~...~~). Anchored at line start to ignore incidental .md refs
    in prose (e.g. 'see `HISTORY.md`') or in the Zone line."""
    total = closed = 0
    for m in TASK_LINE_RE.finditer(body):
        total += 1
        if m.group(1) and m.group(3):
            closed += 1
    return total, closed


def prune_closed_batches(text):
    """Removes from CLAUDE_BATCH.md the '## Batch'/'### Batch' sections whose
    listed tasks are ALL struck through (fully closed batch) — avoids
    the file growing indefinitely with finished batches (their
    full history stays in HISTORY.md, already written when each
    task is closed). Sections with no referenced task (empty batch/
    placeholder, e.g. 'Batch A' with `<slug>.md`) are left intact.
    Returns (new_text, removed_headers)."""
    headers = list(re.finditer(r"^#{2,3}\s*Batch\b.*$", text, re.MULTILINE))
    removed = []
    keep_spans = []
    cursor = 0
    for i, m in enumerate(headers):
        body_start = m.end()
        body_end = headers[i + 1].start() if i + 1 < len(headers) else len(text)
        total, closed = _task_line_counts(text[body_start:body_end])
        if total and total == closed:
            removed.append(m.group().lstrip("#").strip())
            keep_spans.append((cursor, m.start()))
            cursor = body_end
    if not removed:
        return text, []
    keep_spans.append((cursor, len(text)))
    new_text = "".join(text[a:b] for a, b in keep_spans)
    new_text = re.sub(r"\n{3,}", "\n\n\n", new_text)
    return new_text, removed


def rotate_graphify_snapshots(keep=3):
    """Purges the dated snapshots graphify-out/YYYY-MM-DD (regenerable via
    `graphify update .`), keeping the `keep` most recent. Lexical sort
    = chronological sort with this name format."""
    out = ROOT / "graphify-out"
    if not out.exists():
        return
    dated = sorted(d for d in out.glob("20??-??-??") if d.is_dir())
    for d in dated[:-keep]:
        shutil.rmtree(d, ignore_errors=True)


_HISTORIQUE_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_HISTORIQUE_HEADER_RE = re.compile(r"^## (?P<rest>.+)$", re.MULTILINE)
_HISTORIQUE_DATE_RE = re.compile(r"^.+? — (?P<date>\d{4}-\d{2}-\d{2})(?:\s.*)?$")
# A word that is only a day. `1.10.11` and `2026.1.15` are versions.
_HEADING_DAY_RE = re.compile(r"\d{4}([-/])\d{1,2}\1\d{1,2}(?:T\S*)?|\d{1,2}([-/.])\d{1,2}\2\d{4}|\d{1,2}/\d{1,2}(?:/\d{2})?")
# First word, then the times and the notes in parentheses that follow it.
_HEADING_NOTE_RE = re.compile(r"^(\S+)(?:\s+(?:\([^()]*\)|\d{1,2}(?:h(?:\d{2})?|(?::\d{2}){1,2})[:,]?(?!\S)))+")


def heading_slug(rest):
    """Task named by the history heading `## <rest>`, "" without one: first word that is neither a day nor
    punctuation. A time or a note in parentheses right after a leading day is not the task.
    Same function in crew_hook.py and spec_to_task_hook.py, which runs without the engine: edit both."""
    words = rest.split()
    if words and _HEADING_DAY_RE.fullmatch(words[0].strip("`*_()[]:,.")):
        words = _HEADING_NOTE_RE.sub(r"\1", rest.strip()).split()
    for word in words:
        slug = word.lstrip("`*()[]:,").rstrip("`*()[]:,.")
        if any(map(str.isalnum, slug)) and not _HEADING_DAY_RE.fullmatch(slug.strip("_")):
            return slug.removesuffix(".md")
    return ""


def history_heading(rest):
    """(slug, date) of the history heading `## <rest>`: `<slug> — YYYY-MM-DD` is the form to write,
    `YYYY-MM-DD — <slug> (...)` is accepted. `date`: None in any other format or for a day that does not exist."""
    first = (rest.split() or [""])[0].strip("`*_()[]:,.")
    later = _HISTORIQUE_DATE_RE.match(rest.strip())
    date = first if re.fullmatch(r"\d{4}-\d{2}-\d{2}", first) else later and later["date"]
    try:
        date = date and datetime.date.fromisoformat(date)
    except ValueError:
        date = None
    return heading_slug(rest), date


HistoryEntry = collections.namedtuple("HistoryEntry", "slug date heading body start end")


def history_entries(text):
    """Entries of a history, the only walk through its headings. Those inside an HTML comment are not entries
    (format example of HISTORY.md): comments are blanked, so `start` and `end` are positions in `text`."""
    bare = _HISTORIQUE_COMMENT_RE.sub(lambda m: re.sub(r"[^\n]", " ", m[0]), text)
    heads = list(_HISTORIQUE_HEADER_RE.finditer(bare))
    for m, end in zip(heads, [*(following.start() for following in heads[1:]), len(bare)]):
        yield HistoryEntry(*history_heading(m["rest"]), m["rest"].strip(), bare[m.end():end], m.start(), end)


def rotate_historique_entries(text, cutoff):
    """Splits HISTORY.md into (text to keep, text to archive, archived
    slugs, or the heading of an entry without one): an entry whose date
    (`history_heading`) is earlier than `cutoff` (date) goes into the second. Without rotation the
    file grows endlessly — every future full read (agent,
    skill) gets more expensive in tokens even when following the rule
    'read by slices' (the lifecycle doc § Context efficiency), since
    finding the right slice already assumes knowing where to look. A header
    with no parseable date (malformed entry, e.g. `## verif-fork-throwaway`)
    is NEVER rotated blindly — unable to compare it to the cutoff,
    it stays in the live file."""
    entries = list(history_entries(text))
    if not entries:
        return text, "", []
    kept, archived, slugs = [text[:entries[0].start]], [], []  # preamble (file intro) always kept
    for e in entries:
        old = e.date and e.date < cutoff
        (archived if old else kept).append(text[e.start:e.end])
        if old:
            slugs.append(e.slug or e.heading)
    return "".join(kept), "".join(archived), slugs


def rotate_historique(now_dt, months=HISTORIQUE_ROTATE_MONTHS):
    """Applies rotate_historique_entries to HISTORY.md on disk: archived
    entries are removed from the live file and appended
    to HISTORY_ARCHIVE.md, never lost. Returns the archived slugs
    (empty list = nothing to do, the normal case most turns)."""
    histo = history_file()
    if not histo.exists():
        return []
    text = histo.read_text(encoding="utf-8")
    cutoff = now_dt.date() - datetime.timedelta(days=30 * months)
    kept, archived, slugs = rotate_historique_entries(text, cutoff)
    if not slugs:
        return []
    histo.write_text(kept, encoding="utf-8")
    archive = history_archive_file()
    head = ""
    if not archive.exists():
        head = ("# Archived history\n\n"
                f"> Entries older than {months} months, moved automatically "
                f"from `{histo.name}` by the Stop hook (`rotate_historique`). "
                "Same content, just outside the default reading path — grep here "
                "if an old entry seems to be missing.\n\n")
    with archive.open("a", encoding="utf-8") as fh:
        fh.write(head + archived)
    return slugs


def _crewlib(name):
    """Module `crewlib.<name>`, None if it cannot be imported (old manual clone without the package).
    The only way this file reaches `crewlib`, always lazily: the PreToolUse path must stay cheap."""
    try:
        # Run as a script, this file is `__main__`: without this, crewlib would execute it a second time.
        sys.modules.setdefault("crew_hook", sys.modules[__name__])
        return importlib.import_module(f"crewlib.{name}")
    except Exception:
        return None


CHECKPOINT_WAIT_SEC = 3.0  # normally about 1 s; the PreCompact hook must be over within 5 s


def _within(seconds, fn):
    """`fn()`, None if it fails or takes longer than `seconds` (it is then abandoned: see the end of this file)."""
    result = []
    thread = threading.Thread(target=lambda: result.append(_safe(fn, None)), daemon=True)
    thread.start()
    thread.join(seconds)
    return result[0] if result else None


def _record_events(rows):
    """Task events for the usage attribution (crewlib/events.py). `rows()` -> [(event, slug, session, batch)],
    called here so that computing them cannot fail the caller either. Use it once the operation has succeeded
    and outside LocksMutex. An opening is turned into `reopen` by the log. Never raises, never prints: an event may be lost, a start or a closure may not."""
    try:
        known = [r for r in rows() if r[2]]
        events = _crewlib("events") if known else None
        if events:
            opening = any(r[0] in ("start", "resume") for r in known)
            events.record(known, _history_slugs() if opening else ())
    except Exception:
        pass


def _record_route(task, advice, session):
    """Advice of crewlib/route.py, kept to be compared with what was used. Never raises: it may be lost."""
    try:
        if session:
            _crewlib("route").record(task, advice, session)
    except Exception:
        pass


def _batch_of(slug, sections):
    section = find_section_for(slug, sections) or _batch_section(slug)
    return _batch_key(section["header"]) if section else None


class LocksMutex:
    """Portable file lock (Windows included: no fcntl) around the
    read-modify-write critical section of crew_lock.json. Implemented via
    O_CREAT|O_EXCL on a separate marker file (atomic creation guaranteed
    by the OS on both sides). Best-effort: a few short attempts, then we
    continue without the mutex rather than risk blocking the turn (the hook must
    never break a turn); a mutex held longer than MUTEX_TTL_SEC is discarded
    (session probably crashed mid-write)."""

    def __init__(self):
        self._acquired = False

    def __enter__(self):
        self._acquired = False
        deadline = time.monotonic() + MUTEX_WAIT_SEC
        while True:
            try:
                fd = os.open(str(LOCKS_MUTEX), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.close(fd)
                self._acquired = True
                return self
            except (FileExistsError, PermissionError):  # PermissionError: on Windows, the file is being deleted
                try:
                    if time.time() - LOCKS_MUTEX.stat().st_mtime > MUTEX_TTL_SEC:
                        LOCKS_MUTEX.unlink(missing_ok=True)
                        continue
                except Exception:
                    pass
                if time.monotonic() >= deadline:
                    return self  # best-effort: not acquired, carry on anyway
                time.sleep(0.05)
            except Exception:
                return self  # best-effort: no mutex, carry on anyway

    def __exit__(self, *exc_info):
        # Never remove the marker if THIS instance did not create it
        # (timeout/error at enter): otherwise we would delete the lock of ANOTHER
        # session still writing (see code-review).
        if self._acquired:
            try:
                LOCKS_MUTEX.unlink()
            except Exception:
                pass


def _shared_io(access):
    """Runs `access`, again while it is refused, for SHARED_IO_WAIT_SEC: Windows refuses to open a file that is being
    replaced, and to replace a file that is being read. It lasts a few milliseconds."""
    deadline = time.monotonic() + SHARED_IO_WAIT_SEC
    while True:
        try:
            return access()
        except PermissionError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.01)


def _read_shared_json(path):
    """Content of a JSON file shared by the sessions, None if missing or corrupt. There but not readable -> OSError:
    taken for an empty one, it would be saved as such and lose what the others wrote."""
    try:
        return json.loads(_shared_io(lambda: path.read_text(encoding="utf-8")))
    except (FileNotFoundError, ValueError, RecursionError):
        return None


def _write_atomic(path, text):
    """Writes `path` through a temporary file: never truncated if the process is killed."""
    tmp = path.with_name(path.name + ".tmp")

    def write():
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, path)
    _shared_io(write)


def load_locks():
    """Loads crew_lock.json. Guaranteed return shape: {"sessions": {...}}
    (one entry per active session, see module docstring) — a missing,
    corrupted, or old flat-format (.batch_locks.json) file falls back to an empty
    base rather than propagating an unexpected shape to callers. A file that is there
    but cannot be read adds `"unreadable": True`: the locks exist, nobody knows which."""
    try:
        data = _read_shared_json(LOCKS_FILE)
    except OSError:
        return {"sessions": {}, "unreadable": True}
    return data if isinstance(data, dict) and isinstance(data.get("sessions"), dict) else {"sessions": {}}


def save_locks(locks):
    """Atomic write. Returns whether it is written: never for locks that could
    not be read, it would erase those of every session."""
    if locks.get("unreadable"):
        return False
    try:
        _write_atomic(LOCKS_FILE, json.dumps(locks, ensure_ascii=False, indent=2))
    except OSError:
        return False
    _sync_gate_marker(locks)
    return True


GATE_MARKER = ".gate_armed"


def _sync_gate_marker(locks):
    """Marker `crew/CLAUDE_CONTEXT/.gate_armed`: present iff >= 2 sessions in
    `locks`, otherwise the anti-collision guard is moot and the shell command of
    hooks.json skips the Python spawn (see PreToolUse). The pre-filter tests
    `$CLAUDE_PROJECT_DIR/...` (= current worktree) while the lock lives in the
    main checkout: the marker is set in the main checkout AND in every registered
    worktree. Its content lists the armed worktrees, so they can be disarmed
    even after their session has disappeared from the lock. Best-effort: never
    raises."""
    try:
        main_marker = LOCKS_FILE.parent / GATE_MARKER
        previous = []
        try:
            previous = json.loads(main_marker.read_text(encoding="utf-8"))
        except Exception:
            pass
        sessions = locks.get("sessions", {})
        armed = len(sessions) >= 2
        wanted = []
        for info in sessions.values() if armed else ():
            wt = info.get("worktree") if isinstance(info, dict) else None
            ctx = str((MAIN_ROOT / wt).resolve() / "crew" / "CLAUDE_CONTEXT") if wt else None
            if ctx and pathlib.Path(ctx).is_dir() and ctx not in wanted:
                wanted.append(ctx)
        for ctx in previous if isinstance(previous, list) else []:
            if ctx not in wanted:
                _unlink_quiet(pathlib.Path(ctx) / GATE_MARKER)
        if armed:
            for ctx in wanted:
                _write_quiet(pathlib.Path(ctx) / GATE_MARKER, "[]")
            _write_quiet(main_marker, json.dumps(wanted))
        else:
            _unlink_quiet(main_marker)
    except Exception:
        pass


def _unlink_quiet(path):
    try:
        path.unlink()
    except Exception:
        pass


def _write_quiet(path, text):
    try:
        if not (path.is_file() and path.read_text(encoding="utf-8") == text):
            path.write_text(text, encoding="utf-8")
    except Exception:
        pass


WARNING_COOLDOWN_MINUTES = 30


def migrate_legacy_worktree_lock():
    """Merges into the shared lock the old local `crew_lock.json` of a
    worktree (before centralization in the main checkout), under mutex, then
    deletes it. Per session, the most recent `since` wins. No-op from the
    main checkout or without a legacy file; never raises."""
    try:
        legacy = CTX / "crew_lock.json"
        if ROOT == MAIN_ROOT or not legacy.exists() or legacy.resolve() == LOCKS_FILE.resolve():
            return
        old = json.loads(legacy.read_text(encoding="utf-8")).get("sessions", {})
        with LocksMutex():
            locks = load_locks()
            sessions = locks["sessions"]
            for sid, info in old.items():
                if not isinstance(info, dict):
                    continue
                if sid not in sessions or str(info.get("since", "")) > str(sessions[sid].get("since", "")):
                    sessions[sid] = info
            merged = save_locks(locks)
        if merged:
            legacy.unlink()
    except Exception:
        pass


def _throttle_warnings(category, warnings, locks, now_dt, cooldown_minutes=WARNING_COOLDOWN_MINUTES):
    """Only surfaces a non-blocking warning (check_batches/check_zone_overlaps)
    once, then at most once per `cooldown_minutes` while the
    condition that triggered it stays true — without this the same line is
    re-printed on stderr on EVERY Stop turn (context cost proportional to the
    number of turns, not to the number of real conditions to fix). State
    persisted in locks["warned"][category]: {text -> last ISO
    timestamp emitted}, saved by the same save_locks(locks) as the rest of the
    lock file. A key whose condition has disappeared is purged (no
    memory leak) and warns again immediately if it reappears later
    rather than inheriting a stale cooldown."""
    # Scoped per checkout (the lock is shared): otherwise two checkouts
    # mask each other's warnings. Key unchanged for the main checkout.
    key = category if ROOT == MAIN_ROOT else f"{category}@{ROOT.name}"
    bucket = locks.setdefault("warned", {}).setdefault(key, {})
    current = set(warnings)
    for stale in set(bucket) - current:
        del bucket[stale]
    due = []
    for w in warnings:
        last = bucket.get(w)
        if last is not None:
            try:
                elapsed_min = (now_dt - datetime.datetime.fromisoformat(last)).total_seconds() / 60
            except Exception:
                elapsed_min = cooldown_minutes + 1
            if elapsed_min < cooldown_minutes:
                continue
        bucket[w] = now_dt.isoformat()
        due.append(w)
    return due


def _session_expired(info, now_dt):
    """Session entry older than LOCK_TTL (session probably
    crashed) or corrupted (no readable ISO `since`)."""
    since_raw = info.get("since") if isinstance(info, dict) else None
    try:
        return now_dt - datetime.datetime.fromisoformat(since_raw) > LOCK_TTL
    except Exception:
        return True


def purge_stale_locks(locks, now_dt):
    """Removes SESSION entries older than LOCK_TTL (session probably
    crashed) — tasks + worktree + branch go together, a session cannot
    be half purged. Returns the sorted list of purged session_ids."""
    sessions = locks.setdefault("sessions", {})
    stale = []
    for sid, info in list(sessions.items()):
        if _session_expired(info, now_dt):
            stale.append(sid)
            del sessions[sid]
    return sorted(stale)


def _slug_session_map(locks):
    """Derived slug -> session_id view built from sessions[*].tasks — single
    source consumed by check_batch_collisions / _section_lock_sessions /
    regen_batch_locks_md, to avoid duplicating the derivation logic.
    A slug should never belong to 2 sessions at once (an invariant
    violation rather than a normal case); if it happens anyway (bug
    elsewhere or manual edit of crew_lock.json), the last iterated session
    silently wins without this warning — report it on stderr rather than
    letting it pass without a trace."""
    out = {}
    for sid, info in locks.get("sessions", {}).items():
        for slug in info.get("tasks", []) or []:
            if slug in out and out[slug] != sid:
                sys.stderr.write(
                    f"[crew_lock] inconsistency: `{slug}` appears in the tasks of 2 sessions "
                    f"(`{out[slug]}` and `{sid}`) — lock probably corrupted, "
                    f"session `{sid}` kept.\n"
                )
            out[slug] = sid
    return out


def _batch_key(header):
    """Stable identity of a batch: header truncated at the first ' · ' (the suffix
    is a displayed status — 'not started', 'in progress (next: 04)' — that
    changes without the batch changing)."""
    return (header or "").split(" · ", 1)[0].strip()


def _batch_slug(header):
    """Filesystem/branch-safe slug derived from the batch key (e.g.
    'Batch plugin-packaging' -> 'plugin-packaging'), used to name the
    dedicated worktree and branch of this batch deterministically."""
    text = re.sub(r"^Batch\b\s*[:\-—]?\s*", "", _batch_key(header), flags=re.IGNORECASE).strip()
    slug = re.sub(r"[^a-zA-Z0-9]+", "-", text).strip("-").lower()
    return slug or "batch"


def _worktree_paths_for(header):
    """Worktree path (sibling of the main checkout) + deterministic branch
    name for a batch, derived from its header (see _batch_slug)."""
    slug = _batch_slug(header)
    return f"../{MAIN_ROOT.name}-batch-{slug}", f"crew/batch-{slug}"


def _register_task_lock(slug, session_id, locks, now_dt, sections=None):
    """Adds `slug` to the tasks of session `session_id` in `locks`
    (creates the session entry if missing, deriving batch/worktree/branch
    from CLAUDE_BATCH.md via find_section_for), refreshes its `since`.
    Idempotent: does not duplicate `slug` if already present. A session is
    assumed to carry only one batch at a time (product rule of
    /crew-start, § 'What this skill does not do'); if a slug from ANOTHER
    batch is registered on a session that already has one, the entry's batch/worktree/
    branch are NOT overwritten (keeps the first source of
    truth) but the inconsistency is reported on stderr rather than staying
    invisible (same spirit as the _slug_session_map warning). Returns
    the updated session entry."""
    sections = sections if sections is not None else load_sections()
    section = find_section_for(slug, sections) or _batch_section(slug)
    sessions = locks.setdefault("sessions", {})
    info = sessions.setdefault(session_id, {"batch": None, "tasks": [], "worktree": None,
                                              "branch": None, "since": now_dt.isoformat()})
    info["since"] = now_dt.isoformat()
    if section and info.get("batch") is None:
        info["batch"] = _batch_key(section["header"])
        info["worktree"], info["branch"] = _worktree_paths_for(section["header"])
    elif section and _batch_key(info.get("batch")) != _batch_key(section["header"]):
        sys.stderr.write(
            f"[crew_lock] inconsistency: session `{session_id}` registers `{slug}` "
            f"(batch \"{section['header']}\") while it already holds batch "
            f"\"{info.get('batch')}\" — a session should only carry one batch at a time.\n"
        )
    if slug not in info["tasks"]:
        info["tasks"].append(slug)
    return info


# `## Unsorted` is canonical; `## À classer` / `## A classer` are the legacy French headers.
UNSORTED_HEADER_RE = re.compile(r"^#{2,3}\s*(?:Unsorted|[AÀ] classer)\b", re.MULTILINE | re.IGNORECASE)
# `Zone : `a/`, `b.py`` line, in a batch section or a task file (only backticked paths count).
ZONE_LINE_RE = re.compile(r"^\*{0,2}Zone\b[^:\n]*:\*{0,2}\s*(.+)$", re.MULTILINE)
_SLUG_REF_RE = re.compile(r"`(?:[\w\-./]*/)?([\w\-.]+\.md)`")  # `x.md` or `crew/<dir>/x.md`
_STRUCK_RE = re.compile(r"~~\s*`(?:[\w\-./]*/)?([\w\-.]+\.md)`\s*~~")  # ~~`x.md`~~ = closed task


def _zone_raw(text):
    """Text after `Zone :` on the first Zone line of `text`, "" if none."""
    m = ZONE_LINE_RE.search(text)
    return m.group(1) if m else ""


def _zone_paths(zone_raw):
    """Backticked paths of a Zone line (the only ones the engine reads)."""
    return set(re.findall(r"`([^`]+)`", zone_raw))


def slugs_by_batch_section(text):
    """Parses CLAUDE_BATCH.md: splits on the '## Batch'/'### Batch' headers,
    extracts for each section the `xxx.md` slugs referenced in backticks
    (bare format or full path `crew/<subfolder>/xxx.md`), and the paths
    declared on its `Zone : ...` line (for cross-batch overlap
    detection, see check_zone_overlaps)."""
    sections = []
    headers = list(re.finditer(r"^#{2,3}\s*Batch\b.*$", text, re.MULTILINE))
    # The "Unsorted" (legacy: "À classer") section (unknown zone) is not a batch: it bounds the
    # last section instead of being swallowed into it.
    unclassified = UNSORTED_HEADER_RE.search(text)
    for i, m in enumerate(headers):
        start = m.end()
        end = headers[i + 1].start() if i + 1 < len(headers) else len(text)
        if unclassified and start < unclassified.start() < end:
            end = unclassified.start()
        body = text[start:end]
        raw_refs = _SLUG_REF_RE.findall(body)
        slugs = set(raw_refs)
        struck = set(_STRUCK_RE.findall(body))  # closed tasks
        ordered = list(dict.fromkeys(raw_refs))  # order of appearance = intended sequencing of the batch
        zone_raw = _zone_raw(body)
        zone_paths = _zone_paths(zone_raw)
        sections.append({"header": m.group().lstrip("#").strip(), "slugs": slugs, "zone_paths": zone_paths,
                         "ordered": ordered, "struck": struck, "zone_raw": zone_raw})
    return sections


def find_section_for(slug, sections):
    for section in sections:
        if slug in section["slugs"]:
            return section
    return None


def load_sections():
    """Parses the CLAUDE_BATCH.md of this checkout into batch sections (empty list if missing).
    To search by task, from a worktree too: `_sections_for`."""
    return slugs_by_batch_section(BATCH_FILE.read_text(encoding="utf-8")) if BATCH_FILE.exists() else []


def _sections_for(names):
    """Batch sections, for a search by task. In a worktree CLAUDE_BATCH.md may be absent (ignored by Git) or older than
    some of the tasks `names`: the sections of the main checkout that list those come first. A batch may then be there
    twice: not for `check_zone_overlaps`, which compares the sections with each other."""
    sections = load_sections()
    missing = set(names).difference(*(s["slugs"] for s in sections))
    if missing and ROOT != MAIN_ROOT:
        known = slugs_by_batch_section(_read_task(MAIN_ROOT / "crew" / "CLAUDE_BATCH.md"))
        sections = [s for s in known if s["slugs"] & missing] + sections
    return sections


def _batch_section(name):
    """Batch section of a task."""
    return find_section_for(name, _sections_for([name]))


def _task_zone(name, text):
    """Paths of the `Zone :` line of a task, else of its batch."""
    zone = _zone_paths(_zone_raw(text))
    if not zone:
        section = _batch_section(name)
        zone = section["zone_paths"] if section else ()
    return sorted(zone)


def _lock_holder(locks, sid):
    """Who holds a lock, for a refusal."""
    if sid.endswith(UNDO_OWNER):
        return "a failed start that is still being undone, try again in a moment"
    return f"another session (since {locks['sessions'][sid].get('since', '?')})"


def check_batch_collisions(started, sections, locks, session_id):
    """For each task that starts, checks that its neighbours in the same batch
    section are not already locked by ANOTHER session. Returns a
    combined blocking reason (or None)."""
    slug_sessions = _slug_session_map(locks)
    reasons = []
    for f in sorted(started):
        section = find_section_for(f, sections)
        if not section:
            continue
        for neighbor in sorted(section["slugs"] - {f}):
            other_session = slug_sessions.get(neighbor)
            if other_session and other_session != session_id:
                reasons.append(
                    f"batch \"{section['header']}\": `{f}` starts while `{neighbor}` "
                    f"is already locked by {_lock_holder(locks, other_session)}"
                )
    if not reasons:
        return None
    return ("Live batch lock — collision detected: " + " ; ".join(reasons) +
            ". Wait for the other session to finish or pick a task from another batch.")


def _tokenize_command(command):
    """Words of a Bash command, with `/` as separator. Always read as a POSIX shell (Git Bash on Windows): the quotes
    around a path must go. A command that `shlex` cannot read is only split on spaces."""
    try:
        tokens = shlex.split(command, posix=True)
    except ValueError:
        tokens = command.split()
    return [t.replace("\\", "/") for t in tokens]


def _extract_git_mv_task(command):
    """If `command` runs a `git mv` moving a file from
    crew/TODO/ OR crew/PAUSED/ to crew/CURRENT_TASKS/, returns its slug
    (file name) and "TODO" or "PAUSED". Otherwise (None, None). A command that is only quoted
    (heredoc, comment) does not count, except without crewlib/shellwrites.py:
    every `mv` of the text is then taken. Best-effort: does not parse a complex
    shell, only covers the documented case `git mv crew/{TODO,PAUSED}/
    x.md crew/CURRENT_TASKS/x.md` (with possible flags before the two
    paths). PAUSED is treated like TODO here: a post-pause resume must
    fall under the same preventive batch anti-collision check
    (`_claim_git_mv_lock`/`check_batch_collisions`) as a first start,
    see code review. Tries ALL occurrences of `mv` in the command
    (not only the first): a compound command may have an unrelated `mv`
    before the real `git mv` to watch."""
    todo_name, current_name = DIRS["TODO"].name, DIRS["CURRENT_TASKS"].name
    paused_name = DIRS["PAUSED"].name
    if "mv" not in command or current_name not in command:
        return None, None
    if todo_name not in command and paused_name not in command:
        return None, None
    scan = _crewlib("shellwrites")
    if scan:
        moves = scan.moves(command)
    else:
        words = _tokenize_command(command)
        moves = [words[i + 1:] for i, word in enumerate(words) if word == "mv"]
    for words in moves:
        args = [w.replace("\\", "/") for w in words if not w.startswith("-")]
        if len(args) < 2:
            continue
        src, dst = args[0], args[1]
        if f"{current_name}/" not in dst or not src.endswith(".md"):
            continue
        for folder in ("TODO", "PAUSED"):
            if f"{DIRS[folder].name}/" in src:
                return src.rsplit("/", 1)[-1], folder
    return None, None


def _extract_resume_claim(command):
    """Recognizes the no-op marker `: "crew-resume:<slug>.md"` that a
    `/crew-start` (Case A: resuming a task ALREADY in CURRENT_TASKS, no
    `git mv` so nothing for `_extract_git_mv_task` to intercept) must run
    before resuming work. `:` is the Bash no-op (no side effect)
    — only the command text carries the intent to the hook. Found anywhere in the
    text, so a command may only quote it: `_claim_resume_lock` checks the task.
    Returns the slug if found, otherwise None."""
    m = re.search(r"crew-resume:([\w\-.]+\.md)", command)
    return m.group(1) if m else None


def _try_claim_lock(slug, session_id, action_verb, sections=None, extra_check=None, on_success=None):
    """Primitive shared by `_claim_lock` (hook: exit 2) and `start_task` (CLI: JSON):
    under mutex, reload + purge + check that no OTHER session already holds
    this exact slug (TOCTOU-safe with respect to any read of `locks`
    done by the caller BEFORE the mutex), then an optional `extra_check(locks) ->
    reason|None` (e.g. `check_batch_collisions` for batch
    neighbours), registers the lock (`_register_task_lock`) and saves.
    Returns the blocking reason (nothing written) or None once the lock is
    registered — `action_verb` ('resume'/'start') humanizes the message.
    `starts` in the session entry counts, per task, the claims that rely on its lock: one that
    fails takes its own back and frees the lock only if it was the last (`_undo_start`). A lock already
    there without a count (Stop hook, older engine) counts for one.
    Optional `on_success(locks)` runs right after `save_locks`, still under
    mutex (e.g. regen_batch_locks_md)."""
    with LocksMutex():
        locks = load_locks()
        now_dt = datetime.datetime.now()
        purge_stale_locks(locks, now_dt)
        holder = _slug_session_map(locks).get(slug)
        if holder and holder != session_id:
            if holder.endswith(UNDO_OWNER):
                return f"Live lock — a start of `{slug}` that failed is still being undone. Try again in a moment."
            since = locks.get("sessions", {}).get(holder, {}).get("since", "?")
            return (
                f"Live lock — `{slug}` has already been picked up by another session "
                f"(since {since}). Wait for that session to finish before you {action_verb} the same task "
                "(or pick another task)."
            )
        if extra_check is not None:
            reason = extra_check(locks)
            if reason:
                return reason
        starts = _register_task_lock(slug, session_id, locks, now_dt, sections).setdefault("starts", {})
        starts[slug] = (starts.get(slug, 1) if holder else 0) + 1
        if not save_locks(locks):
            return LOCKS_UNAVAILABLE
        if on_success is not None:
            on_success(locks)
    return None


def _claim_lock(slug, session_id, action_verb, sections=None, extra_check=None, on_success=None):
    """Hook flavour of `_try_claim_lock`: blocks (exit 2 + stderr) on any collision."""
    reason = _try_claim_lock(slug, session_id, action_verb, sections, extra_check, on_success)
    if reason:
        sys.stderr.write(reason + "\n")
        sys.exit(2)


def _task_is_in(slug, section, *folders):
    """Whether the task file is in one of these folders of crew/: here, in the main checkout, or in the worktree of its
    batch (`section`, None if unknown)."""
    checkouts = {ROOT, MAIN_ROOT, *([MAIN_ROOT / _worktree_paths_for(section["header"])[0]] if section else [])}
    return slug in _task_slugs(*(c / "crew" / folder for c in checkouts for folder in folders))


def _claim_resume_lock(slug, session_id):
    """Claims (or refreshes) the live lock for a task ALREADY present in
    CURRENT_TASKS that a session resumes (`/crew-start` Case A), or in PAUSED.
    Does nothing for any other name: the command only quotes the marker. Closes the hole
    in the historical mechanism: the lock was only set at the time of the `git mv`
    TODO->CURRENT_TASKS (see `_extract_git_mv_task`/`started` in `main()`),
    so two sessions independently resuming the SAME task already
    in CURRENT_TASKS (no `git mv`, hence no `started`) never
    triggered any check — neither lock nor collision.
    Preventive (before the session starts editing the task), not
    retroactive like the Stop check. See `_claim_lock` for details."""
    sections = _sections_for([slug])
    if not _task_is_in(slug, find_section_for(slug, sections), "CURRENT_TASKS", "PAUSED"):
        return
    _claim_lock(slug, session_id, "resume", sections)
    _record_events(lambda: [("resume", slug, session_id, _batch_of(slug, sections))])


def _claim_git_mv_lock(slug, session_id, sections):
    """Registers the live lock for a task started via `git mv`
    TODO->CURRENT_TASKS (gate_pretooluse), BEFORE the mv actually runs
    — closes the worktree hole (the Stop hook is ROOT-anchored, it never sees
    a `git mv` done from `../<repo>-batch-<slug>/`, see task
    fix-worktree-gitmv-lock-registration-gap). Adds to `_claim_lock` the
    batch-neighbour check (`check_batch_collisions`, fresh under
    mutex — closes the TOCTOU with the `locks` read already done earlier in
    gate_pretooluse for the generic scan of the same invocation) and the
    regeneration of BATCH_LOCKS.md: otherwise the human doc would lag
    behind crew_lock.json until the next Stop turn. `active` computed OUTSIDE
    the mutex (disk I/O unrelated to crew_lock.json, same reasoning as
    in `main()`)."""
    active = active_task_slugs()
    _claim_lock(
        slug, session_id, "start", sections=sections,
        extra_check=lambda locks: check_batch_collisions({slug}, sections, locks, session_id),
        on_success=lambda locks: regen_batch_locks_md(sections, locks, active),
    )


def _locked_zones_by_others(locks, session_id, sections=None):
    """Returns [(zone_path, section_header, other_session_id, since), ...]
    for each `Zone:` of an ACTIVE batch (>=1 task locked) by a
    session != session_id — the list the hardened gate must block. A start of
    this session that is being undone does not block its edits.
    Without `sections`, reads them, only if another session holds a task."""
    out = []
    sessions = locks.get("sessions", {})
    own = (session_id, f"{session_id}{UNDO_OWNER}")
    held = {slug: sid for slug, sid in _slug_session_map(locks).items() if sid not in own}
    if not held:
        return out
    for section in _sections_for(held) if sections is None else sections:
        others = sorted(_section_lock_sessions(section, locks, held))
        if not others:
            continue
        other = others[0]
        since = sessions.get(other, {}).get("since", "?")
        for zp in section["zone_paths"]:
            out.append((zp, section["header"], other, since))
    return out


def _repo_relative_path(path, locks=None, cwd=None):
    """Normalizes `path` (absolute or relative, Windows or POSIX separators) into a
    POSIX path relative to the logical repo, for comparison with the `Zone:`
    entries of CLAUDE_BATCH.md (always expressed relative to the repo root).
    `Edit`/`Write`/`MultiEdit` always provide an ABSOLUTE `file_path`:
    without this normalization a direct comparison with a relative Zone:
    never matches (bug found in the worktree-batch-isolation code review).
    A relative path is read from `cwd`, the folder of the command (default: ROOT).
    A path under the worktree of a known batch (crew_lock.json) is brought back
    to the same logical relative path as under ROOT, since a `git worktree`
    mirrors the structure of the main repo. Any other path stays absolute, so
    it matches no zone. Fail-open if resolution fails."""
    try:
        rp = pathlib.Path(cwd or ROOT, str(path)).resolve()
    except Exception:
        return str(path).replace("\\", "/")
    for base in ((ROOT,) if ROOT == MAIN_ROOT else (ROOT, MAIN_ROOT)):
        try:
            return rp.relative_to(base.resolve()).as_posix()
        except Exception:
            pass
    locks = locks if locks is not None else load_locks()
    for info in locks.get("sessions", {}).values():
        wt = info.get("worktree")
        if not wt:
            continue
        try:
            wt_root = (MAIN_ROOT / wt).resolve()
            return rp.relative_to(wt_root).as_posix()
        except Exception:
            continue
    return rp.as_posix()


def _path_matches_zone(norm, zdir):
    """Does `norm` (POSIX relative path, see _repo_relative_path) fall under
    the zone `zdir` (a member already expanded by _expand_brace_glob)? Handles the
    simple prefix case (`crew/`) AND the `*` glob case (e.g. `.claude/skills/
    crew-*`, used as is by this repo in CLAUDE_BATCH.md) via fnmatch
    — best-effort, not a full glob engine."""
    zdir = zdir.rstrip("/")
    if any(ch in zdir for ch in "*?["):
        return fnmatch.fnmatchcase(norm, zdir) or fnmatch.fnmatchcase(norm, zdir + "/*")
    return norm == zdir or norm.startswith(zdir + "/")


def _path_locked_by_other(path, zones, locks=None, cwd=None):
    """Does `path` (raw path, absolute or relative to `cwd`, Windows or POSIX) fall
    under one of the `zones` (output of _locked_zones_by_others)?
    Returns (header, other_session, since) if so, otherwise None."""
    norm = _repo_relative_path(path, locks, cwd)
    for zp, header, other, since in zones:
        for expanded in _expand_brace_glob(zp):
            if _path_matches_zone(norm, expanded):
                return header, other, since
    return None


def _gate_check_path(path, zones, locks, cwd=None):
    """Blocks (exit 2) if `path` falls under one of the `zones` locked
    by ANOTHER session (output of _locked_zones_by_others). Fail-open (returns silently) if no active
    zone is locked by someone else, or if the path crosses none of them —
    consistent with the 'never break the turn on ambiguity' contract of the
    rest of the hook (Layer 2 = safety net, not the only defense)."""
    hit = _path_locked_by_other(path, zones, locks, cwd) if path else None
    if not hit:
        return
    header, other, since = hit
    sys.stderr.write(
        f"[worktree-gate] `{path}` is under the Zone: of batch \"{header}\", already "
        f"locked by another session (since {since}). Potential collision — "
        "work from the worktree of your own batch (see /crew-start), or wait for "
        "the other session to finish.\n"
    )
    sys.exit(2)


def _rough_changed_paths(command):
    """Replaces crewlib/shellwrites.py when it is missing, with the scan of 1.9.0: every word after `rm`, `mv` or `cp`
    that looks like a path, and the targets of `>`. It knows neither `cd` nor quoted text, so it may block too much:
    a path is given from the project root, without its leading `../`."""
    words = _tokenize_command(command)
    first = next((i for i, w in enumerate(words) if w.rsplit("/", 1)[-1] in ("rm", "mv", "cp")), len(words))
    paths = [w for w in words[first + 1:] if not w.startswith("-") and ("/" in w or "." in w)]
    paths += [t.replace("\\", "/") for t in re.findall(r">>?\s*([^\s|&;><]+)", command)]
    return dict.fromkeys(re.sub(r"^(?:\.\.?/+)+", "", p) for p in paths)  # each one once: checking a path reads the disk


def gate_pretooluse(payload):
    """PreToolUse hook (matcher Bash|Edit|Write|MultiEdit): Layer 2 of the
    worktree-batch-isolation design (see docs/superpowers/specs/2026-08-22-worktree-
    batch-isolation-design.md) — safety net for anything that bypasses
    the physical worktree isolation (Layer 1, handled by /crew-start).

    - `Edit`/`Write`/`MultiEdit`: blocks before writing if `tool_input.file_path`
      falls under a `Zone:` locked by ANOTHER session (`_gate_check_path`).
    - `Bash`:
        1. resume marker `crew-resume:<slug>` (Case A of `/crew-start`,
           see `_claim_resume_lock`), then the checks below on the rest;
        2. `git mv` TODO->CURRENT_TASKS: blocks if the task is not categorized
           in any batch, or if a neighbour in its batch is already
           locked by ANOTHER session (same rule as
           check_batch_collisions at Stop), and locks it;
        3. best-effort generic scan (crewlib/shellwrites.py, or
           `_rough_changed_paths` without it) against the
           same locked zones, for `rm`/`mv`/`cp`/redirection.

    Preventive rather than retroactive: unlike the Stop check (which
    fires after the turn's edits have already happened), this one prevents
    the action from running. Blocks via exit(2) + stderr (standard hook
    protocol). The `crew-resume:` AND `git mv` TODO->CURRENT_TASKS paths
    both write to `crew_lock.json` (under mutex, see `_claim_resume_lock`/
    `_claim_git_mv_lock`) — needed for the `git mv` because from a batch
    worktree the Stop hook (ROOT-anchored) never sees that move (see task
    fix-worktree-gitmv-lock-registration-gap), then, once the claim is made, to
    the event log (`_record_events`); only the generic scan
    (`rm`/`mv`/`cp`/redirection) stays read-only."""
    tool_name = payload.get("tool_name")
    tool_input = payload.get("tool_input") or {}
    session_id = payload.get("session_id")

    if tool_name in ("Edit", "Write", "MultiEdit"):
        locks = load_locks()
        _gate_check_path(tool_input.get("file_path"), _locked_zones_by_others(locks, session_id), locks)
        return

    if tool_name != "Bash":
        return

    command = str(tool_input.get("command") or "")

    resume_slug = _extract_resume_claim(command)
    if resume_slug is not None:
        _claim_resume_lock(resume_slug, session_id)  # and the rest of the command is still checked

    locks = load_locks()
    slug, folder = _extract_git_mv_task(command)
    if slug:
        sections = _sections_for([slug, *_slug_session_map(locks)])  # those held: a neighbour may be listed only there
        section = find_section_for(slug, sections)
        if section is None:
            sys.stderr.write(
                f"[batch] `{slug}` is not categorized in any batch of CLAUDE_BATCH.md. "
                "Add it to a batch (with its Zone :) before starting it — see " + lifecycle_doc_rel() + " § Batching, "
                "or dispatch the manager persona (/crew-start), which does it for you.\n"
            )
            sys.exit(2)
        # A move that is run counts even without its file, which the same command may create. Without crewlib it may
        # only be quoted: the file is then the only sign.
        if _crewlib("shellwrites") or _task_is_in(slug, section, folder):
            reason = check_batch_collisions({slug}, sections, locks, session_id)
            if reason:
                sys.stderr.write(reason + "\n")
                sys.exit(2)
            if session_id:
                _claim_git_mv_lock(slug, session_id, sections)
                event = "resume" if folder == "PAUSED" else "start"
                _record_events(lambda: [(event, slug, session_id, _batch_key(section["header"]))])

    zones = _locked_zones_by_others(locks, session_id)
    if not zones:
        return
    scan = _crewlib("shellwrites")
    if scan:
        paths, cwd = scan.changed_paths(command), payload.get("cwd")
    else:
        paths, cwd = _rough_changed_paths(command), None  # None: the project root
    for p in paths:
        _gate_check_path(p, zones, locks, cwd)


def _task_slugs(*dirs):
    """Task slugs (.md excluding INDEX/README/_*) present in `dirs`."""
    return {f.name for d in dirs if d.exists() for f in d.glob("*.md")
            if f.name not in ("INDEX.md", "README.md") and not f.name.startswith("_")}


def active_task_slugs():
    """Slugs (.md files) currently in crew/TODO/, crew/CURRENT_TASKS/ or
    crew/PAUSED/ (a paused task stays blocked, not abandoned: it
    keeps its file zone for the batch anti-collision)."""
    return _task_slugs(DIRS["TODO"], DIRS["CURRENT_TASKS"], DIRS["PAUSED"])


def in_progress_task_slugs(locks, now_dt=None):
    """'Active batch' of CLAUDE.md: slugs in CURRENT_TASKS/ + PAUSED/, plus
    those held by a non-expired session (tasks started in a worktree,
    still in TODO/ here). No TODO alone, unlike active_task_slugs()."""
    slugs = _task_slugs(DIRS["CURRENT_TASKS"], DIRS["PAUSED"])
    now_dt = now_dt or datetime.datetime.now()
    for info in locks.get("sessions", {}).values():
        if not _session_expired(info, now_dt):
            slugs |= set(info.get("tasks", []) or [])
    return slugs


def purge_closed_task_locks(locks):
    """Removes from the locks the tasks closed outside the main checkout: a
    task started then closed in a worktree was never seen in
    CURRENT_TASKS/ here, so it never enters `finished` and its lock
    survived (ghost session). Alive = present in TODO/CURRENT_TASKS
    (/PAUSED) of the main checkout OR of the session's worktree. A session
    with no remaining task is removed. No-op outside the main checkout (`.git`
    file): the crew state seen from a worktree may be stale.
    Returns the sorted list of purged slugs."""
    if not (ROOT / ".git").is_dir():
        return []
    rel_dirs = [DIRS[k].relative_to(ROOT) for k in ("TODO", "CURRENT_TASKS", "PAUSED")]
    main_live = active_task_slugs()
    purged = set()
    sessions = locks.get("sessions", {})
    for sid, info in list(sessions.items()):
        live = set(main_live)
        if info.get("worktree"):
            wt = MAIN_ROOT / info["worktree"]
            for rel in rel_dirs:
                if (wt / rel).exists():
                    live |= {f.name for f in (wt / rel).glob("*.md")}
        dead = [t for t in info.get("tasks", []) if t not in live]
        if dead:
            purged.update(dead)
            info["tasks"] = [t for t in info["tasks"] if t in live]
            if not info["tasks"]:
                del sessions[sid]
    return sorted(purged)


def _expand_brace_glob(path):
    """Expands every `{a,b,c}` segment of a path into concrete paths
    (cartesian product of the members). Without a brace-glob, returns [path] unchanged."""
    m = re.search(r"\{([^{}]+)\}", path)
    if not m:
        return [path]
    expanded = [path[:m.start()] + member + path[m.end():] for member in m.group(1).split(",")]
    return [p for e in expanded for p in _expand_brace_glob(e)]


def _path_overlaps(a, b):
    """Two paths overlap if one is a prefix (per segment) of the other,
    after expanding the brace-globs (`{a,b,c}/`) on each side into concrete paths."""
    for pa in _expand_brace_glob(a):
        sa = pa.rstrip("/").split("/")
        for pb in _expand_brace_glob(b):
            sb = pb.rstrip("/").split("/")
            n = min(len(sa), len(sb))
            if sa[:n] == sb[:n]:
                return True
    return False


def _section_lock_sessions(section, locks, slug_sessions=None):
    """Sessions currently holding a live lock on at least one task of the
    section (derived from sessions[*].tasks via _slug_session_map, fed by
    the `for f in started` loop of main()). Optional `slug_sessions`: a
    caller looping over several sections (check_zone_overlaps,
    _locked_zones_by_others) computes it once and passes it here rather
    than rebuilding the full map for every section."""
    slug_sessions = slug_sessions if slug_sessions is not None else _slug_session_map(locks)
    return {slug_sessions[s] for s in section["slugs"] if s in slug_sessions}


def check_zone_overlaps(sections, active, locks, session_id=None, observer=False):
    """Detects `Zone :` overlaps between two ACTIVE batches (>=1 slug
    of `active` — the caller passes in_progress_task_slugs()). Becomes blocking
    (`blocking` list) only when the two colliding batches are
    locked by different session_ids AND the current session
    (`session_id`) is one of the two (or `observer=True`: dashboard view,
    any cross-session conflict is reported as blocking): a 3rd session foreign to the
    collision can do nothing about it, blocking it loops Stop->reinvoke. Same rules
    as check_batch_collisions, so as NOT to block a solo session that
    works sequentially on two batches with neighbouring zones (neither
    is then locked by ANOTHER session).
    Otherwise stays a non-blocking warning: automated safeguard
    complementing the manager's manual check before starting."""
    warnings = []
    blocking = []
    slug_sessions = _slug_session_map(locks)
    active_sections = [s for s in sections if s["slugs"] & active and s["zone_paths"]]
    for i, sec_a in enumerate(active_sections):
        sessions_a = _section_lock_sessions(sec_a, locks, slug_sessions)
        for sec_b in active_sections[i + 1:]:
            sessions_b = _section_lock_sessions(sec_b, locks, slug_sessions)
            cross_session = bool(sessions_a) and bool(sessions_b) and sessions_a != sessions_b
            involved = observer or session_id in sessions_a or session_id in sessions_b
            for pa in sec_a["zone_paths"]:
                for pb in sec_b["zone_paths"]:
                    if not _path_overlaps(pa, pb):
                        continue
                    base = (f"[zone] Overlap detected between active batches \"{sec_a['header']}\" "
                            f"and \"{sec_b['header']}\": `{pa}` vs `{pb}`.")
                    if cross_session and involved:
                        blocking.append(base + " Locked by different sessions — "
                                         "wait for one to finish before continuing the other.")
                    else:
                        warnings.append(base + " Check CLAUDE_BATCH.md before starting a "
                                         "task of either one (risk of file collision).")
    return warnings, blocking


CONTEXT_BUDGET_TOKENS = 150_000
CONTEXT_REPEAT_STEP = 50_000


def _iter_lines_reverse(path, chunk_size=65536):
    """Yields the lines of a text file starting from the end, without
    loading it entirely into memory. The transcript grows every turn;
    what we look for (the last assistant message) is almost always very
    close to the end, so reading from the end keeps the cost proportional to the
    distance to that message, not to the total size of the transcript."""
    with path.open("rb") as fh:
        fh.seek(0, os.SEEK_END)
        pos = fh.tell()
        carry = b""
        while pos > 0:
            read_size = min(chunk_size, pos)
            pos -= read_size
            fh.seek(pos)
            chunk = fh.read(read_size) + carry
            lines = chunk.split(b"\n")
            carry = lines[0]
            for line in reversed(lines[1:]):
                yield line
        if carry:
            yield carry


def _transcript_entries(path):
    """Entries of the main conversation, newest first; unreadable lines are skipped."""
    for raw_line in _iter_lines_reverse(path):
        try:
            entry = json.loads(raw_line)
        except ValueError:
            continue
        if isinstance(entry, dict) and not entry.get("isSidechain"):
            yield entry


def _message(entry):
    return entry["message"] if isinstance(entry.get("message"), dict) else {}


def _is_prompt(entry):
    """Written by the user, not a tool result nor a text added by Claude Code."""
    content = _message(entry).get("content")
    return not entry.get("isMeta") and (isinstance(content, str) or any(
        isinstance(b, dict) and b.get("type") != "tool_result" for b in content or ()))


def _cold_cache(entries, usage):
    """(longest pause, cache lifetime) in minutes when the prompt cache expired during the last turn or just before it,
    else None. `entries`: what precedes the answer that has this `usage`, newest first. A pause goes from an answer to the
    next request, so that a long answer is not one. The lifetime is 1 h as soon as one request wrote for 1 h: Claude
    Code also writes small 5 min blocks then."""
    pauses, written, asked, prompted = [], [usage], None, False
    for entry in entries:
        role, message = entry.get("type"), _message(entry)
        if role not in ("user", "assistant") or not entry.get("timestamp"):
            continue
        at = datetime.datetime.fromisoformat(entry["timestamp"])
        if role == "user":
            asked = asked or at
            prompted = prompted or _is_prompt(entry)
        elif message.get("usage"):
            written.append(message["usage"])
            if asked:
                pauses.append((asked - at).total_seconds() / 60)
            if prompted:
                break
            asked = None
    split = [u.get("cache_creation") or {} for u in written]
    short = any(c.get("ephemeral_5m_input_tokens") for c in split) and not any(c.get("ephemeral_1h_input_tokens") for c in split)
    ttl, longest = 5 if short else 60, max(pauses, default=0)
    return (int(longest), ttl) if longest > ttl else None


def _checkpoint_command(names):
    """Command that saves a checkpoint, as it must be typed: the plugin's engine needs to be told the project."""
    engine = pathlib.Path(__file__).resolve().with_name("crew_tools.py")
    if engine.is_relative_to(ROOT):
        run = f"python {engine.relative_to(ROOT).as_posix()}"
    else:
        run = f'CLAUDE_PROJECT_DIR="{ROOT.as_posix()}" python "{engine.as_posix()}"'
    return f"{run} checkpoint save {names[0] if len(names) == 1 else '<task>'} --notes -"


def _open_actions(slug, info):
    """Unticked actions of a task, None if it lists none. `info`: lock entry of the session. The copy of its worktree first: when
    tasks are tracked, only that one is up to date."""
    text = next(filter(None, (_read_task(d / slug) for d in _session_folders(info, "CURRENT_TASKS"))), "")
    marks = _CHECKBOX_RE.findall(text)
    return marks.count(" ") if marks else None


def _context_advice(session_id):
    """What to do above the threshold: go on if the task is nearly over, else checkpoint and restart."""
    doc = f"(see {lifecycle_doc_rel()} § Context efficiency)"
    slugs = _checkpoint_tasks(session_id)
    if not slugs:
        return f"/clear or a new session recommended before continuing {doc}."
    names = [s.removesuffix(".md") for s in slugs]
    info = load_locks()["sessions"].get(session_id) or {}
    counts = [_open_actions(s, info) for s in slugs]
    left = None if None in counts else sum(counts)
    about = "" if left is None else f"{left} action{'' if left == 1 else 's'} left on {', '.join(names)}: "
    if left is not None and left <= 1:
        return f"{about}finish here, then /crew-close-task."
    each = "" if len(names) == 1 else f" for each of {', '.join(names)}"
    return (f"{about}ask Claude to run `{_checkpoint_command(names)}`{each} (JSON on stdin: decisions, "
            f"failed_approaches, next_action), "
            f"then /clear and /crew-start {doc}.")


def check_context_budget(payload, state=None):
    """Warns (non-blocking) when the main session's context
    exceeds ~150k tokens, whatever the window size (see
    the lifecycle doc § Context efficiency / Session reset). No dedicated token-counting API
    is exposed to Claude Code hooks: approximated via the last
    assistant message of the transcript (`transcript_path` of the Stop payload) —
    usage.input_tokens + cache_read_input_tokens + cache_creation_input_tokens,
    a reasonable proxy since every turn sends the full history as
    input. Single threshold (200k or 1M window: quality degrades before the
    limit). `state` ({session_id -> total at the last
    warning}, mutated in place) limits repetition to a step of
    CONTEXT_REPEAT_STEP tokens; going back under the threshold (/clear, compaction)
    -> entry purged, warns again at the next crossing. state=None ->
    no memory (a warning on every call above the threshold).
    Best-effort: any error (missing transcript, unexpected format)
    -> no warning, or one without the detail that failed."""
    transcript_path = payload.get("transcript_path")
    if not transcript_path:
        return []
    path = pathlib.Path(transcript_path)
    if not path.exists():
        return []
    entries = _transcript_entries(path)
    try:
        last_usage = next((m["usage"] for m in map(_message, entries) if m.get("role") == "assistant" and m.get("usage")), None)
    except Exception:
        return []
    if not last_usage:
        return []
    total = (
        (last_usage.get("input_tokens") or 0)
        + (last_usage.get("cache_read_input_tokens") or 0)
        + (last_usage.get("cache_creation_input_tokens") or 0)
    )
    sid = str(payload.get("session_id"))
    if total <= CONTEXT_BUDGET_TOKENS:
        if state is not None:
            state.pop(sid, None)
        return []
    if state is not None:
        last = state.get(sid)
        if isinstance(last, int) and total < last + CONTEXT_REPEAT_STEP:
            return []
        state[sid] = total
    parts = [f"[context] ~{total:,} estimated context tokens (threshold {CONTEXT_BUDGET_TOKENS:,})."]
    cold = _safe(lambda: _cold_cache(entries, last_usage), None)
    if cold:
        pause = f"{cold[0]} min" if cold[0] < 120 else f"{cold[0] // 60} h"
        parts.append(f"The cache probably expired after a {pause} pause (it lasts {cold[1]} min): the whole context was paid again.")
    parts.append(_safe(lambda: _context_advice(payload.get("session_id")), "/clear or a new session recommended."))
    return [" ".join(parts)]


def regen_batch_locks_md(sections, locks, active):
    """Regenerates crew/CLAUDE_CONTEXT/BATCH_LOCKS.md: one entry per batch
    section having at least one task currently in TODO/, CURRENT_TASKS/ or
    PAUSED/. `worktree` column shown when the session entry carries one.
    No-op outside the main checkout: a worktree's view may be stale."""
    if ROOT != MAIN_ROOT:
        return
    lines = ["# Batch locks (real time)\n\n",
              "> Regenerated automatically by `crew/crew_hook.py` every turn. "
              "Do not edit by hand.\n\n"]
    slug_sessions = _slug_session_map(locks)
    sessions = locks.get("sessions", {})
    any_section = False
    for section in sections:
        relevant = sorted(section["slugs"] & active)
        if not relevant:
            continue
        any_section = True
        lines.append(f"## {section['header']}\n\n")
        for slug in relevant:
            sid = slug_sessions.get(slug)
            if sid:
                info = sessions.get(sid, {})
                try:
                    since_fmt = datetime.datetime.fromisoformat(info.get("since", "")).strftime("%H:%M")
                except Exception:
                    since_fmt = info.get("since", "?")
                worktree = info.get("worktree")
                suffix = f", worktree `{worktree}`" if worktree else ""
                lines.append(f"- 🔒 `{slug}` — locked (session `{sid}`, since {since_fmt}{suffix})\n")
            else:
                lines.append(f"- 🔓 `{slug}` — free\n")
        lines.append("\n")
    if not any_section:
        lines.append("_No active batch with a task in TODO/CURRENT_TASKS/PAUSED for now._\n")
    BATCH_LOCKS_MD.write_text("".join(lines), encoding="utf-8")


def _git_tracked(rel, cwd=None):
    r = subprocess.run(["git", "ls-files", "--error-unmatch", "--", rel],
                        cwd=str(cwd or ROOT), capture_output=True, text=True, stdin=subprocess.DEVNULL)
    return r.returncode == 0


def _git_ignored(rel):
    r = subprocess.run(["git", "check-ignore", "-q", "--", rel], cwd=str(ROOT),
                       stdin=subprocess.DEVNULL, capture_output=True)
    return r.returncode == 0


def _closure_commit_scope(slug):
    """crew/ paths (relative to ROOT, POSIX) to include in the automatic
    closure commit for `slug` (without the `.md` extension): the CURRENT_TASKS file
    that disappeared, HISTORY.md, the extracted tests (IA/DEV, if they exist), and
    all INDEX.md + CLAUDE_BATCH.md + BATCH_LOCKS.md + CHANGELOG_TACHES.md
    regenerated by the hook in the same pass. Only returns paths that
    `git add` will actually accept:
    - already tracked by git -> always included (covers a deletion
      to stage, even if the file no longer exists on disk);
    - never tracked but absent -> excluded (a `git add` on it would fail with
      'did not match any files');
    - never tracked, present on disk, but gitignored (e.g.
      `crew/CLAUDE_CONTEXT/BATCH_LOCKS.md`, regenerated every turn but
      never meant to be committed — an explicit `git add` on it is
      refused by git) -> excluded."""
    candidates = [
        DIRS["CURRENT_TASKS"] / f"{slug}.md",
        history_file(),
        history_archive_file(),
        DIRS["TESTS/IA"] / f"{slug}.md",
        DIRS["TESTS/DEV"] / f"{slug}.md",
        BATCH_FILE,
        changelog_file(),
        BATCH_LOCKS_MD,
    ]
    for d in DIRS.values():
        candidates.append(d / "INDEX.md")
    paths = []
    for p in candidates:
        rel = str(p.relative_to(ROOT)).replace("\\", "/")
        if _git_tracked(rel):
            paths.append(rel)
            continue
        if not p.exists():
            continue
        if _git_ignored(rel):
            continue
        paths.append(rel)
    return sorted(set(paths))


def _ending_events(held, ended, still_open, closed_slugs):
    """Events of the tasks that stopped being worked on. `held`: {session: lock entry} before this turn's
    purges; `ended`: {slug: session to blame if nobody held it}; `still_open`: those known not to be closed.
    Without a history entry, a task that is gone (renamed, deleted) was not closed either: `pause`."""
    history = _history_slugs() if ended.keys() - still_open else set()
    rows = []
    for slug, fallback in ended.items():
        owners = {sid: info for sid, info in held.items() if slug in (info.get("tasks") or [])}
        for sid, info in (owners or {fallback: {}}).items():
            closed = slug not in still_open and (
                slug[:-3] in closed_slugs or slug in history
                or bool(info.get("worktree"))
                and slug in _history_slugs(MAIN_ROOT / info["worktree"] / "crew" / "CLAUDE_CONTEXT"))
            rows.append(("close" if closed else "pause", slug, sid, info.get("batch")))
    return rows


def _ended_in_worktree(info):
    """(paused, closed) tasks of a lock entry, as its worktree shows them. A tracked task moves there only:
    until the batch is merged, the main checkout still shows it where it was."""
    crew = MAIN_ROOT / (info.get("worktree") or "") / "crew"
    if not info.get("worktree") or not crew.is_dir():
        return [], []
    tasks = info.get("tasks") or []
    paused = [t for t in tasks if (crew / "PAUSED" / t).is_file()]
    left = set(tasks) - _task_slugs(crew / "TODO", crew / "CURRENT_TASKS", crew / "PAUSED")
    closed = left & _history_slugs(crew / "CLAUDE_CONTEXT") if left else set()
    if closed:  # untracked task still in progress here: an entry known here too is an older closure
        closed -= _task_slugs(DIRS["CURRENT_TASKS"], DIRS["PAUSED"]) & _history_slugs()
    return paused, sorted(closed)


def closed_slugs_with_history(finished):
    """Slugs (no `.md`, sorted) of `finished` that have a matching entry in the
    uncommitted diff of HISTORY.md — not just "the file changed somewhere": if 2
    tasks finish the same turn and only one has a real entry, the other is not
    returned. A history that Git does not follow has no diff: its headings are read instead.
    Shared by the closure commit and `finalize_closure`."""
    histo_rel = history_file().relative_to(ROOT).as_posix()
    all_slugs = sorted(f.removesuffix(".md") for f in finished)
    if not _git_tracked(histo_rel):
        known = _history_slugs()
        return [s for s in all_slugs if f"{s}.md" in known]
    diff_text = (
        subprocess.run(["git", "diff", "--", histo_rel], cwd=str(ROOT),
                        capture_output=True, text=True, stdin=subprocess.DEVNULL).stdout
        + subprocess.run(["git", "diff", "--cached", "--", histo_rel], cwd=str(ROOT),
                          capture_output=True, text=True, stdin=subprocess.DEVNULL).stdout
    )
    # ADDED lines only (not headers/context/removed) and the slug as a whole
    # token: a short slug (`fix`, `md`) must not match another task's entry.
    added = "\n".join(l[1:] for l in diff_text.splitlines()
                      if l.startswith("+") and not l.startswith("+++"))
    return [s for s in all_slugs
            if re.search(r"(?<![\w.-])" + re.escape(s) + r"(?![\w-])", added)]


def strike_batch_lines(text, slugs):
    """Strikes the list line of each slug in CLAUDE_BATCH.md text, in the exact
    `~~`slug.md`~~` form `prune_closed_batches` expects (never deletes the
    line). Idempotent: an already struck line no longer matches."""
    for slug in slugs:
        text = re.sub(
            "(" + _TASK_LINE_HEAD + ")(" + _TASK_REF_DIR + re.escape(slug) + r"\.md`)",
            r"\1~~\2~~", text, flags=re.MULTILINE)
    return text


def finalize_closure(finished):
    """Deterministic closure bookkeeping, replacing the model steps 5/5bis of
    /crew-close-task: for each finished slug WITH a HISTORY entry, strike its
    line in CLAUDE_BATCH.md and (opt-in `remote_claims : true`) release the
    remote claim with `--done`. Never raises (same contract as the hook).
    Must run before `prune_closed_batches`/`auto_commit_closure`. Returns the
    slugs handled."""
    if not finished:
        return []
    try:
        slugs = closed_slugs_with_history(finished)
    except Exception as e:
        sys.stderr.write(f"[finalize-closure] skipped (non-blocking): {e}\n")
        return []
    if not slugs:
        return []
    try:
        if BATCH_FILE.exists():
            text = BATCH_FILE.read_text(encoding="utf-8")
            new = strike_batch_lines(text, slugs)
            if new != text:
                BATCH_FILE.write_text(new, encoding="utf-8")
    except Exception as e:
        sys.stderr.write(f"[finalize-closure] batch strike failed (non-blocking): {e}\n")
    try:
        if claims_enabled():
            for slug in slugs:
                r = claims_release(slug + ".md", done=True)
                if isinstance(r, dict) and r.get("ok") is False:
                    sys.stderr.write(f"[finalize-closure] claim of {slug} not released "
                                     f"(non-blocking): {r.get('reason') or r.get('error') or r}\n")
    except Exception as e:
        sys.stderr.write(f"[finalize-closure] claim release failed (non-blocking): {e}\n")
    return slugs


def auto_commit_closure(finished, now_dt, slugs=None):
    """LOCAL-ONLY git commit (never a push) scoped to crew/, triggered
    per slug actually closed: a slug of `finished` (gone from
    CURRENT_TASKS/ this turn) is only kept if it has a matching entry
    in the (uncommitted) diff of HISTORY.md — not just "the file
    changed somewhere" (covers the case where 2 tasks finish the same turn
    but only one has a real entry, and the case where `finished` is non-empty
    without any real history entry, e.g. manual deletion of the file).
    Idempotent by construction: nothing NEW on the computed scope ->
    no commit (checked via `git diff --cached` restricted to the scope, not
    the whole index). Commit SCOPED to the
    pathspec (`git commit -- <paths>`) rather than a bare `git commit`: never
    touches a user change already staged elsewhere in the
    repo at hook time, even if `git add` left it in the index before
    this commit — this is exactly the incident (ProjetA) this task
    fixes. Never breaks the turn: any error (git missing, rejecting
    pre-commit hook, etc.) is logged on stderr and swallowed, never
    raised — same contract as the rest of the hook."""
    if not finished:
        return
    paths = []
    try:
        if slugs is None:
            slugs = closed_slugs_with_history(finished)
        if not slugs:
            return  # no finished slug has a matching entry in HISTORY.md
        if not _git_tracked(history_file().relative_to(ROOT).as_posix()):
            return  # the project keeps its tracking data out of Git
        paths = sorted({p for slug in slugs for p in _closure_commit_scope(slug)})
        if not paths:
            return
        subprocess.run(["git", "add", "--"] + paths, cwd=str(ROOT), check=True,
                        capture_output=True, text=True, stdin=subprocess.DEVNULL)
        if subprocess.run(["git", "diff", "--cached", "--quiet", "--"] + paths,
                           cwd=str(ROOT), stdin=subprocess.DEVNULL, capture_output=True).returncode == 0:
            return  # nothing really new on THIS scope -> already committed (idempotence)
        msg = "chore(crew): close task " + ", ".join(slugs)
        subprocess.run(["git", "commit", "-m", msg, "--"] + paths, cwd=str(ROOT),
                        check=True, capture_output=True, text=True, stdin=subprocess.DEVNULL)
    except Exception as e:
        sys.stderr.write(f"[auto-commit] closure commit not made (non-blocking): {e}\n")
        # Best-effort: if `git add` partially succeeded before the failure
        # (e.g. an invalid path of the scope further down the list), do not
        # leave those paths staged for the user — unstage only
        # OUR scope, never the rest of the index (same guarantees as the
        # commit itself).
        if paths:
            try:
                subprocess.run(["git", "reset", "--"] + paths, cwd=str(ROOT), capture_output=True, stdin=subprocess.DEVNULL)
            except Exception:
                pass


DIGEST_CAP = 2000
DIGEST_LINE_MAX = 160
_CHECKBOX_RE = re.compile(r"^[ \t]*[-*]\s*\[( |x|X)\]", re.MULTILINE)


def build_session_digest(current, paused, batches, other_locks, warnings, history, cap=DIGEST_CAP, remote=(), checkpoint=None):
    """Crew digest <= `cap` characters (pure function). Fixed order: CURRENT_TASKS,
    PAUSED, active batches, locks of other sessions, warnings, HISTORIQUE. When
    a line no longer fits, everything else is replaced by "… (+N)": the
    leading sections are therefore never sacrificed in favour of the following ones.
    `checkpoint`: line about the session's task, shown first."""
    items = [
        "[%s] %s — %s (%d/%d)" % (tag, slug, title, done, total)
        for tag, rows in (("in progress", current), ("paused", paused))
        for slug, title, done, total in rows
    ]
    if checkpoint:
        items.insert(0, "[checkpoint] %s" % checkpoint)
    items += ["[active batch] %s — Zone : %s" % (header, zone) for header, zone in batches]
    items += ["[lock] %s" % lock for lock in other_locks]
    items += ["[remote] %s" % r for r in remote]
    items += list(warnings)
    items += ["[history] %s" % t for t in history]
    if not items:
        return "crew: no task in progress or paused."
    items = [i if len(i) <= DIGEST_LINE_MAX else i[:DIGEST_LINE_MAX - 1] + "…" for i in items]
    lines = ["Crew digest (derived view — check the file before writing):"] + items
    dropped = 0
    while len("\n".join(lines)) > cap and len(lines) > 1:
        lines.pop()
        dropped += 1
    if dropped:
        # the marker replaces at least the last kept line if it does not fit
        while len("\n".join(lines + ["… (+%d)" % dropped])) > cap and len(lines) > 1:
            lines.pop()
            dropped += 1
        lines.append("… (+%d)" % dropped)
    return "\n".join(lines)[:cap]


def _digest_task_rows(d):
    """(file, title, checked boxes, total boxes) per task, in a single read."""
    rows = []
    for f in sorted(d.glob("*.md")) if d.exists() else []:
        if f.name in ("INDEX.md", "README.md") or f.name.startswith("_"):
            continue
        text = f.read_text(encoding="utf-8")
        title = next((l[2:].strip() for l in text.splitlines() if l.startswith("# ")), f.stem)
        marks = _CHECKBOX_RE.findall(text)
        rows.append((f.name, title, sum(1 for m in marks if m != " "), len(marks)))
    return rows


def _safe(fn, default):
    """An unreadable source must not kill the whole digest: fall back to `default`."""
    try:
        return fn()
    except Exception:
        return default


def _digest_batches(active):
    return [
        (_batch_key(sec["header"]), ", ".join(sorted(sec["zone_paths"])) or "?")
        for sec in load_sections() if sec["slugs"] & active
    ]


def _digest_locks(session_id):
    now_dt = datetime.datetime.now()
    out = []
    for sid, info in sorted(load_locks().get("sessions", {}).items()):
        if sid == session_id or _session_expired(info, now_dt):
            continue
        tasks = info.get("tasks")
        out.append("%s: %s" % (str(sid)[:8], ", ".join(tasks) if isinstance(tasks, list) else "?"))
    return out


def _digest_history(n=3):
    # HISTORY.md is sorted from most recent to oldest: stop at the n-th title.
    titles = []
    with open(history_file(), encoding="utf-8") as fh:
        for line in fh:
            if line.startswith("## "):
                titles.append(line[3:].strip())
                if len(titles) == n:
                    break
    return titles


def _digest_remote_claims():
    """One line per open task published by a dev (local ref, NO network),
    excluding tasks already present in crew/ here. The texts have already been reduced to
    one line by `_claims_clean`."""
    if not claims_enabled():
        return []
    local = active_task_slugs()
    rows = [(s, e) for s, e in sorted(_claims_expire(_claims_local()[1], _claims_now()).items()) if s not in local]
    if not rows:
        return []                                   # common case: no identity git spawn
    me = _claims_identity()
    return ["%s — %s (%s)" % (s, (e.get("title") or "?")[:80],
                              "me" if e.get("owner") == me else (e.get("owner") or e.get("author") or "?")[:40])
            for s, e in rows]


def _newest_checkpoint(slugs):
    """File of the last checkpoint saved for one of these tasks (crewlib/checkpoint.py), None if there is none.
    `crewlib` is not needed to find out: most sessions have no checkpoint."""
    folder = MAIN_ROOT / "crew" / ".local" / "checkpoints"
    paths = [p for p in (folder / f"{s.removesuffix('.md')}.json" for s in slugs) if p.is_file()]
    return max(paths, key=lambda p: p.stat().st_mtime, default=None)


def _show_checkpoint(path):
    """Content and freshness of a checkpoint, None if they could not be read in time."""
    return _within(CHECKPOINT_WAIT_SEC, lambda: _crewlib("checkpoint").show(path.stem))


def _repeats_next_action(path):
    """The next action comes from the previous checkpoint: a save without notes copies them, however old."""
    notes = [entry["notes"].get("next_action") for entry in json.loads(path.read_text(encoding="utf-8"))["checkpoints"][:2]]
    return len(notes) == 2 and notes[0] == notes[1]


def _digest_checkpoint(session_id):
    """Line of the digest for the last checkpoint of the session's task, None without a readable one."""
    path = _newest_checkpoint(_candidate_tasks(session_id)[0])
    saved = _show_checkpoint(path) if path else None
    if not saved or not saved["ok"] or saved["freshness"] == "none":
        return None
    state, reason = saved["freshness"], saved.get("reason") or ""
    if state != "fresh":
        cause = reason if state in ("stale", "unknown") else f"{state}: {reason}"
        cause = cause if len(cause) <= 60 else cause[:59] + "…"
        state = f"{'not checked' if state == 'unknown' else 'stale'} ({cause})"
    line = f"{path.stem} — {saved['age']} old, {state}"
    noted = None if _repeats_next_action(path) else saved.get("next_action")
    following = next(iter(noted or saved.get("remaining") or ()), None)
    return line + (f" — next: {' '.join(following.split())}" if following else "")


def session_digest(session_id):
    """Reads crew/ (read-only: no write, no save_locks) and renders the
    digest; None if the project has no crew/ (nothing to inject)."""
    if not CREW.is_dir():
        return None
    current = _safe(lambda: _digest_task_rows(DIRS["CURRENT_TASKS"]), [])
    paused = _safe(lambda: _digest_task_rows(DIRS["PAUSED"]), [])
    active = {r[0] for r in current + paused}
    return build_session_digest(
        current, paused,
        _safe(lambda: _digest_batches(active), []),
        _safe(lambda: _digest_locks(session_id), []),
        _safe(check_batches, []),
        _safe(_digest_history, []),
        remote=_safe(_digest_remote_claims, []),
        checkpoint=_safe(lambda: _digest_checkpoint(session_id), None),
    )


SESSION_COLORS = ("🔴 red", "🟠 orange", "🟡 yellow", "🟢 green", "🔵 blue", "🟣 purple", "🟤 brown")


def session_color(session_id):
    """Stable dot + colour name for a session (sessionTitle fallback
    when no single task names it); tells sessions apart at a glance."""
    h = hashlib.sha1(str(session_id).encode("utf-8")).digest()
    return SESSION_COLORS[h[0] % len(SESSION_COLORS)]


def _session_folders(info, name):
    """`crew/<name>` in the worktree of a session (its lock entry), if it has one, then here."""
    worktree = info.get("worktree")
    return [*([MAIN_ROOT / worktree / "crew" / name] if worktree else []), DIRS[name]]


def _is_paused(slug, info):
    """The first checkout that has the task in progress or paused decides: when tasks are tracked, they may disagree."""
    for current, paused in zip(_session_folders(info, "CURRENT_TASKS"), _session_folders(info, "PAUSED")):
        if (current / slug).is_file():
            return False
        if (paused / slug).is_file():
            return True
    return False


def _candidate_tasks(session_id):
    """(slugs, held): the tasks this session holds a lock on, except the paused ones (a pause keeps the
    lock), otherwise those of CURRENT_TASKS that no other session holds. Read-only."""
    now_dt = datetime.datetime.now()
    sessions = load_locks().get("sessions", {})
    info = sessions.get(session_id, {})
    held = [n for n in info.get("tasks") or [] if isinstance(n, str) and not _is_paused(n, info)]
    if held:
        return held, True
    taken = {t for sid, info in sessions.items()
             if sid == session_id or not _session_expired(info, now_dt)  # here, its own ones are paused
             for t in info.get("tasks") or []}
    return [n for n in _task_names(DIRS["CURRENT_TASKS"]) if n not in taken], False


def _session_tasks(session_id):
    """Tasks this session works on: those it holds, otherwise the only free one (never a guess between several)."""
    slugs, held = _candidate_tasks(session_id)
    return slugs if held or len(slugs) == 1 else []


def _checkpoint_tasks(session_id):
    """Those of the session that `checkpoint save` accepts."""
    return [s for s in _session_tasks(session_id) if _claims_valid_slug(s)]


def precompact(session_id):
    """Before a compaction, whoever asked for it: plain text on stdout is added to the instructions of the
    summary (docs/v2/spikes/live-capabilities.md, § 3), then a checkpoint of the session's tasks is saved.
    Nothing without a task. Never blocks: a save that fails or lasts is abandoned."""
    slugs = _checkpoint_tasks(session_id) if CREW.is_dir() else []
    if not slugs:
        return
    names = ", ".join(s.removesuffix(".md") for s in slugs)
    print(f"For the crew task in progress ({names}), keep in the summary: the decisions made and why, "
          "the approaches that failed and why, and the exact next step.", flush=True)
    _within(CHECKPOINT_WAIT_SEC, lambda: [_safe(lambda: _crewlib("checkpoint").save(s.removesuffix(".md")), None) for s in slugs])


def session_title(session_id, payload):
    """Title (task slug) for the SessionStart `sessionTitle`; None if
    the session is already named, if the source is not startup/resume/fork, or if
    the task is ambiguous. This session's lock first, otherwise the only task in
    CURRENT_TASKS not locked by another session. Read-only."""
    if payload.get("session_title") or payload.get("source") not in ("startup", "resume", "fork", "clear"):
        return None
    names = _session_tasks(session_id)
    return names[0].removesuffix(".md") if len(names) == 1 else session_color(session_id)


def _task_names(d):
    return [f.name for f in sorted(d.glob("*.md"))
            if d.exists() and f.name not in ("INDEX.md", "README.md") and not f.name.startswith("_")]


# Task dependencies: `Blocked by: `a.md`, `b`` in the task file (aliases: Depends on, Bloquée par, Dépend de).
BLOCKED_BY_RE = re.compile(
    r"^\s*(?:[-*]\s*)?\**\s*(?:blocked\s+by|depends\s+on|bloqu[ée]e?s?\s+par|d[ée]pend\s+de)\s*\**\s*:\s*\**\s*(.+?)\s*$",
    re.IGNORECASE | re.MULTILINE)


def task_blockers(slug):
    """`.md` slugs listed on the task's `Blocked by:` line(s), in order; [] if none or no task file.
    Free words on the line are harmless: only a slug that is still an open task blocks (see `_open_tasks`)."""
    path = next((DIRS[d] / slug for d in ("TODO", "CURRENT_TASKS", "PAUSED") if (DIRS[d] / slug).exists()), None)
    if path is None:
        return []
    return [t for t in _blocker_refs(_read_task(path)) if t != slug]


def _read_task(path):
    """Text of a crew file, "" if missing or unreadable."""
    try:
        return path.read_text(encoding="utf-8-sig", errors="replace")
    except Exception:
        return ""


_NONE_WORDS = ("none", "aucune", "aucun", "nothing")


def _blocker_refs(text, explicit=False):
    """`.md` slugs of the `Blocked by:` line(s) of a task text, in order, self-references included.
    Default: every word, as the engine reads it. `explicit`: only refs written as refs (backticked, or a
    bare `x.md`), so free words on the line are not mistaken for task names."""
    toks = []
    for m in BLOCKED_BY_RE.finditer(text):
        val = m.group(1)
        if explicit:
            toks += re.findall(r"`\s*([\w][\w.\-]*)\s*`", val)
            toks += re.findall(r"(?<![\w.\-])([\w][\w.\-]*\.md)\b", re.sub(r"`[^`]*`", " ", val))
        else:
            toks += [t.rstrip(".") for t in re.findall(r"[\w][\w.\-]*", val)]
    return list(dict.fromkeys(t if t.endswith(".md") else f"{t}.md"
                              for t in toks if t and t.lower() not in _NONE_WORDS))


def task_owners(sections):
    """slug -> the section that owns it: the first section citing it NOT struck, else the first citing it.
    A section that only mentions another batch's task (a cross-reference, an old struck line) does not
    own it: it never starts it, counts it, nor closes it."""
    owners = {}
    for sec in sections:
        for t in sec["ordered"]:
            if t not in sec["struck"]:
                owners.setdefault(t, sec)
    for sec in sections:
        for t in sec["ordered"]:
            owners.setdefault(t, sec)
    return owners


def _open_tasks(owners, held=()):
    """Tasks not closed yet: a file in TODO / CURRENT_TASKS / PAUSED (or held by a live lock), not struck
    in the batch that owns it. A closed task leaves these folders (HISTORY), so an unknown slug never blocks."""
    files = set(_task_names(DIRS["TODO"])) | set(_task_names(DIRS["CURRENT_TASKS"])) | set(_task_names(DIRS["PAUSED"]))
    return {t for t in files | set(held) if not (t in owners and t in owners[t]["struck"])}


def _split_ready(cands, open_tasks):
    """(ready, unmet): candidates with no open blocker, in order, and {task: open blockers} for the others."""
    unmet = {t: [b for b in task_blockers(t) if b in open_tasks] for t in cands}
    return [t for t in cands if not unmet[t]], {t: b for t, b in unmet.items() if b}


# --- lint: deterministic checks of the crew/ data, no LLM. Errors break the lifecycle, warnings inform. ---
LINT_FOLDERS = ("TODO", "CURRENT_TASKS", "PAUSED", "ICEBOX", "PROBLEMS")
_SPEC_LINE_RE = re.compile(r"^\s*(?:[-*]\s*)?\**\s*Spec\s*\**\s*:\**[ \t]*(.*)$", re.IGNORECASE | re.MULTILINE)
_EMPTY_SPEC = _NONE_WORDS + ("", "n/a", "na", "-", "—")
_ACCEPTANCE_RE = re.compile(r"^#{2,4}\s*Accept(?:ance|ation)\b", re.IGNORECASE | re.MULTILINE)
_VERIFICATION_RE = re.compile(r"^\s*(?:[-*]\s*)?\**\s*V[ée]rification\s*\**\s*:", re.IGNORECASE | re.MULTILINE)
# Explicit draft marker written by spec_to_task_hook (`**Status:** 📝 draft`): the ONLY thing that makes a
# task unstartable. Missing metadata alone never blocks (legacy tasks stay startable).
_DRAFT_RE = re.compile(r"^\s*(?:[-*]\s*)?\**\s*Statu[st]\s*\**\s*:\s*\**\s*📝\uFE0F?\s*draft\b",
                       re.IGNORECASE | re.MULTILINE)
DRAFT_REASON = "draft: missing metadata (fill Zone/Actions/Acceptance, then remove the draft marker)"


def _is_draft(text):
    return bool(_DRAFT_RE.search(text))


def _drafts_in(folder, names):
    """Subset of `names` (slugs in crew/<folder>/) marked draft. Shared by next_task and count_batches."""
    return {t for t in names if _is_draft(_read_task(DIRS[folder] / t))}


_NEXT_HEADER_RE = re.compile(r"^#{1,3}\s", re.MULTILINE)
_ZONE_PROSE_RE = re.compile(r"`[^`]*`|<[^>]*>|\S+://\S+")  # backticked paths, <placeholders>, URLs
_EXT_RE = re.compile(r"(?<=\w)\.(\w+)$")
_FRAMEWORK_JS_RE = re.compile(r"[A-Z]\w*\.js")  # Next.js, Vue.js: a framework name, not a file
# Bare file names worth flagging outside backticks.
_PATH_EXTS = {"md", "py", "ts", "tsx", "js", "jsx", "mjs", "json", "yml", "yaml", "toml", "css", "scss", "html",
              "sh", "ps1", "bat", "txt", "cfg", "ini", "rs", "go", "java", "kt", "swift", "sql", "lock", "xml"}


def _history_slugs(ctx=None):
    """`<slug>.md` of every entry of the history and its archive.
    `ctx`: CLAUDE_CONTEXT of another checkout."""
    out = set()
    files = (history_file(), history_archive_file()) if ctx is None else [
        ctx / name for new in ("HISTORY.md", "HISTORY_ARCHIVE.md") for name in (new, LEGACY_NAMES[new])]
    for f in files:
        out.update(f"{e.slug}.md" for e in history_entries(_read_task(f)) if e.slug)
    return out


def _is_path_token(t):
    if t.endswith("/") and len(t) > 1:
        return True
    ext = _EXT_RE.search(t)
    if ext and ext.group(1).lower() in _PATH_EXTS and not _FRAMEWORK_JS_RE.fullmatch(t):
        return True
    return t.count("/") >= 2  # a/b/c; a lone x/y (and/or, N/A, client/server) is prose


def _unquoted_paths(zone_raw):
    """Path-looking tokens of a Zone line left outside backticks (the engine ignores them)."""
    toks = (t.rstrip(".,;:") for t in re.findall(r"[\w./*{}\-]+", _ZONE_PROSE_RE.sub(" ", zone_raw)))
    return [t for t in toks if _is_path_token(t)]


def _unsorted_slugs(text):
    """Slugs still listed (not struck) in the Unsorted section."""
    m = UNSORTED_HEADER_RE.search(text)
    if not m:
        return []
    nxt = _NEXT_HEADER_RE.search(text, m.end())
    body = text[m.end():nxt.start() if nxt else len(text)]
    struck = set(_STRUCK_RE.findall(body))
    return [t for t in dict.fromkeys(_SLUG_REF_RE.findall(body)) if t not in struck]


def _dependency_cycles(graph):
    """At least one cycle per strongly connected component (one per DFS back edge), each once,
    rotated to start at its smallest slug. Edges to a node outside `graph` (closed task, free word) are ignored."""
    cycles, state, stack = set(), {}, []

    def visit(n):
        state[n] = 1
        stack.append(n)
        for b in graph.get(n, ()):
            if state.get(b) == 1:
                cyc = stack[stack.index(b):]
                i = cyc.index(min(cyc))
                cycles.add(tuple(cyc[i:] + cyc[:i]))
            elif b in graph and not state.get(b):
                visit(b)
        stack.pop()
        state[n] = 2

    for n in sorted(graph):
        if not state.get(n):
            visit(n)
    return sorted(cycles)


def lint_crew():
    """Read-only `lint` report: {errors, warnings}, items {code, task, detail}.
    Errors: dependency cycle (read like the engine reads `Blocked by:`), task in two folders,
    CURRENT_TASKS task with no parsed zone, CURRENT_TASKS task still marked draft.
    Warnings: draft task (TODO/PAUSED), self-dependency (the engine ignores it), unknown explicit `Blocked by:` ref (still never
    blocks, see `_open_tasks`), un-backticked zone path, task left in Unsorted, task with a `Spec :` line but
    no Acceptance section / Verification line, unknown name on a `Profile:` line or unknown evidence status.
    `task` is a task slug, except for a batch section's `zone_unquoted`, where it is the batch header."""
    errors, warnings = [], []

    def add(bucket, code, task, detail):
        bucket.append({"code": code, "task": task, "detail": detail})

    where = {}
    for d in LINT_FOLDERS:
        for t in _task_names(DIRS[d]):
            where.setdefault(t, []).append(d)
    for t, ds in sorted(where.items()):
        if len(ds) > 1:
            add(errors, "duplicate", t, "present in " + ", ".join(f"crew/{d}/" for d in ds))

    text = _read_task(BATCH_FILE)
    sections = slugs_by_batch_section(text)
    owners = task_owners(sections)
    live = sorted(active_task_slugs())
    # A duplicated task is read from its most advanced copy (the in-progress one).
    texts = {t: _read_task(next(DIRS[d] / t for d in ("CURRENT_TASKS", "PAUSED", "TODO") if d in where[t]))
             for t in live}

    graph = {}
    for t in live:
        deps = _blocker_refs(texts[t])
        if t in deps:
            add(warnings, "self_dependency", t, "`Blocked by:` lists the task itself (ignored by the engine)")
        graph[t] = [b for b in deps if b != t]
    for cyc in _dependency_cycles(graph):
        add(errors, "cycle", cyc[0], "Blocked by cycle: " + " → ".join(cyc + (cyc[0],)))

    known = set(where) | _history_slugs() | {t for s in sections for t in s["struck"]}
    for t in live:
        unknown = [b for b in _blocker_refs(texts[t], explicit=True) if b != t and b not in known]
        if unknown:
            add(warnings, "unknown_blocker", t, "Blocked by an unknown task (typo? never blocks): " + ", ".join(unknown))

    for t in live:
        own = owners.get(t)
        if "CURRENT_TASKS" in where[t] and not (own and own["zone_paths"]) and not _zone_paths(_zone_raw(texts[t])):
            add(errors, "no_zone", t, "in progress with no backticked `Zone :` path (batch section nor task file)")

    zones = [(s["header"], s["zone_raw"]) for s in sections] + [(t, _zone_raw(texts[t])) for t in live]
    for label, raw in zones:
        bad = _unquoted_paths(raw)
        if bad:
            add(warnings, "zone_unquoted", label, "Zone paths outside backticks (ignored): " + ", ".join(bad))

    for t in _unsorted_slugs(text):
        if t in texts and t not in owners:
            add(warnings, "unsorted", t, "in the Unsorted section: give it a zone and a batch before starting it")

    for t in live:
        if _is_draft(texts[t]):
            if "CURRENT_TASKS" in where[t]:
                add(errors, "draft_in_progress", t, "in progress but still marked draft: " + DRAFT_REASON)
            else:
                add(warnings, "draft", t, DRAFT_REASON)

    for t in live:
        if any(m.group(1).strip(" *`").lower() not in _EMPTY_SPEC for m in _SPEC_LINE_RE.finditer(texts[t])):
            if not _ACCEPTANCE_RE.search(texts[t]):
                add(warnings, "spec_no_acceptance", t, "derived from a spec but has no `## Acceptance` section")
            if not _VERIFICATION_RE.search(texts[t]):
                add(warnings, "spec_no_verification", t, "derived from a spec but has no `Verification:` line")

    profiled = [t for t in live if "profile" in texts[t].lower()]
    contracts = _crewlib("contracts") if profiled else None
    for t in profiled if contracts else ():
        for code, detail in contracts.lint(texts[t]):
            add(warnings, code, t, detail)
    return {"errors": errors, "warnings": warnings}


class IgnoredUnavailable(Exception):
    """crew_ignored.json is there but cannot be read, or cannot be written."""

    def __init__(self):
        super().__init__("crew/CLAUDE_CONTEXT/crew_ignored.json (the tasks ignored here) cannot be read or written. "
                         "Try again; if it lasts, check the access rights of that file and the disk space.")


class NoProject(Exception):
    """A command was about to write its first file in a folder that is not a crew project."""

    def __init__(self):
        super().__init__(f"no crew project in {MAIN_ROOT} (no crew/CLAUDE_CONTEXT/ folder): nothing was written. "
                         "/crew-init creates one")


def _read_ignored():
    """{slug: owner | None} from crew_ignored.json; missing/corrupt -> {}, there but not readable -> IgnoredUnavailable.
    The older format (list + a single `owner`) is still read."""
    try:
        data = _read_shared_json(IGNORED_FILE)
    except OSError:
        raise IgnoredUnavailable from None
    raw = data.get("ignored") if isinstance(data, dict) else None
    if isinstance(raw, list):
        raw = {x: data.get("owner") for x in raw if isinstance(x, str)}
    return {k: (v if isinstance(v, str) and v else None) for k, v in raw.items()} if isinstance(raw, dict) else {}


def _write_ignored(store):
    if not has_project():
        raise NoProject
    try:
        _write_atomic(IGNORED_FILE, json.dumps({"ignored": dict(sorted(store.items()))}, indent=2, ensure_ascii=False))
    except OSError:
        raise IgnoredUnavailable from None


def _open_ignored(store):
    """Entries of `store` whose task file still exists: a task closed by its owner stops counting. The entry
    itself is kept (a branch switch can bring the file back)."""
    folders = ("TODO", "CURRENT_TASKS", "PAUSED")
    dirs = [DIRS[d] for d in folders] + [MAIN_ROOT / "crew" / d for d in folders]  # store shared by worktrees
    open_slugs = _task_slugs(*dirs)
    return {s: who for s, who in store.items() if s in open_slugs}


def load_ignored():
    """`.md` slugs skipped by `next_task`."""
    return set(_read_ignored())


def _valid_person_name(name):
    """Name safe for a config line, a claim and a shell argument: 1-60 chars
    (letters, digits, space, `.` `@` `-` `_`), single line."""
    return isinstance(name, str) and re.fullmatch(r"[\w .@-]{1,60}", name.strip()) is not None


def _opts(argv, known):
    """(known `--key value` options, positionals); an unknown option or one without a value -> ValueError."""
    opts, pos, i = {}, [], 0
    while i < len(argv):
        if argv[i].startswith("--"):
            if argv[i][2:] not in known or i + 1 >= len(argv):
                raise ValueError(f"invalid option: {argv[i]}")
            opts[argv[i][2:]], i = argv[i + 1], i + 2
        else:
            pos.append(argv[i])
            i += 1
    return opts, pos


_OWNER_LINE_RE = re.compile(
    r"^\s*(?:[-*]\s*)?\**\s*(?:owner|assigned(?:\s+to)?|assign[ée]e?(?:\s+[àa])?|claimed?(?:\s+by)?|responsible|responsable)\s*\**\s*:\s*\**\s*(.+?)\s*\**\s*$",
    re.IGNORECASE)
_UNASSIGNED = "(unassigned)"


_NO_OWNER = _EMPTY_SPEC + ("tbd",)  # placeholders, not people


def _todo_owner_mention(slug, folder="TODO"):
    """Name written in the task file (`Owner: x`, `Assigned to: x`, `Claimed by: x`, `Responsible: x`,
    French aliases `Assigné à` / `Responsable` accepted; first 40 lines); None if there is no mention."""
    try:
        with open(DIRS[folder] / slug, encoding="utf-8-sig") as fh:
            for _ in range(40):
                line = fh.readline()
                if not line:
                    break
                m = _OWNER_LINE_RE.match(line)
                if m and _valid_person_name(m.group(1)) and m.group(1).strip().lower() not in _NO_OWNER:
                    return m.group(1).strip()
    except OSError:
        pass
    return None


def _owner_evidence(slug, claim, folder="TODO"):
    """(proof, hint) of a task's owner: proof = live claim, else the file mention; hint = the claim's
    owner or author (writing a task is not owning it)."""
    claim = claim or {}
    live = claim.get("owner") if claim.get("status") == "current" else None
    return live or _todo_owner_mention(slug, folder), claim.get("owner") or claim.get("author")


def _collab_name():
    return _claims_config().get("collab_name", "").strip() or None


def _same_person(a, b):
    return bool(a) and bool(b) and a.strip().casefold() == b.strip().casefold()


def _by_owner(store):
    out = {}
    for who in store.values():
        out[who or _UNASSIGNED] = out.get(who or _UNASSIGNED, 0) + 1
    return out


def _says_why_not_written(command):
    @functools.wraps(command)
    def run(argv):
        try:
            return command(argv)
        except (IgnoredUnavailable, NoProject) as e:
            return {"ok": False, "reason": str(e)}
    return run


@_says_why_not_written
def ignore_cli(argv):
    """`crew_hook.py ignore <snapshot [--owner <name>]|add <slug> [--owner <name>]|remove <slug>|list|off>`:
    local list of TODO tasks that `/crew-start` must not start, with their owner (a teammate's tasks
    brought in by a pull). `snapshot` assigns every TODO present: a mention in the file, else a remote
    claim, else `--owner`; with none of the three it is set aside anyway as "unassigned" (listed in
    `unmarked`). Tasks marked with your own name are never ignored. `off` deletes the list."""
    usage = {"ok": False, "reason": "usage: ignore snapshot [--owner <name>]|add <slug> [--owner <name>]|remove <slug>|list|off"}
    try:
        opts, slugs = _opts(argv[1:], {"owner"}) if argv else ({}, [])
    except ValueError as e:
        return {"ok": False, "reason": str(e)}
    sub = argv[0] if argv else None
    if sub not in ("snapshot", "add", "remove", "list", "off"):
        return usage
    if "owner" in opts and not _valid_person_name(opts["owner"]):
        return {"ok": False, "reason": "invalid --owner (1-60 chars: letters, digits, space . @ - _)"}
    if sub in ("add", "remove") and not slugs:
        return {"ok": False, "reason": f"`ignore {sub}`: slug required"}
    slugs = [x if x.endswith(".md") else x + ".md" for x in slugs]
    if sub == "off":
        try:
            IGNORED_FILE.unlink()
        except FileNotFoundError:
            pass
        return {"ok": True, "ignored": [], "by_owner": {}}
    before = _read_ignored()
    store, owner = dict(before), opts.get("owner", "").strip() or None
    if sub == "snapshot":
        me = _collab_name()
        claims = _claims_expire(_claims_local()[1], _claims_now()) if claims_enabled() else {}
        for slug in _task_names(DIRS["TODO"]):
            if store.get(slug):
                continue
            proof, hint = _owner_evidence(slug, claims.get(slug))
            who = proof or hint
            if _same_person(who, me):
                continue  # it is mine
            store[slug] = who or owner  # no known owner: still ignored ("unassigned"), never started
    elif sub == "add":
        for slug in slugs:
            store[slug] = owner or store.get(slug)
    elif sub == "remove":
        for slug in slugs:
            store.pop(slug, None)
    if store != before:
        _write_ignored(store)
    out = {"ok": True, "ignored": sorted(store), "added": sorted(set(store) - set(before)), "by_owner": _by_owner(store)}
    if sub == "snapshot":
        out["unmarked"] = sorted(t for t, who in store.items() if not who)
    return out


def _checkpoint_field(slug):
    """{checkpoint: {path, freshness, reason?}} for the last checkpoint of a task, {} if none was saved."""
    path = _newest_checkpoint([slug])
    if path is None:
        return {}
    saved = _show_checkpoint(path) or {}
    reason = saved.get("reason") or saved.get("error")
    return {"checkpoint": {"path": str(path), "freshness": saved.get("freshness") or "unknown",
                           **({"reason": reason} if reason else {})}}


def next_task(session_id):
    """Deterministic task choice for `/crew-start` (read-only: neither
    lock nor move — the skill sets them afterwards via the `crew-resume:` marker
    or the `git mv`, which gate_pretooluse checks under mutex).
    Returns a dict `action` in {resume, start, classify, none} + `task`,
    `batch`, `worktree`, `branch` when applicable, `skipped` [{slug, reason}]
    for every candidate set aside, `paused`, `unclassified` (TODO tasks in no
    batch), `ambiguous` (ties on resume) and `checkpoint` {path, freshness, reason?} if one was saved for `task`."""
    sections = load_sections()
    locks = load_locks()
    now_dt = datetime.datetime.now()
    locks = {"sessions": {sid: i for sid, i in locks.get("sessions", {}).items() if not _session_expired(i, now_dt)}}
    owners = _slug_session_map(locks)
    rows = _digest_task_rows(DIRS["CURRENT_TASKS"])
    current = [r[0] for r in rows]
    paused = _task_names(DIRS["PAUSED"])
    todo_all = _task_names(DIRS["TODO"])
    try:
        ignored = {t: f"ignored locally (task of {who})" if who else "ignored locally (another dev's task)"
                   for t, who in _read_ignored().items()}
    except IgnoredUnavailable:  # any of them may be the task of someone else
        ignored = dict.fromkeys(todo_all, "crew_ignored.json cannot be read")
    skipped = [{"slug": t, "reason": ignored[t]} for t in todo_all if t in ignored]
    # Drafts are set aside before anything else: never resumed, started nor sent to classification.
    # A CURRENT_TASKS draft still makes its batch active (conservative: someone may be editing it; lint errors).
    todo = [t for t in todo_all if t not in ignored]
    drafts = _drafts_in("CURRENT_TASKS", current) | _drafts_in("TODO", todo)
    skipped += [{"slug": t, "reason": DRAFT_REASON} for t in sorted(drafts)]
    todo = [t for t in todo if t not in drafts]
    out = {"action": "none", "paused": paused, "skipped": skipped,
           "unclassified": [t for t in todo if find_section_for(t, sections) is None]}

    remote = {}  # active claims of OTHER devs (opt-in remote_claims); empty otherwise
    if claims_enabled():
        warning, remote, remote_todo = claims_remote_view()
        if warning:
            out["claims_warning"] = warning
        if remote_todo:
            out["remote_todo"] = remote_todo

    mine = []
    for name, _title, done, _total in rows:
        if name in drafts:
            continue  # already in skipped with DRAFT_REASON
        owner = owners.get(name)
        if owner and owner != session_id:
            skipped.append({"slug": name, "reason": f"lock: picked up by session {str(owner)[:8]}"})
        elif name in remote:
            skipped.append({"slug": name, "reason": f"remote claim: {remote[name]['owner']}"})
        else:
            mine.append((done, name))
    if mine:
        best = max(d for d, _ in mine)
        tied = sorted(n for d, n in mine if d == best)
        out.update(action="resume", task=tied[0])
        if len(tied) > 1:
            out["ambiguous"] = tied
        out.update(_checkpoint_field(tied[0]))
        sec = find_section_for(tied[0], sections)
        if sec:
            out["batch"] = _batch_key(sec["header"])
            out["zone"] = sorted(sec["zone_paths"])
            out["worktree"], out["branch"] = _worktree_paths_for(sec["header"])
        return out

    # PAUSED/ neither makes its batch active nor reserves its zone: nobody works on it.
    active = [s for s in sections if s["slugs"] & set(current) or _section_lock_sessions(s, locks, owners) - {session_id}]
    owners_of = task_owners(sections)
    open_tasks = None  # computed once, only if a candidate batch reaches the blocker check
    for sec in sections:
        cands = [t for t in sec["ordered"] if t in todo and owners_of.get(t) is sec]
        if not cands:
            continue
        if sec in active:
            skipped += [{"slug": t, "reason": f"active batch: {_batch_key(sec['header'])}"} for t in cands]
            continue
        if not sec["zone_paths"]:
            skipped += [{"slug": t, "reason": f"unknown zone: {_batch_key(sec['header'])}"} for t in cands]
            continue
        sec_claims = sec["slugs"] & set(remote)
        if sec_claims:
            first_owner = remote[sorted(sec_claims)[0]]["owner"]
            skipped += [{"slug": t, "reason": f"remote claim: {remote[t]['owner']}" if t in remote
                         else f"active batch (remote claim: {first_owner})"} for t in cands]
            continue
        rclash = next(((s, e) for s, e in remote.items()
                       if _claims_zone_clash(sec["zone_paths"], e.get("zone"))), None)
        if rclash:
            skipped += [{"slug": t, "reason": f"remote claim: zone overlaps {rclash[0]} ({rclash[1]['owner']})"}
                        for t in cands]
            continue
        clash = next((a for a in active if any(_path_overlaps(x, y) for x in sec["zone_paths"] for y in a["zone_paths"])), None)
        if clash:
            skipped += [{"slug": t, "reason": f"zone overlaps the active batch {_batch_key(clash['header'])}"} for t in cands]
            continue
        if open_tasks is None:
            open_tasks = _open_tasks(owners_of, owners)
        ready, unmet = _split_ready(cands, open_tasks)
        skipped += [{"slug": t, "reason": "blocked by " + ", ".join(b)} for t, b in unmet.items()]
        if not ready:
            continue
        out.update(action="start", task=ready[0], batch=_batch_key(sec["header"]), zone=sorted(sec["zone_paths"]))
        out["worktree"], out["branch"] = _worktree_paths_for(sec["header"])
        out.update(_checkpoint_field(ready[0]))  # begun in a worktree: tracked tasks stay in TODO here
        return out
    if out["unclassified"]:
        out["action"] = "classify"
    return out


def _zones_overlap(a, b):
    """First pair of paths that overlap between two sections (or None)."""
    return next(((x, y) for x in a["zone_paths"] for y in b["zone_paths"] if _path_overlaps(x, y)), None)


def _is_placeholder_section(sec):
    """Template noise: `<...>` in the header, or a zone token that is ENTIRELY `<...>` (`<files/modules>`).
    A real path with a placeholder segment (`versions/<new migration>.py`, a file still to create) is a zone."""
    return "<" in sec["header"] or any(z.strip().startswith("<") and z.strip().endswith(">") for z in sec["zone_paths"])


def count_batches():
    """Read-only report for `/crew-count`: active batches, launchable in
    parallel (zones disjoint from the active ones AND from each other, file order =
    priority), excluded (overlap). A batch with no remaining task (all
    struck through) or with a template placeholder is ignored (the latter is reported)."""
    # A batch started in a worktree moves its task to CURRENT_TASKS in THAT worktree only (the main sees it
    # after the merge): tasks held by live sessions in the shared crew_lock.json count as running too.
    live_locks = load_locks()
    purge_stale_locks(live_locks, datetime.datetime.now())
    locked = {t for info in live_locks.get("sessions", {}).values() if isinstance(info, dict)
              for t in info.get("tasks") or [] if isinstance(t, str)}
    running_names = set(_task_names(DIRS["CURRENT_TASKS"])) | locked
    # Same rule as next_task: PAUSED/ neither makes its batch active nor reserves its zone.
    paused_held = set(_task_names(DIRS["PAUSED"]))
    held = running_names
    todo = set(_task_names(DIRS["TODO"]))
    # Collab mode: count only MY work. Another dev's TODO tasks (local ignored list) are not launchable
    # for me, and their active remote claims hold their task and zone. Local ref only: never a fetch.
    remote = {}
    if claims_enabled():
        todo -= load_ignored()
        me = _claims_identity()
        remote = {s: e for s, e in _claims_expire(_claims_local()[1], _claims_now()).items() if _claimed_by_other(e, me)}
    todo -= _drafts_in("TODO", todo)  # same rule as next_task: a draft is never launchable
    real_tasks = held | paused_held | todo
    active, launchable, excluded, placeholders, blocked = [], [], [], [], []
    running_count = 0
    secs = []
    sections = load_sections()
    owners_of = task_owners(sections)
    open_tasks = _open_tasks(owners_of, locked)  # every dev's tasks: a teammate's open task still blocks
    for sec in sections:
        if _is_placeholder_section(sec):
            placeholders.append(_batch_key(sec["header"]))
            continue
        # Only real task files count: a `doc.md` cited in a Zone/prose line is not a task.
        remaining = [t for t in sec["ordered"]
                     if t not in sec["struck"] and t in real_tasks and owners_of.get(t) is sec]
        if remaining:
            secs.append((sec, remaining))
    info = lambda sec, rem: {"name": _batch_key(sec["header"]), "zone": sorted(sec["zone_paths"]), "remaining": len(rem),
                                  "task": rem[0].removesuffix(".md")}
    taken = []  # active then launchable sections kept, in order
    for sec, rem in secs:
        if set(rem) & held:
            active.append(info(sec, rem))
            taken.append(sec)
            running_count += bool(set(rem) & running_names)
    paused_secs = [sec for sec, rem in secs if set(rem) & paused_held and not set(rem) & held]
    for sec, rem in secs:
        if set(rem) & held:
            continue
        if not [t for t in rem if t not in paused_held]:
            continue  # only paused tasks left: nothing to launch
        # A task whose `Blocked by:` lists an open task cannot start; a batch with no ready task is
        # blocked and, like a paused one, reserves no zone. The session title is its first ready task.
        ready, unmet = _split_ready([t for t in rem if t not in paused_held], open_tasks)
        if not ready:
            blocked.append({**info(sec, rem), "blocked_by": {t.removesuffix(".md"): [x.removesuffix(".md") for x in b]
                                                              for t, b in unmet.items()}})
            continue
        rem = ready + [t for t in rem if t not in ready]
        clash = next(((o, _zones_overlap(sec, o)) for o in taken if _zones_overlap(sec, o)), None)
        rclaim = next(((s, e) for s, e in sorted(remote.items())
                       if s in sec["slugs"] or _claims_zone_clash(sec["zone_paths"], e.get("zone"))), None)
        if not sec["zone_paths"]:
            excluded.append({**info(sec, rem), "reason": "unknown zone"})
        elif rclaim:
            excluded.append({**info(sec, rem), "reason": f"remote claim: {rclaim[0]} ({rclaim[1].get('owner')})"})
        elif clash:
            o, (x, y) = clash
            excluded.append({**info(sec, rem), "reason": f"overlaps {_batch_key(o['header'])} ({x} / {y})"})
        else:
            launchable.append(info(sec, rem))
            taken.append(sec)
    # `active` = batches holding a zone (a task in CURRENT_TASKS or PAUSED); `running_count` = those with a
    # task in CURRENT_TASKS, `paused_count` = parked ones (zone held, nobody working).
    return {"launchable_count": len(launchable), "launchable": launchable, "active": active,
            "running_count": running_count, "paused_count": len(paused_secs),
            "excluded": excluded, "blocked": blocked, "placeholders": placeholders,
            "report": _count_report(launchable, active, excluded, placeholders, blocked)}


def _count_report(launchable, active, excluded, placeholders, blocked=()):
    """Compact text rendering of `/crew-count`: number of terminals and, per terminal,
    the session title (= slug of the batch's next task)."""
    n = len(launchable)
    if n:
        lines = [f"**{n} {'terminals' if n > 1 else 'terminal'} in parallel**", "",
                 "| Session title | Batch | Zone |", "|---|---|---|"]
        lines += [f"| `{b['task']}` | {b['name']} | {', '.join(b['zone'])} |" for b in launchable]
    else:
        why = "all active" if active else "nothing launchable (closed batches, 'Unsorted' or conflicting zones)"
        lines = [f"**0 terminals**: {why}"]
    if active:
        lines.append("Active: " + ", ".join(b["name"] for b in active))
    if blocked:
        waits = lambda b: ", ".join(f"{t} waits for {' + '.join(w)}" for t, w in b["blocked_by"].items())
        lines.append("Blocked: " + " ; ".join(f"{b['name']} ({waits(b)})" for b in blocked))
    if excluded:
        lines.append("Excluded: " + " ; ".join(f"{b['name']} ({b['reason']})" for b in excluded))
    if placeholders:
        lines.append("Unresolved placeholder, ignored: " + ", ".join(placeholders))
    return "\n".join(lines)


def _orphan_worktrees(locks):
    """`*-batch-*` worktrees present on disk with no session carrying them; none if the locks cannot be read."""
    if locks.get("unreadable"):
        return []
    try:
        out = subprocess.run(["git", "worktree", "list", "--porcelain"], cwd=str(MAIN_ROOT),
                             capture_output=True, text=True, timeout=10, stdin=subprocess.DEVNULL).stdout
    except Exception:
        return []
    norm = lambda x: str(pathlib.Path(x).resolve()).replace("\\", "/").lower()
    known = {norm(MAIN_ROOT / i["worktree"]) for i in locks.get("sessions", {}).values() if i.get("worktree")}
    paths = [l[len("worktree "):].strip() for l in out.splitlines() if l.startswith("worktree ")]
    return [w for w in paths if "-batch-" in pathlib.Path(w).name and norm(w) not in known]


def new_task_state():
    """Read-only state for `/crew-new-task` step 1 (injected at skill load): task slugs
    per active folder (duplicate check), the team-mode flag and the `count` report
    (active zones). A failing `count` keeps the lists and reports its error."""
    tasks = {name: _task_names(DIRS[name]) for name in ("TODO", "CURRENT_TASKS", "PAUSED")}
    try:
        count = count_batches()
    except Exception as exc:  # the lists stay useful without the zones
        count = {"error": f"{type(exc).__name__}: {exc}"}
    return {"tasks": tasks, "remote_claims": claims_enabled(), "count": count}


def crew_status():
    """Read-only report for `/crew-status`."""
    sections = [s for s in load_sections() if not _is_placeholder_section(s)]
    current = _digest_task_rows(DIRS["CURRENT_TASKS"])
    paused = _task_names(DIRS["PAUSED"])
    held = {r[0] for r in current} | set(paused)
    active = [s for s in sections if s["slugs"] & held]
    overlaps = []
    for i, a in enumerate(active):
        for b in active[i + 1:]:
            hit = _zones_overlap(a, b)
            if hit:
                overlaps.append({"batches": [_batch_key(a["header"]), _batch_key(b["header"])], "paths": list(hit)})
    ia = _checkbox_counts(DIRS["TESTS/IA"])
    tests = [{"file": f, "unchecked": u} for f, u, _ in ia if u]
    r = {
        "active_batches": [{"name": _batch_key(s["header"]), "zone": sorted(s["zone_paths"])} for s in active],
        "zone_overlaps": overlaps,
        "current": [{"slug": row[0], "done": row[2], "total": row[3]} for row in current],
        "paused": paused,
        "tests_ia_unchecked": tests,
        "todo_orphans": [t for t in _task_names(DIRS["TODO"]) if find_section_for(t, sections) is None],
        "bootstrap_pending": (ROOT / "check_placeholders.py").exists(),
        "orphan_worktrees": _orphan_worktrees(load_locks()),
        "never_ticked": _never_ticked(ia),
    }
    r["placeholders"] = _scan_placeholders() if r["bootstrap_pending"] else None
    r["report"] = _status_report(r)
    return r


# Never-ticked guard of /crew-status: suggest `light` when unticked boxes under
# crew/TESTS/{IA,DEV} exceed this multiple of the ticked ones (strict, validated with the user).
NEVER_TICKED_RATIO = 2
# Markdown emphasis/code marks are stripped before matching (`**Level:** light`, ``Level: `light` ``):
# a missed level would read as None = `full` and fire the suggestion at `light`.
_POLICY_LEVEL_RE = re.compile(r"^\s*(?:[-*]\s+)?(?:Level|Niveau)\s*:\s*(\w+)", re.MULTILINE)


def _tests_policy_level():
    """`Level:` (legacy `Niveau :`) of TESTS_POLICY.md, lowercased; None if missing/unreadable."""
    m = _POLICY_LEVEL_RE.search(re.sub(r"[*_`]", "", _read_task(CTX / "TESTS_POLICY.md")))
    return m.group(1).lower() if m else None


def _checkbox_counts(d):
    """[(file name, unticked, ticked)] for every test checklist of d (see _test_checklists)."""
    out = []
    for f in _test_checklists(d):
        marks = _CHECKBOX_RE.findall(_read_task(f))
        unticked = marks.count(" ")
        out.append((f.name, unticked, len(marks) - unticked))
    return out


def _never_ticked(ia_counts):
    """{unticked, ticked} when unticked > NEVER_TICKED_RATIO x ticked, else None. Only at level
    `full` (or no readable level: historical `full` behavior), never at `light`/`none`.
    `ia_counts`: _checkbox_counts of TESTS/IA, already computed by crew_status."""
    if _tests_policy_level() not in (None, "full"):
        return None
    counts = ia_counts + _checkbox_counts(DIRS["TESTS/DEV"])
    unticked, ticked = sum(c[1] for c in counts), sum(c[2] for c in counts)
    return {"unticked": unticked, "ticked": ticked} if unticked > NEVER_TICKED_RATIO * ticked else None


# Same scan as the scaffold's check_placeholders.py, done in-process: `status` is read-only and
# never executes repo-controlled code (the root script could be anything).
_PLACEHOLDER_TARGETS = ("CLAUDE.md", "AGENTS.md", "PRODUCT.md", "CONTRIBUTING.md", "SECURITY.md", "crew")
_PLACEHOLDER_RE = re.compile(r"<[A-Z][A-Z0-9_ /.]*>")
_PLACEHOLDER_ALLOW = {"<A>", "<B>", "<...>"}


def _scan_placeholders():
    """`path:line: <TOKEN>` for every unresolved scaffold placeholder (empty list = clean)."""
    hits = []
    for name in _PLACEHOLDER_TARGETS:
        p = ROOT / name
        paths = [p] if p.is_file() else (sorted(p.rglob("*.md")) if p.is_dir() else [])
        for f in paths:
            try:
                text = f.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            rel = f.relative_to(ROOT).as_posix()
            hits += [f"{rel}:{i}: {m.group(0)}" for i, line in enumerate(text.splitlines(), 1)
                     for m in _PLACEHOLDER_RE.finditer(line) if m.group(0) not in _PLACEHOLDER_ALLOW]
    return hits


def _status_report(r):
    """Markdown rendering of `/crew-status`: the skill prints it as is."""
    lines = ["**Crew status**", ""]
    if r["active_batches"]:
        lines.append("Active batches:")
        lines += [f"- {b['name']}: {', '.join(b['zone']) or '(no zone)'}" for b in r["active_batches"]]
    else:
        lines.append("Active batches: none")
    for o in r["zone_overlaps"]:
        a, b = o["batches"]
        lines.append(f"**Violated invariant**: {a} and {b} share {', '.join(o['paths'])} "
                     "(active batch zones must be disjoint)")
    if r["current"]:
        lines.append("Current tasks:")
        lines += [f"- {c['slug']}: {c['done']}/{c['total']}" for c in r["current"]]
    else:
        lines.append("Current tasks: none")
    if r["paused"]:
        lines.append("Paused (waiting for visual/dev validation, not work in progress): " + ", ".join(r["paused"]))
    if r["tests_ia_unchecked"]:
        lines.append("AI tests to validate: " + ", ".join(
            f"{t['file']} ({t['unchecked']} unticked)" for t in r["tests_ia_unchecked"]))
    if r["todo_orphans"]:
        lines.append("TODO not in CLAUDE_BATCH.md: " + ", ".join(r["todo_orphans"])
                     + " -> `/crew-new-task` or `manager` to classify")
    if r["bootstrap_pending"]:
        if r["placeholders"]:
            lines += ["Scaffold not initialized (unresolved `<...>` placeholders) -> `/crew-init`:", "```",
                      *r["placeholders"], "```"]
        else:
            lines.append("Bootstrap check: no placeholder left.")
    nt = r["never_ticked"]
    if nt:
        lines.append(f"{nt['unticked']} boxes never ticked ({nt['ticked']} ticked): "
                     "switch to `light` in `TESTS_POLICY.md`?")
    for w in r["orphan_worktrees"]:
        lines.append(f"Orphan worktree (no session carries it): {w} -> clean up by hand "
                     "(`git worktree remove` / `git branch -d`), never automatically (possible uncommitted work)")
    return "\n".join(lines)


# --- Remote claims: git ref `refs/crew/claims` (multi-dev sync) -------------
# Shared layer "who does what + open tasks", pushed ALONE (never on
# main). The crew/ folders remain the truth of the task state. The claim is
# a compare-and-swap: `push --force-with-lease=<ref>:<tip>` only overwrites the ref
# if it still equals the tip we based ourselves on. Opt-in via CREW_CONFIG.md
# (`remote_claims : true`). Never called from a hook (no network in
# PreToolUse): only `claims ...` and `next-task`, launched by the skills.
CLAIMS_REF = "refs/crew/claims"
CLAIMS_FILE = "claims.json"
CLAIMS_CONFIG = "CREW_CONFIG.md"
CLAIMS_TTL = datetime.timedelta(hours=8)
CLAIMS_RETRIES = 3
CLAIMS_GIT_TIMEOUT_SEC = 20
_CLAIMS_GIT_ENV = {"LC_ALL": "C", "LANGUAGE": "C", "GIT_TERMINAL_PROMPT": "0"}  # stable git messages, never a prompt
_CLAIMS_SLUG_RE = re.compile(r"[A-Za-z0-9][\w.-]*\.md")
_CLAIMS_REF_RE = re.compile(r"refs/crew/[A-Za-z0-9_-]+(?:/[A-Za-z0-9_-]+)*|refs/heads/crew-[A-Za-z0-9_-]+")
# Stop words of French and English task titles (matching data: keep the French words)
_CLAIMS_STOPWORDS = {"des", "les", "une", "pour", "avec", "dans", "sur", "the", "and", "for", "ajouter",
                     "creer", "faire", "tache", "task", "mise", "jour"}


def _claims_now():
    """Current time in UTC (aware): a TTL must stay correct between devs in different time zones."""
    return datetime.datetime.now(datetime.timezone.utc)


def _claims_config():
    out = {}
    try:
        for line in (CTX / CLAIMS_CONFIG).read_text(encoding="utf-8").splitlines():
            m = re.match(r"^\s*([A-Za-z_][\w-]*)\s*[:=]\s*(.*?)\s*$", line)
            if m:
                out[m.group(1)] = m.group(2).split("#")[0].strip()
    except Exception:
        pass
    return out


def _claimed_by_other(entry, me):
    """Active claim (status `current`) held by ANOTHER dev: the one rule shared by count, next-task and claims."""
    return isinstance(entry, dict) and entry.get("status") == "current" and entry.get("owner") not in (None, me)


def claims_enabled():
    return _claims_config().get("remote_claims", "").strip().lower() in ("true", "1", "yes", "oui", "on")


def _claims_git(*args, input_bytes=None, env=None):
    """(returncode, stdout, stderr); never raises (git missing, timeout...)."""
    try:
        r = subprocess.run(["git", *args], cwd=str(ROOT), input=input_bytes, capture_output=True,
                           stdin=None if input_bytes is not None else subprocess.DEVNULL,
                           timeout=CLAIMS_GIT_TIMEOUT_SEC, env={**os.environ, **_CLAIMS_GIT_ENV, **(env or {})})
        return r.returncode, r.stdout.decode("utf-8", "replace"), r.stderr.decode("utf-8", "replace")
    except Exception as e:
        return 1, "", str(e)


_CLAIMS_ID_CACHE = {}


def _claims_identity():
    """Name chosen via `/crew-collab` (config `collab_name`), else the checkout's
    user.email (memoised per root: one git spawn per process)."""
    name = _claims_config().get("collab_name", "").strip()
    if name:
        return name
    key = str(ROOT)
    if key not in _CLAIMS_ID_CACHE:
        rc, out, _ = _claims_git("config", "user.email")
        _CLAIMS_ID_CACHE[key] = out.strip() if rc == 0 and out.strip() else \
            (os.environ.get("USERNAME") or os.environ.get("USER") or "unknown") + "@local"
    return _CLAIMS_ID_CACHE[key]


def _claims_valid_slug(slug):
    return isinstance(slug, str) and ".." not in slug and _CLAIMS_SLUG_RE.fullmatch(slug) is not None


_CLAIMS_STR_FIELDS = (("owner", 200), ("author", 200), ("session", 200), ("batch", 200), ("branch", 200), ("title", 300))


def _claims_str(value, cap=500):
    """Text from someone else: a single line (no fake multi-line instruction) and capped."""
    return re.sub(r"\s+", " ", value).strip()[:cap] if isinstance(value, str) else None


def _claims_clean(data):
    """Normalizes the remote ref: this is data from OTHER devs, hence untrusted.
    Invalid keys (path traversal...) and non-dict entries discarded; types forced;
    unreadable `ts` -> None (the claim then never expires: visible, to be released by hand)."""
    out = {}
    for slug, e in (data or {}).items():
        if not _claims_valid_slug(slug) or not isinstance(e, dict):
            continue
        zone = e.get("zone")
        ts = _claims_parse_ts(e.get("ts")) if isinstance(e.get("ts"), str) else None
        out[slug] = {
            "status": "current" if e.get("status") == "current" else "todo",
            **{k: _claims_str(e.get(k), cap) for k, cap in _CLAIMS_STR_FIELDS},
            "body": e.get("body") if isinstance(e.get("body"), str) else None,
            "zone": [z[:300] for z in zone if isinstance(z, str)] if isinstance(zone, list) else [],
            "ts": ts.isoformat(timespec="seconds") if ts else None}
    return out


def _claims_local():
    """(tip, tasks) read from the local ref — no network."""
    rc, out, _ = _claims_git("rev-parse", "--verify", "-q", _claims_ref())
    if rc != 0 or not out.strip():
        return None, {}
    tip = out.strip()
    rc, blob, _ = _claims_git("show", f"{tip}:{CLAIMS_FILE}")
    try:
        data = json.loads(blob) if rc == 0 else {}
    except Exception:
        data = {}
    return tip, _claims_clean(data if isinstance(data, dict) else {})


def claims_fetch():
    """Fetches the remote ref. {ok, offline, tasks, tip, remote}. Offline: ok False,
    tasks/tip = last local view (stale information, never blocking)."""
    ref, remote = _claims_ref(), _claims_remote()
    rc, _, err = _claims_git("fetch", "--quiet", remote, f"+{ref}:{ref}") if remote else (1, "", "")
    if rc != 0:
        if "couldn't find remote ref" in err or "could not find remote ref" in err:
            return {"ok": True, "offline": False, "tasks": {}, "tip": None, "remote": remote}  # nobody has published anything yet
        tip, tasks = _claims_local()
        warning = {} if remote else {"warning": f"`{_claims_remote_name()}` is not a git remote of this clone: "
                                                "remote claims not checked, nothing published"}
        return {"ok": False, "offline": True, "tasks": tasks, "tip": tip, "remote": remote, **warning}
    tip, tasks = _claims_local()
    return {"ok": True, "offline": False, "tasks": tasks, "tip": tip, "remote": remote}


def _claims_ref():
    """Ref carrying the claims. `claims_ref` (CREW_CONFIG.md) allows falling back to a `refs/heads/crew-*`
    branch if the server rejects custom refs. Confined to `refs/crew/*` or
    `refs/heads/crew-*`: never `main` (the config file is versioned). Invalid = default."""
    ref = _claims_config().get("claims_ref", "")
    return ref if _CLAIMS_REF_RE.fullmatch(ref) else CLAIMS_REF


def _claims_remote_name():
    return _claims_config().get("claims_remote", "") or "origin"


def _claims_remote():
    """The configured remote, None if this clone has none of that name. The setting comes with the project: an address, a
    folder or a git option in it is never used, and nothing is sent to another remote instead."""
    name = _claims_remote_name()
    return name if name in _claims_git("remote")[1].splitlines() else None


def _claims_parse_ts(value):
    try:
        ts = datetime.datetime.fromisoformat(value)
    except Exception:
        return None
    return ts if ts.tzinfo else ts.replace(tzinfo=datetime.timezone.utc)


def _claims_to_todo(e):
    """Entry returned to the `todo` queue (released or expired), body and title kept."""
    return {**e, "status": "todo", "owner": None, "session": None, "batch": None, "branch": None}


def _claims_expire(tasks, now):
    """Copy of `tasks` where claims older than CLAIMS_TTL are released:
    back to `todo` if the entry has a body, removed otherwise."""
    out = {}
    for slug, e in tasks.items():
        ts = _claims_parse_ts(e.get("ts")) if e.get("status") == "current" else None
        if ts is not None and now - ts > CLAIMS_TTL:
            if not e.get("body"):
                continue
            e = _claims_to_todo(e)
        out[slug] = e
    return out


def _claims_commit(tasks, parent, message):
    blob = json.dumps(tasks, ensure_ascii=False, indent=1, sort_keys=True).encode("utf-8")
    rc, sha, _ = _claims_git("hash-object", "-w", "--stdin", input_bytes=blob)
    if rc != 0:
        return None
    rc, tree, _ = _claims_git("mktree", input_bytes=f"100644 blob {sha.strip()}\t{CLAIMS_FILE}\n".encode())
    if rc != 0:
        return None
    me = _claims_identity()
    env = {**os.environ, "GIT_AUTHOR_NAME": me, "GIT_AUTHOR_EMAIL": me,
           "GIT_COMMITTER_NAME": me, "GIT_COMMITTER_EMAIL": me}
    args = ["commit-tree", tree.strip(), "-m", message] + (["-p", parent] if parent else [])
    rc, commit, _ = _claims_git(*args, env=env)
    return commit.strip() if rc == 0 and commit.strip() else None


_CLAIMS_NOOP = object()


def _claims_mutate(fn, message):
    """CAS loop: fetch -> `fn(tasks)` (mutates; returns None = write, str = refusal,
    _CLAIMS_NOOP = nothing to write) -> commit -> push with lease on the tip read.
    Push refused (someone wrote in the meantime): we refetch and revalidate.
    Offline: `ok True` + `offline True` + `warning` (soft mode, NOTHING is published:
    callers read `offline`, never only `ok`)."""
    ref = _claims_ref()
    for _ in range(CLAIMS_RETRIES):
        f = claims_fetch()
        if not f["ok"]:
            return {"ok": True, "offline": True, "warning": f.get("warning") or "offline: remote claims not checked, "
                    "action not published (best-effort)"}
        tasks = _claims_expire(f["tasks"], _claims_now())
        verdict = fn(tasks)
        if verdict is _CLAIMS_NOOP:
            return {"ok": True}
        if verdict is not None:
            return {"ok": False, "reason": verdict}
        commit = _claims_commit(tasks, f["tip"], message)
        if not commit:
            return {"ok": False, "reason": "cannot write the ref (git)"}
        rc, _, _ = _claims_git("push", "--quiet", f"--force-with-lease={ref}:{f['tip'] or ''}",
                               f["remote"], f"{commit}:{ref}")
        if rc == 0:
            _claims_git("update-ref", ref, commit)
            return {"ok": True}
    return {"ok": False, "reason": f"conflict: push rejected after {CLAIMS_RETRIES} attempts (retry)"}


def _claims_zone_clash(zone_a, zone_b):
    return any(_path_overlaps(a, b) for a in zone_a or [] for b in zone_b or [])


def _claims_op(slug, message, fn):
    """Single entry point for writes: validates the slug once, then runs the CAS loop."""
    if not _claims_valid_slug(slug):
        return {"ok": False, "reason": "invalid slug"}
    return _claims_mutate(fn, message)


def claims_claim(slug, session, batch, zone, branch):
    me, zone = _claims_identity(), list(zone or [])

    def fn(tasks):
        e = tasks.get(slug) or {}
        if _claimed_by_other(e, me):
            return f"already taken by {e['owner']} ({e.get('batch') or 'unknown batch'})"
        for other, oe in tasks.items():
            if other != slug and _claimed_by_other(oe, me) \
                    and _claims_zone_clash(zone, oe.get("zone")):
                return f"zone overlaps the claim of {oe['owner']} on {other}"
        tasks[slug] = {**e, "status": "current", "owner": me, "session": session, "batch": batch,
                       "zone": zone or e.get("zone") or [], "branch": branch,
                       "ts": _claims_now().isoformat(timespec="seconds")}
        return None

    return _claims_op(slug, f"claim {slug}", fn)


def claims_release(slug, done=False):
    me = _claims_identity()

    def fn(tasks):
        e = tasks.get(slug)
        if e is None:
            return _CLAIMS_NOOP
        if e.get("owner") not in (None, me):
            return f"claim of {e['owner']}: release refused"
        if done or not e.get("body"):
            del tasks[slug]
        else:
            tasks[slug] = _claims_to_todo(e)
        return None

    return _claims_op(slug, f"{'close' if done else 'release'} {slug}", fn)


def claims_publish(slug, title, zone, body):
    me, zone = _claims_identity(), list(zone or [])

    def fn(tasks):
        e = tasks.get(slug)
        if e is not None:
            if e.get("author") not in (None, me):
                return _CLAIMS_NOOP if e.get("body") == body else \
                    f"existing entry by {e['author']}: modification by another dev refused"
            if _claimed_by_other(e, me):
                return f"already taken by {e['owner']}: modification refused"
        base = e or {"status": "todo", "owner": None}
        tasks[slug] = {**base, "title": title, "zone": zone, "body": body, "author": me,
                       "ts": base.get("ts") or _claims_now().isoformat(timespec="seconds")}
        return None

    return _claims_op(slug, f"publish {slug}", fn)


def _claims_tokens(title):
    s = re.sub(r"[^a-z0-9 ]+", " ", (title or "").lower().translate(str.maketrans("àâäéèêëîïôöùûüç", "aaaeeeeiioouuuc")))
    return {t for t in s.split() if len(t) >= 3 and t not in _CLAIMS_STOPWORDS}


def claims_check_dup(title, zone):
    """Nearby open entries (overlapping zone OR >= 2 significant words
    in common, >= 60 % of the shorter title). Reads the local ref: no network."""
    mine = _claims_tokens(title)
    out = []
    for slug, e in sorted(_claims_local()[1].items()):
        theirs = _claims_tokens(e.get("title"))
        common = mine & theirs
        by_title = len(common) >= 2 and len(common) / max(1, min(len(mine), len(theirs))) >= 0.6
        by_zone = _claims_zone_clash(list(zone or []), e.get("zone"))
        if by_title or by_zone:
            out.append({"slug": slug, "title": e.get("title"), "owner": e.get("owner") or e.get("author"),
                        "reason": "similar title" if by_title else "overlapping zone"})
    return out


def _claims_local_path(slug):
    """Local path of the task (TODO / CURRENT_TASKS / PAUSED) or None."""
    return next((DIRS[d] / slug for d in ("TODO", "CURRENT_TASKS", "PAUSED") if (DIRS[d] / slug).exists()), None)


def claims_materialize(slug):
    if not _claims_valid_slug(slug):
        return {"ok": False, "reason": "invalid slug"}
    existing = _claims_local_path(slug)
    if existing:
        return {"ok": True, "path": str(existing), "exists": True}
    e = _claims_local()[1].get(slug)
    if e is None or not e.get("body"):
        e = claims_fetch()["tasks"].get(slug)       # missing from the local view: a single fetch, not systematic
    if e is None or not e.get("body"):
        return {"ok": False, "reason": f"`{slug}` not found in the remote claims"}
    target = DIRS["TODO"] / slug
    if target.resolve().parent != DIRS["TODO"].resolve():
        return {"ok": False, "reason": "path outside crew/TODO refused"}
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        with open(target, "x", encoding="utf-8", newline="\n") as fh:  # "x": never overwrites
            fh.write(e["body"])
    except FileExistsError:
        return {"ok": True, "path": str(target), "exists": True}
    return {"ok": True, "path": str(target), "exists": False}


def _claims_ref_on_disk():
    """Does the claims ref exist here? Reads the filesystem only
    (no subprocess): called by the Stop hook on EVERY project, solo ones included."""
    try:
        ref = _claims_ref()
        git = MAIN_ROOT / ".git"
        if git.joinpath(*ref.split("/")).is_file():
            return True
        packed = git / "packed-refs"
        return packed.is_file() and ref.encode() in packed.read_bytes()
    except Exception:
        return False


def check_claims_optin():
    """Warns (non-blocking) if claims exist in the repo but
    `remote_claims` is not enabled: this dev is then not protected from duplicates."""
    if claims_enabled() or not _claims_ref_on_disk():
        return []
    return ["[claims] `refs/crew/claims` exists in this repo but `remote_claims : true` is missing from "
            "crew/CLAUDE_CONTEXT/CREW_CONFIG.md: you are not protected from tasks taken by other devs."]


def claims_board(refresh=False):
    """READ-ONLY Kanban view of the claims for the dashboard: `todo` /
    `current` columns. `refresh=True` does a fetch (network); otherwise reads the local ref.
    Expired claims (> TTL) stay displayed but marked `expired`."""
    empty = {"enabled": False, "offline": False, "me": None, "columns": {"todo": [], "current": []}}
    if not claims_enabled():
        return empty
    offline = False
    if refresh:
        f = claims_fetch()
        tasks, offline = f["tasks"], not f["ok"]
    else:
        tasks = _claims_local()[1]
    now, me = _claims_now(), _claims_identity()
    cols = {"todo": [], "current": []}
    for slug, e in sorted(tasks.items()):
        current = e.get("status") == "current"
        ts = _claims_parse_ts(e.get("ts")) if current else None
        age = max(0, int((now - ts).total_seconds() // 60)) if ts else None
        cols["current" if current else "todo"].append({
            "slug": slug, "title": e.get("title") or slug, "owner": e.get("owner") or e.get("author"),
            "mine": e.get("owner") == me, "batch": e.get("batch"), "zone": e.get("zone") or [],
            "branch": e.get("branch"), "age_minutes": age,
            "expired": age is not None and age > CLAIMS_TTL.total_seconds() // 60})
    return {**empty, "enabled": True, "offline": offline, "me": me, "columns": cols}


def claims_remote_view():
    """Claims view for next-task: (warning, claims_of_others, remote_todos).
    `claims_of_others` = {slug: entry} for the active claims of OTHER devs."""
    me = _claims_identity()
    f = claims_fetch()
    tasks = _claims_expire(f["tasks"], _claims_now())
    warning = None if f["ok"] else f.get("warning") or "remote claims not checked (offline or remote unreachable)"
    others = {s: e for s, e in tasks.items() if _claimed_by_other(e, me)}
    local = active_task_slugs()
    todo = [{"slug": s, "title": e.get("title"), "zone": e.get("zone")} for s, e in sorted(tasks.items())
            if e.get("status") == "todo" and s not in local]
    return warning, others, todo


def claims_cli(argv):
    """`crew_hook.py claims <fetch|claim|release|publish|check-dup|materialize|list> ...`"""
    if not argv:
        return {"ok": False, "reason": "usage: claims fetch|claim|release|publish|check-dup|materialize|list"}
    if not claims_enabled():
        return {"ok": False, "disabled": True, "reason": "remote_claims disabled (crew/CLAUDE_CONTEXT/CREW_CONFIG.md)"}
    sub, rest = argv[0], argv[1:]
    opts, pos, i = {}, [], 0
    while i < len(rest):
        if rest[i].startswith("--"):
            key = rest[i][2:]
            if key == "done":
                opts[key], i = True, i + 1
            else:
                opts[key], i = (rest[i + 1] if i + 1 < len(rest) else ""), i + 2
        else:
            pos.append(rest[i])
            i += 1
    zone = [z for z in (opts.get("zone") or "").split(",") if z]
    slug = pos[0] if pos else ""
    if sub == "fetch":
        f = claims_fetch()
        return {"ok": f["ok"], "offline": f["offline"], "tasks": f["tasks"]}
    if sub == "list":
        return {"ok": True, "tasks": _claims_expire(_claims_local()[1], _claims_now())}
    if sub == "check-dup":
        return {"ok": True, "duplicates": claims_check_dup(opts.get("title", ""), zone)}
    if not slug:
        return {"ok": False, "reason": f"`claims {sub}`: slug required"}
    if sub == "claim":
        return claims_claim(slug, opts.get("session") or os.environ.get("CLAUDE_CODE_SESSION_ID"),
                            opts.get("batch"), zone, opts.get("branch"))
    if sub == "release":
        return claims_release(slug, done=bool(opts.get("done")))
    if sub == "publish":
        try:
            body = pathlib.Path(opts["body-file"]).read_text(encoding="utf-8-sig")  # without any BOM
        except Exception:
            return {"ok": False, "reason": "--body-file unreadable"}
        return claims_publish(slug, opts.get("title", slug), zone, body)
    if sub == "materialize":
        return claims_materialize(slug)
    return {"ok": False, "reason": f"unknown subcommand: {sub}"}


def _config_set(key, value):
    """Set `key : value` in CREW_CONFIG.md (a single line, the rest is kept);
    value=None removes the key. Atomic write."""
    if not has_project():
        raise NoProject
    path = CTX / CLAIMS_CONFIG
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        lines = []
    pat, out, done = re.compile(rf"^\s*{re.escape(key)}\s*[:=]"), [], False
    for ln in lines:
        if pat.match(ln):
            if value is not None and not done:
                out.append(f"{key} : {value}")
                done = True
            continue
        out.append(ln)
    if value is not None and not done:
        out.append(f"{key} : {value}")
    path.parent.mkdir(parents=True, exist_ok=True)
    _write_atomic(path, "\n".join(out) + "\n")


def _collab_people(ignored):
    """[{name, tasks, me}] sorted by task count: `ignored` (open tasks only, per owner), other devs' remote claims
    (local view, no network) and my own current / paused tasks."""
    me, slugs = _collab_name(), {}
    for slug, who in ignored.items():
        slugs.setdefault(who or _UNASSIGNED, set()).add(slug)
    if claims_enabled():
        for slug, e in _claims_expire(_claims_local()[1], _claims_now()).items():
            who = e.get("owner") or e.get("author")
            if who and slug not in ignored:
                slugs.setdefault(who, set()).add(slug)
    if me:
        mine = set(_task_names(DIRS["CURRENT_TASKS"])) | set(_task_names(DIRS["PAUSED"]))
        mine -= {s for who, v in slugs.items() if not _same_person(who, me) for s in v}  # started by them
        key = next((k for k in slugs if _same_person(k, me)), me)
        slugs[key] = slugs.get(key, set()) | mine
    people = [{"name": k, "tasks": len(v), "me": _same_person(k, me)} for k, v in slugs.items() if v]
    return sorted(people, key=lambda x: (-x["tasks"], x["name"]))


def _collab_sync():
    """Reconciles the local view after a pull: fetches the claims (`git pull` never does), then sets aside
    every task whose owner is known and is not me, and releases those proven mine (a live claim, else the
    file mention). The claim author only fills a task that has no owner yet: it never overrides a hand-set
    entry. Unlike `ignore snapshot`, a TODO with no known owner is left alone (`unmarked`): it may be a
    task I just wrote."""
    if not claims_enabled():
        return {"ok": False, "disabled": True, "reason": "collab mode is off (/crew-collab on)"}
    f = claims_fetch()
    tasks, me = _claims_expire(f["tasks"], _claims_now()), _claims_identity()
    before = _read_ignored()
    store, unmarked = dict(before), []
    for folder in ("TODO", "CURRENT_TASKS", "PAUSED"):  # started tasks too: they must not count as mine
        for slug in _task_names(DIRS[folder]):
            proof, hint = _owner_evidence(slug, tasks.get(slug), folder)
            if not proof and slug in store and (store[slug] or _same_person(hint, me)):
                continue  # existing entry: only proof overrides it
            who = proof or hint
            if _same_person(who, me):
                store.pop(slug, None)
            elif who:
                store[slug] = who
            elif folder == "TODO" and slug not in store:
                unmarked.append(slug)
    if store != before:
        _write_ignored(store)
    return {"ok": True, "offline": f["offline"], "added": sorted(set(store) - set(before)),
            "released": sorted(set(before) - set(store)), "unmarked": unmarked,
            "people": _collab_people(_open_ignored(store))}


@_says_why_not_written
def collab_cli(argv):
    """`crew_hook.py collab <on --name <name>|off|status|sync>`: team mode, switched by `/crew-collab`.
    `on` sets `remote_claims : true` + `collab_name` (the name owning your claims);
    `off` returns to the base form (claims off, name removed, ignore list deleted)."""
    try:
        opts, _ = _opts(argv[1:], {"name"}) if argv else ({}, [])
    except ValueError as e:
        return {"ok": False, "reason": str(e)}
    sub = argv[0] if argv else None
    if sub == "on":
        if not _valid_person_name(opts.get("name")):
            return {"ok": False, "reason": "`collab on`: --name required (1-60 chars: letters, digits, space . @ - _)"}
        name = opts["name"].strip()
        _config_set("remote_claims", "true")
        _config_set("collab_name", name)
        out = {"ok": True, "collab": True, "name": name}
        if _claims_remote() is None:
            out["warning"] = f"git remote `{_claims_remote_name()}` not found: claims run in soft mode (nothing is published)"
        return out
    if sub == "off":
        _config_set("remote_claims", "false")
        _config_set("collab_name", None)
        ignore_cli(["off"])
        return {"ok": True, "collab": False}
    if sub == "status":
        ignored = _open_ignored(_read_ignored())
        return {"ok": True, "collab": claims_enabled(), "name": _collab_name(),
                "ignored": len(ignored), "people": _collab_people(ignored)}
    if sub == "sync":
        return _collab_sync()
    return {"ok": False, "reason": "usage: collab on --name <name>|off|status|sync"}


# --- close <slug> --phase pre: deterministic facts for /crew-close-task steps 2-4 ---

CLOSE_QUICK_MAX = 50    # code/prompt lines: < 50 quick, >= 50 standard
CLOSE_DEEP_MIN = 400    # > 400 code/prompt lines -> deep
_SENSITIVE_PATH_RE = re.compile(  # one rule table: hook/engine scripts, CI, settings, auth/secrets/payments/migrations
    r"(^|/)(hooks|scripts)/|^crew/.+\.py$|(^|/)\.github/workflows/|(^|/)\.gitlab-ci\.yml$"
    r"|(^|/)settings(\.local)?\.json$|(^|/)\.claude/settings"
    r"|(^|[/_.-])(auth|authn|authz|oauth\w*|secrets?|credentials?|crypto|encrypt\w*|payments?|migrations?)([/_.\-]|$)",
    re.IGNORECASE)
_DEPENDENCY_RE = re.compile(
    r"(^|/)(package(-lock)?\.json|pnpm-lock\.yaml|yarn\.lock|requirements[^/]*\.txt|pyproject\.toml|poetry\.lock"
    r"|Cargo\.(toml|lock)|go\.(mod|sum)|Gemfile(\.lock)?|composer\.(json|lock))$")
_TEST_RE = re.compile(r"(^|/)(tests?|__tests__|spec)/|(^|/)test_[^/]*$|_test\.[^/.]+$|\.(test|spec)\.[^/.]+$")
_PROMPT_MD_RE = re.compile(
    r"(^|/)(\.claude/)?(skills|agents|commands)/|^crew/CLAUDE_CONTEXT/|(^|/)(CLAUDE|AGENTS)\.md$")
_BOOKKEEPING_RE = re.compile(
    r"^crew/(CURRENT_TASKS|TODO|PAUSED|PROBLEMS|ICEBOX|TESTS)/|^crew/CLAUDE_BATCH\.md$"
    r"|^crew/CLAUDE_CONTEXT/(HISTOR(Y|IQUE)(_ARCHIVE)?|TASK_CHANGELOG|CHANGELOG_TACHES|BATCH_LOCKS)\.md$|(^|/)INDEX\.md$")
_LOCKFILE_RE = re.compile(r"(^|/)[^/]*(-lock\.json|\.lock|\.lockb|\.sum)$")  # generated: never counted as code
_SIZE_RANK = {"quick": 0, "standard": 1, "deep": 2}
_SIZE_RISK = {"quick": "R1", "standard": "R2", "deep": "R4"}  # risk level a size stands for
_CODE_EXT = {".py", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".sh", ".ps1", ".go", ".rs", ".java", ".kt", ".swift",
             ".rb", ".php", ".c", ".h", ".cpp", ".cs", ".sql", ".css", ".scss", ".html", ".vue", ".svelte", ".json",
             ".yml", ".yaml", ".toml", ".dart", ".lua"}


def _git_out(*args):
    """stdout of a git command run in ROOT, None on any failure."""
    try:  # quotePath=false: raw non-ASCII paths; optional locks off: strictly read-only
        r = subprocess.run(["git", "-c", "core.quotePath=false", *args], cwd=str(ROOT), capture_output=True,
                           text=True, encoding="utf-8", errors="replace", stdin=subprocess.DEVNULL, timeout=60,
                           env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"})
    except Exception:
        return None
    return r.stdout if r.returncode == 0 else None


def _close_base():
    """Diff base of the task: merge-base of HEAD with main (then master, origin/main, origin/master);
    None when git is fine but no such branch exists."""
    for ref in ("main", "master", "origin/main", "origin/master"):
        mb = _git_out("merge-base", "HEAD", ref)
        if mb and mb.strip():
            return mb.strip()
    return None


def _close_changes(base):
    """{path: lines added+removed} of the work since `base` (committed + staged + unstaged + untracked);
    without base, the uncommitted work against HEAD. None when git is unusable."""
    ref = base or "HEAD"
    num = _git_out("diff", "--numstat", "--no-renames", ref, "--")
    if num is None:
        return None
    changes = {}
    for line in num.splitlines():
        a, _, rest = line.partition("\t")
        d, _, path = rest.partition("\t")
        changes[path.strip()] = (int(a) if a.isdigit() else 0) + (int(d) if d.isdigit() else 0)
    for path in (_git_out("ls-files", "-o", "--exclude-standard") or "").splitlines():
        n = 0
        if _close_kind(path) in ("code", "prompt"):  # never read untracked binaries / build output
            try:
                n = len((ROOT / path).read_text(encoding="utf-8", errors="replace").splitlines())
            except Exception:
                pass
        changes[path] = n
    return changes


def _close_kind(path):
    """'bookkeeping' | 'test' | 'prompt' | 'doc' | 'code' | 'other' of a changed path."""
    if _BOOKKEEPING_RE.search(path):
        return "bookkeeping"
    if _TEST_RE.search(path):
        return "test"
    ext = pathlib.PurePosixPath(path).suffix.lower()
    if ext in (".md", ".mdx", ".txt", ".rst"):
        return "prompt" if _PROMPT_MD_RE.search(path) else "doc"
    if _LOCKFILE_RE.search(path):
        return "other"  # generated, not hand-written code
    return "code" if ext in _CODE_EXT else "other"


def _is_sensitive(path, kind=None):
    """Docs and bookkeeping are never sensitive (the spec excludes them from the size)."""
    if (kind or _close_kind(path)) in ("doc", "bookkeeping"):
        return False
    return bool(_SENSITIVE_PATH_RE.search(path))


def _fmt_list(paths, cap=5):
    return ", ".join(paths[:cap]) + (" ..." if len(paths) > cap else "")


def _close_size(changes):
    """Pure size floor of {path: lines}: (size, code_lines, reasons, files without bookkeeping).
    Each rule yields a (level, reason); the size is the highest level, so a floor never goes down."""
    kinds = {f: _close_kind(f) for f in changes}
    files = sorted(f for f in changes if kinds[f] != "bookkeeping")
    code_lines = sum(changes[f] for f in files if kinds[f] in ("code", "prompt"))
    rules = []
    if code_lines >= CLOSE_QUICK_MAX:
        rules.append(("standard", f"{code_lines} code/prompt lines >= {CLOSE_QUICK_MAX}"))
    prompts = [f for f in files if kinds[f] == "prompt"]
    if prompts:
        rules.append(("standard", "prompt file changed: " + _fmt_list(prompts)))
    deps = [f for f in files if _DEPENDENCY_RE.search(f)]
    if deps:
        rules.append(("standard", "dependency manifest: " + _fmt_list(deps)))
    if code_lines > CLOSE_DEEP_MIN:
        rules.append(("deep", f"{code_lines} code/prompt lines > {CLOSE_DEEP_MIN}"))
    sens = [f for f in files if _is_sensitive(f, kinds[f])]
    if sens:
        rules.append(("deep", "sensitive path: " + _fmt_list(sens)))
    size = max((lvl for lvl, _ in rules), key=_SIZE_RANK.get, default="quick")
    return size, code_lines, [why for _, why in rules], files


def _reviewer_agent(root, plugin_agents):
    """subagent_type of the reviewer: the project's own `.claude/agents/reviewer.md` wins, then the
    plugin copy, else `general-purpose` (heavy base context, last resort)."""
    if (pathlib.Path(root) / ".claude" / "agents" / "reviewer.md").is_file():
        return "reviewer"
    if plugin_agents and (pathlib.Path(plugin_agents) / "reviewer.md").is_file():
        return "crew-mates:reviewer"
    return "general-purpose"


def _plugin_agents_dir():
    here = pathlib.Path(__file__).resolve()
    return here.parent.parent / "agents" if here.parent.name == "scripts" else None


def _find_current_task(name):
    """crew/CURRENT_TASKS/<name> in this checkout, else in the main one (batch worktree), else None."""
    for base in (ROOT, MAIN_ROOT):
        p = base / "crew" / "CURRENT_TASKS" / name
        if p.is_file():
            return p
    return None


def _close_risk(risk, changes, size, get_diff, name, text):
    """Risk level and what it raises. `risk`: module crewlib/risk.py; without it (None), or if it fails, the
    size rules alone decide, as before it existed, and the reason says so."""
    try:
        if risk is None:
            raise ImportError("crewlib/risk.py is missing")
        return risk.review(changes, size, get_diff, name, text)
    except Exception as e:
        return {"level": None, "depth": None, "raised": [], "reasons": [
            f"risk not assessed, size rules only: {type(e).__name__}: {e}"]}


def _close_evidence(contracts, level, size, text):
    """Evidence of the task against its `Profile:` (module crewlib/contracts.py). Never fails the pre-phase: what
    cannot be checked does not block. `level` None (risk not assessed): taken from the size."""
    try:
        if contracts is None:
            raise ImportError("crewlib/contracts.py is missing")
        return contracts.evaluate(text, level or _SIZE_RISK[size])
    except Exception as e:
        return {"required": [], "missing": [], "failed": [], "blocking": False,
                "warnings": [f"evidence not checked: {type(e).__name__}: {e}"]}


def _close_route(route, level, size, name, text):
    """Reviewer's model and effort (module crewlib/route.py), None when `size` asks for no subagent. The size counts
    as much as the risk: it may be deep for another reason. Without advice these keys are absent, the size table of the
    skill then applies."""
    try:
        if route is None:
            raise ImportError("crewlib/route.py is missing")
        treated = level if level and size == "quick" else max(level or "R0", _SIZE_RISK[size])
        advice = route.advise("review", treated, name, text=text)
        why = [f"size {size}: treated as {treated}"] if treated != level else []
        if advice["strategy"] != "subagent":  # the lines of the task have nothing to apply to
            return {"review_model": None, "review_effort": None, "review_source": "advice", "review_why": [*why, advice["why"][0]]}
        return {"review_model": advice["model"], "review_effort": advice["effort"], "review_source": advice["source"],
                "review_why": [*why, *advice["why"]]}
    except Exception as e:
        return {"review_why": [f"model not advised, use the size table: {type(e).__name__}: {e}"]}


def close_pre(slug, base=None):
    """Read-only facts for /crew-close-task steps 2-4: unticked actions, size FLOOR
    (quick/standard/deep, the model may raise it, never lower it), risk, evidence, zone cross-check, reviewer agent
    and its model.
    `base`: explicit diff base (a batch branch carries earlier tasks' commits; default = merge-base with main)."""
    name = slug if slug.endswith(".md") else slug + ".md"
    path = _find_current_task(name)
    if path is None:
        return {"ok": False, "error": f"no task {name} in crew/CURRENT_TASKS"}
    text = path.read_text(encoding="utf-8", errors="replace")
    unticked = [m.group(1).strip() for m in re.finditer(r"^\s*[-*]\s*\[ \]\s*(.+?)\s*$", text, re.MULTILINE)]
    zone = _task_zone(name, text)
    explicit = bool(base)
    if explicit:  # also fails outside a git repo
        sha = "" if base.startswith("-") else (_git_out("rev-parse", "--verify", "-q", "--end-of-options", base + "^{commit}") or "").strip()
        if not sha:
            return {"ok": False, "error": f"unknown --base ref: {base}"}
        base = sha
    else:
        base = _close_base()
    risk_module = _crewlib("risk")
    try:
        get_diff = risk_module.start_diff(base)
    except Exception:
        get_diff = None  # `review` says that the content was not read
    changes = _close_changes(base)
    if changes is None:
        size, code_lines, files, reasons = "standard", 0, [], ["no-git: diff unavailable, standard floor"]
    else:
        size, code_lines, reasons, files = _close_size(changes)
        if base is None:
            reasons.append("no-base: no main/master branch, diff = uncommitted work against HEAD")
        elif not explicit and base == (_git_out("rev-parse", "HEAD") or "").strip():
            reasons.append("base == HEAD: work committed on the base branch is not seen, rerun with --base <ref>")
    risk = _close_risk(risk_module, changes, size, get_diff, name, text)
    if risk["raised"]:
        size = risk["depth"]
        reasons += risk["raised"]
    in_zone = [f for f in files if any(_path_overlaps(f, z) for z in zone)]
    outside = [f for f in files if f not in in_zone] if zone else []
    return {"ok": True, "task": name, "unticked": unticked, "size": size, "code_lines": code_lines,
            "reasons": reasons, "risk": risk["level"], "risk_reasons": risk["reasons"],
            "evidence": _close_evidence(_crewlib("contracts"), risk["level"], size, text),
            "base": base, "zone": zone, "files_in_zone": in_zone,
            "files_outside_zone": outside, "reviewer": _reviewer_agent(ROOT, _plugin_agents_dir()),
            **_close_route(_crewlib("route"), risk["level"], size, name, text)}


def _git_run(cwd, *args):
    """(returncode, stdout, stderr) of a git command in `cwd`; never raises."""
    try:
        r = subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True, encoding="utf-8",
                           errors="replace", stdin=subprocess.DEVNULL, timeout=120)
    except Exception as e:
        return 1, "", str(e) if shutil.which("git") else "Git not found: install it or add it to PATH"
    return r.returncode, r.stdout.strip(), r.stderr.strip()


def close_post(slug):
    """`close <slug> --phase post`: /crew-close-task step 6, integrate the batch worktree once the batch is done.
    Other tasks of the batch still in CURRENT_TASKS/ or PAUSED/ -> nothing touched. Else: `git rebase <main>` in
    the worktree, ff-merge into the main checkout, `worktree remove`, `branch -d`. A conflict aborts the rebase
    and lists the files; a dirty worktree or main checkout is refused before any git write (never half-done).
    JSON: {ok, integrated, task, batch, branch, worktree, remaining[], conflicts[], reason}."""
    name = slug if slug.endswith(".md") else slug + ".md"
    section = find_section_for(name, load_sections())
    if section is None:
        return {"ok": False, "integrated": False, "reason": f"`{name}` is in no batch of CLAUDE_BATCH.md"}
    wt_rel, branch = _worktree_paths_for(section["header"])
    out = {"ok": True, "integrated": False, "task": name, "batch": _batch_key(section["header"]),
           "branch": branch, "worktree": None, "remaining": [], "conflicts": []}
    wt = _worktree_for_branch(branch)
    # an untracked/ignored sibling task can live in only one checkout (plain move in ROOT): look in all of them
    bases = {ROOT, MAIN_ROOT, *([pathlib.Path(wt)] if wt else [])}
    remaining = sorted(s for s in section["slugs"] if s != name
                       and any((b / "crew" / d / s).is_file() for b in bases for d in ("CURRENT_TASKS", "PAUSED")))
    if remaining:
        return {**out, "remaining": remaining, "reason": "other tasks of the batch are still open: worktree kept"}
    if not wt:
        return {**out, "reason": "no worktree on this batch's branch: nothing to integrate"}
    out["worktree"] = wt

    def refuse(reason, **extra):
        return {**out, "ok": False, "reason": reason, **extra}
    main = next((b for b in ("main", "master")
                 if _git_run(MAIN_ROOT, "rev-parse", "--verify", "--quiet", f"refs/heads/{b}")[0] == 0), None)
    if main is None:
        return refuse("no main/master branch to integrate into")
    if _git_run(MAIN_ROOT, "symbolic-ref", "--short", "HEAD")[1] != main:
        return refuse(f"the main checkout is not on `{main}`: switch it back, then rerun")
    wt_path = pathlib.Path(wt).resolve()
    cwd = pathlib.Path.cwd().resolve()
    if cwd == wt_path or wt_path in cwd.parents:
        return refuse("the shell is inside the worktree (it cannot be removed from there, Windows): "
                      "cd to the main checkout and rerun with CLAUDE_PROJECT_DIR set to it")
    # untracked files too: `git worktree remove` refuses them AFTER the merge, a half-done state. The main
    # checkout is not checked: its crew bookkeeping is routinely dirty, `--ff-only` says if it matters.
    rc, status, _ = _git_run(wt, "status", "--porcelain")
    if rc != 0 or status:
        return refuse("the worktree has uncommitted or untracked files: commit, stash or remove them, then rerun")
    rc, _, err = _git_run(wt, "rebase", main)
    if rc != 0:
        _, files, _ = _git_run(wt, "diff", "--name-only", "--diff-filter=U")
        conflicts = sorted(f for f in files.splitlines() if f)
        aborted = _git_run(wt, "rebase", "--abort")[0] == 0
        why = ("rebase conflict" if conflicts else "rebase failed") + (
            ": aborted, worktree and branch left intact for manual resolution" if aborted
            else f": `git rebase --abort` ALSO failed, run it by hand in {wt}")
        return refuse(why, conflicts=conflicts, detail=err[:300])
    rc, _, err = _git_run(MAIN_ROOT, "merge", "--ff-only", branch)
    if rc != 0:
        return refuse("fast-forward merge into main failed: worktree and branch kept", detail=err[:300])
    rc, _, err = _git_run(MAIN_ROOT, "worktree", "remove", wt)
    if rc != 0:
        return {**out, "integrated": True, "warnings": ["merged, but `worktree remove` failed: " + err[:300]]}
    rc, _, err = _git_run(MAIN_ROOT, "branch", "-d", branch)
    if rc != 0:
        return {**out, "integrated": True, "warnings": ["merged, but `branch -d` failed: " + err[:300]]}
    return {**out, "integrated": True}


def close_cli(argv):
    try:
        opts, pos = _opts(argv, {"phase", "base"})
    except ValueError as e:
        return {"ok": False, "error": str(e)}
    phase = opts.get("phase")
    if len(pos) != 1 or phase not in ("pre", "post"):
        return {"ok": False, "error": "usage: close <task-slug> --phase pre [--base <ref>] | --phase post"}
    if phase == "post":
        return close_post(pos[0])
    out = close_pre(pos[0], opts.get("base"))
    if "review_model" in out:
        advice = {k: out[f"review_{k}"] for k in ("model", "effort", "source")}
        _record_route(out["task"], {"phase": "review", "risk": out["risk"], **advice}, os.environ.get("CLAUDE_CODE_SESSION_ID"))
    return out


def _zone_collision(section, slug, locks, session_id, sections):
    """Reason when the batch zone of `slug` overlaps a zone locked by ANOTHER session
    (any batch: a same-batch zone held by someone else is a collision too), else None."""
    mine = section["zone_paths"]
    for zp, header, other, _ in _locked_zones_by_others(locks, session_id, sections):
        if any(_path_overlaps(x, zp) for x in mine):
            return (f"Zone collision — `{slug}` (zone of \"{section['header']}\") overlaps `{zp}` of the active batch "
                    f"\"{header}\" held by {_lock_holder(locks, other)}. Pick another batch.")
    return None


def _worktree_for_branch(branch):
    """Path of the worktree that has `branch` checked out, else None (`git worktree list --porcelain`)."""
    out = _git_out("worktree", "list", "--porcelain")
    cur, prunable = None, False
    for line in (out or "").splitlines():
        if line.startswith("worktree "):
            cur, prunable = line[9:].strip(), False
        elif line.startswith("prunable"):
            prunable = True
        elif line.startswith("branch ") and line[7:].strip() == f"refs/heads/{branch}":
            # a deleted directory is not a worktree to reuse: `_ensure_worktree` prunes it and re-adds
            return None if prunable or not pathlib.Path(cur).is_dir() else cur
    return None


def _ensure_worktree(wt_rel, branch):
    """Reuse the worktree holding `branch`, else create it (`git worktree add`: the existing branch, or a new
    one off main/master). Returns (path, reused, branch_created, error)."""
    found = _worktree_for_branch(branch)
    if found:
        code, index, _ = _git_run(found, "rev-parse", "--git-path", "index")
        if code or (pathlib.Path(found) / index).is_file():
            return found, True, False, None
        # written last: without it, a commit would record every file as deleted
        return None, False, False, (f"{found} is incomplete: Git is still creating this worktree, or was stopped before the end. "
                                    f'If no Git command is running and you have no work there: git worktree remove -f -f "{found}", '
                                    "then start again")
    path = (MAIN_ROOT / wt_rel).resolve()
    _git_out("worktree", "prune")  # drops entries whose directory is gone, so the branch is free again

    def has(ref):
        return _git_out("rev-parse", "--verify", "--quiet", f"refs/heads/{ref}") is not None
    created = not has(branch)
    args = [str(path), branch]
    if created:
        args = ["-b", branch, str(path), next((b for b in ("main", "master") if has(b)), "main")]
    code, out, err = _git_run(ROOT, "worktree", "add", *args)
    if code:  # nothing is undone: what is there may be complete, or the worktree of a parallel start
        return None, False, False, "git worktree add failed: " + (err or out)[:300]
    return path.as_posix(), False, created, None


def _move_task_file(slug, worktree):
    """TODO -> CURRENT_TASKS. A file tracked in the worktree's branch goes through `git mv` there (one
    rename in the batch history); otherwise (untracked/ignored, or absent from that branch) a plain move
    in ROOT. Already moved in the worktree (restart after a worktree-only move) = no-op.
    Returns an error or None."""
    src, dst = DIRS["TODO"] / slug, DIRS["CURRENT_TASKS"] / slug
    rel_src, rel_dst = f"crew/TODO/{slug}", f"crew/CURRENT_TASKS/{slug}"
    try:
        if worktree:
            wt = pathlib.Path(worktree)
            if (wt / rel_dst).is_file():
                return None
            if (wt / rel_src).is_file() and _git_tracked(rel_src, worktree):
                code, out, err = _git_run(worktree, "mv", rel_src, rel_dst)
                return "git mv failed: " + (err or out)[:300] if code else None
        dst.parent.mkdir(parents=True, exist_ok=True)
        os.replace(str(src), str(dst))
    except OSError as e:
        return f"move failed: {e}"
    return None


def _remove_task_from_session(locks, session_id, slug):
    """Drops `slug` from the session's tasks, and the session entry once it has none left."""
    info = locks.get("sessions", {}).get(session_id)
    if info and slug in info.get("tasks", []):
        info["tasks"].remove(slug)
        if not info["tasks"]:
            locks["sessions"].pop(session_id, None)


def _undo_start(slug, session_id, steps):
    """Undo of a `start_task` that holds the lock. If another claim relies on it (`starts`, see `_try_claim_lock`), only
    takes this one back. Else runs `steps` in reverse, outside the mutex (Git, network); meanwhile the lock belongs to
    `<session>:undo`, so every start in the batch is refused, this session's too.
    Returns False if the locks cannot be read or written. At the beginning nothing is undone: who relies on what is
    unknown. At the end the task stays locked until UNDO_TTL."""
    undoing, sections = f"{session_id}{UNDO_OWNER}", load_sections()
    with LocksMutex():
        locks = load_locks()
        starts = locks["sessions"].get(session_id, {}).get("starts", {})
        if starts.get(slug, 1) > 1:
            starts[slug] -= 1
            return save_locks(locks)
        _remove_task_from_session(locks, session_id, slug)
        if slug in _slug_session_map(locks):  # purged meanwhile, then taken by another session
            return True
        # already old: if this process is killed, the lock goes after UNDO_TTL
        _register_task_lock(slug, undoing, locks, datetime.datetime.now() - LOCK_TTL + UNDO_TTL, sections)
        if not save_locks(locks):
            return False
    try:
        for step in reversed(steps):
            step()
    finally:
        sections, active = load_sections(), active_task_slugs()
        with LocksMutex():
            locks = load_locks()
            _remove_task_from_session(locks, undoing, slug)
            freed = save_locks(locks)
            if freed:
                regen_batch_locks_md(sections, locks, active)
    return freed


def _remove_worktree(slug, worktree, branch=None):
    """Undo of a worktree created by `start_task` for `slug`, unless another task of the batch is locked: it uses it.
    `branch` only for a branch that call created (a pre-existing one keeps its commits)."""
    section, held = find_section_for(slug, load_sections()), _slug_session_map(load_locks())
    # `slug` is locked until the undo ends: if it is not there, the locks could not be read
    if section is None or slug not in held or held.keys() & section["slugs"] - {slug}:
        return
    _git_run(ROOT, "worktree", "remove", "--force", worktree)
    if branch:
        _git_run(ROOT, "branch", "-D", branch)


def _start_route(slug, session_id, worktree):
    """Advice for the implementation (module crewlib/route.py), None if there is none. Never fails a start.
    The task is read in the worktree first: when it is tracked, only that copy is up to date."""
    try:
        text = _read_task(pathlib.Path(worktree) / "crew" / "CURRENT_TASKS" / slug)
        advice = _crewlib("route").advise("implement", None, slug, text=text or None)
    except Exception:
        return None
    _record_route(slug, advice, session_id)
    return advice


def start_task(slug, session_id=None):
    """`crew_hook.py start <task>`: the whole /crew-start lock + claim + worktree + move in one call.
    Under LocksMutex (never through the PreToolUse pre-filter, a `git mv` run here does not
    match `*mv*CURRENT_TASKS*`): lock + batch-neighbour and zone collision checks BEFORE any git write,
    then the remote claim (opt-in), the worktree (reuse or create), and the TODO -> CURRENT_TASKS move.
    Resume (already in CURRENT_TASKS) = lock/claim refresh + worktree, no move. Any refusal undoes what
    this call added, except what the session already owned or a parallel start of it now uses.
    JSON: {ok, task, action, batch, worktree, worktree_reused, branch, claimed, warnings[], rename_hint, route}
    or {ok: false, reason}."""
    slug = slug if slug.endswith(".md") else slug + ".md"
    if not _claims_valid_slug(slug):
        return {"ok": False, "reason": f"invalid task slug: {slug}"}
    if not has_project():
        return {"ok": False, "reason": str(NoProject())}
    session_id = session_id or os.environ.get("CLAUDE_CODE_SESSION_ID")
    if not session_id:
        return {"ok": False, "reason": "no session id (CLAUDE_CODE_SESSION_ID unset, pass --session)"}
    undo, locked = [], False  # closures for what THIS call added, run in reverse

    def fail(reason, **extra):
        if locked:
            if not _undo_start(slug, session_id, undo):
                reason += " (not fully undone, the task may stay locked: crew_lock.json cannot be read or written)"
        elif undo:  # only the task file fetched here: whoever took the task uses it
            with LocksMutex():
                locks = load_locks()
            if not locks.get("unreadable") and slug not in _slug_session_map(locks):
                undo.pop()()
        return {"ok": False, "reason": reason, **extra}

    resume = (DIRS["CURRENT_TASKS"] / slug).is_file()
    claims_on = claims_enabled()
    todo = DIRS["TODO"] / slug
    if not resume and not todo.is_file():
        if claims_on:
            m = claims_materialize(slug)  # local-first, fetches only when the entry is missing
            if not m.get("ok"):
                return {"ok": False, "reason": m.get("reason", "materialize failed")}
            undo.append(lambda: todo.unlink(missing_ok=True))
        if not todo.is_file():
            return {"ok": False, "reason": f"`{slug}` is neither in CURRENT_TASKS/ nor in TODO/"}
    sections = load_sections()
    section = find_section_for(slug, sections)
    if section is None:
        return fail(f"`{slug}` is in no batch of CLAUDE_BATCH.md (classify it first)")
    if not section["zone_paths"]:
        return fail(f"batch \"{section['header']}\" has no `Zone :`")
    wt_rel, branch = _worktree_paths_for(section["header"])
    reason = _try_claim_lock(
        slug, session_id, "resume" if resume else "start", sections,
        lambda locks: (check_batch_collisions({slug}, sections, locks, session_id)
                       or _zone_collision(section, slug, locks, session_id, sections)),
        lambda locks: regen_batch_locks_md(sections, locks, active_task_slugs() | {slug}))
    if reason:
        return fail(reason)
    locked, claimed, warnings = True, False, []
    if claims_on:
        c = claims_claim(slug, session_id, _batch_key(section["header"]), sorted(section["zone_paths"]), branch)
        if c.get("ok") and c.get("offline"):
            warnings.append("remote claims not verified (offline)")
        elif c.get("ok"):
            claimed = True
            undo.append(lambda: claims_release(slug))
        else:
            return fail(c.get("reason") or "remote claim refused", claim=c)
    wt, reused, branch_new, err = _ensure_worktree(wt_rel, branch)
    if err:
        return fail(err)
    if not reused:
        undo.append(lambda: _remove_worktree(slug, wt, branch if branch_new else None))
    # moved earlier in the worktree only (tracked task): the main checkout still shows it in TODO/
    resumed = resume or (pathlib.Path(wt) / "crew" / "CURRENT_TASKS" / slug).is_file()
    if not resume:
        err = _move_task_file(slug, wt)
        if err:
            return fail(err)
    _record_events(lambda: [("resume" if resumed else "start", slug, session_id, _batch_key(section["header"]))])
    return {"ok": True, "task": slug, "action": "resume" if resume else "start",
            "batch": _batch_key(section["header"]), "worktree": wt, "worktree_reused": reused, "branch": branch,
            "claimed": claimed, "warnings": warnings, "route": _start_route(slug, session_id, wt),
            "rename_hint": None if resume else f"/rename {slug[:-3]}"}


def start_cli(argv):
    try:
        opts, pos = _opts(argv, {"session"})
    except ValueError as e:
        return {"ok": False, "error": str(e)}
    if len(pos) != 1:
        return {"ok": False, "error": "usage: start <task-slug> [--session <id>]"}
    return start_task(pos[0], opts.get("session"))


def _utf8_stdout():
    """JSON in UTF-8 whatever the console (cp1252 on Windows): the titles come from other devs."""
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")


# Read-only reports printed as JSON by `crew_hook.py <cmd>` (skills inject them at load).
JSON_REPORTS = {"count": count_batches, "status": crew_status, "new-task-state": new_task_state}


def main():
    cmd = sys.argv[1] if len(sys.argv) > 1 else None
    if cmd == "claims":
        _utf8_stdout()
        print(json.dumps(claims_cli(sys.argv[2:]), ensure_ascii=False))
        return
    if cmd in ("ignore", "collab"):
        _utf8_stdout()
        print(json.dumps((ignore_cli if cmd == "ignore" else collab_cli)(sys.argv[2:]), ensure_ascii=False))
        return
    if cmd == "close":
        _utf8_stdout()
        print(json.dumps(close_cli(sys.argv[2:]), ensure_ascii=False))
        return
    if cmd == "start":
        _utf8_stdout()
        r = start_cli(sys.argv[2:])
        print(json.dumps(r, ensure_ascii=False))
        if not r.get("ok"):
            sys.exit(1)
        return
    if cmd in JSON_REPORTS:
        _utf8_stdout()
        try:
            print(json.dumps(JSON_REPORTS[cmd](), ensure_ascii=False))
        except IgnoredUnavailable as e:
            sys.exit(str(e))
        return
    if cmd == "lint":
        _utf8_stdout()
        report = lint_crew()
        print(json.dumps(report, ensure_ascii=False))
        if report["errors"]:
            sys.exit(1)
        return
    if len(sys.argv) > 1 and sys.argv[1] == "next-task":
        _utf8_stdout()
        print(json.dumps(next_task(os.environ.get("CLAUDE_CODE_SESSION_ID")), ensure_ascii=False))
        return
    try:
        raw = sys.stdin.read()
    except Exception:
        raw = ""
    try:
        payload = json.loads(raw) if raw else {}
    except Exception:
        payload = {}
    session_id = payload.get("session_id")
    hook_event = payload.get("hook_event_name")

    if hook_event == "SessionStart":
        # Read-only digest (additionalContext); CREW_SESSION_DIGEST=off turns it off.
        # Deliberately before all the Stop/SessionEnd plumbing (purge, locks, index):
        # this path must write nothing.
        if os.environ.get("CREW_SESSION_DIGEST", "").strip().lower() == "off":
            return
        out = {"hookEventName": "SessionStart"}
        digest = session_digest(session_id)
        if digest:
            out["additionalContext"] = digest
        title = _safe(lambda: session_title(session_id, payload), None)
        if title:
            out["sessionTitle"] = title
        if len(out) > 1:
            print(json.dumps({"hookSpecificOutput": out}))
        return

    if not has_project():  # the plugin runs in every repository: nothing to guard nor to write in this one
        return

    if hook_event == "PreCompact":
        _utf8_stdout()
        precompact(session_id)
        return

    if hook_event == "PreToolUse":
        # Escape hatch: CREW_HOOK_PROFILE=minimal disables the guard (latency).
        # Stop/SessionEnd stay active (index, locks).
        if os.environ.get("CREW_HOOK_PROFILE", "").strip().lower() == "minimal":
            return
        # Preventive guard only (git mv TODO->CURRENT_TASKS): no sync of
        # index/journal/locks here, that stays the Stop hook's job.
        gate_pretooluse(payload)
        return

    rotate_graphify_snapshots()
    migrate_legacy_worktree_lock()
    if load_locks().get("unreadable"):  # nothing is recorded: the next turn finds the same changes
        sys.stderr.write(f"[crew_lock] {LOCKS_UNAVAILABLE}\n")
        return
    now_dt = datetime.datetime.now()

    state = {name: regen_index(name, d) for name, d in DIRS.items()}

    prev = {}
    if SNAP.exists():
        try:
            prev = json.loads(SNAP.read_text(encoding="utf-8"))
        except Exception:
            prev = {}

    cur_c, prev_c = set(state["CURRENT_TASKS"]), set(prev.get("CURRENT_TASKS", []))
    cur_t, prev_t = set(state["TODO"]), set(prev.get("TODO", []))
    cur_p, prev_p = set(state["PAUSED"]), set(prev.get("PAUSED", []))
    started = cur_c - prev_c
    # NB: `resumed` is a subset of `started`, never subtracted from
    # `started` — otherwise `check_batch_collisions(started, ...)` below
    # would skip the batch anti-collision check for a task
    # resuming right after a pause (see code review).
    resumed = started & prev_p  # back from PAUSED, not a real first pick-up
    paused_now = cur_p - prev_p
    # A task leaving CURRENT_TASKS/ for PAUSED/ is NOT finished.
    finished = prev_c - cur_c - cur_p
    added = (cur_t - prev_t) - started

    now = now_dt.date().isoformat()
    entries = []
    for f in sorted(started - resumed):
        entries.append(f"- {now} ▶️ **started**: `{f}`")
    for f in sorted(resumed):
        entries.append(f"- {now} ▶️ **resumed (post-pause)**: `{f}`")
    for f in sorted(paused_now):
        entries.append(f"- {now} ⏸️ **paused**: `{f}`")
    for f in sorted(finished):
        entries.append(f"- {now} ✅ **finished**: `{f}`")
    for f in sorted(added):
        entries.append(f"- {now} ➕ **added to backlog**: `{f}`")

    if finished:  # non-blocking reminder logged in the changelog
        entries.append(f"  ↳ ⚠️ check: entry in `{history_file().name}` + checklist `crew/TESTS/<chantier>.md` "
                       "for " + ", ".join(sorted(finished)))

    completed_tests = process_completed_tests()
    for f in sorted(completed_tests):
        entries.append(f"- {now} 🧪 **tests validated**: `{f}` (moved to `TESTS_DONE/`)")
        # Force regeneration of the IA index since a file was moved
        state["TESTS/IA"] = regen_index("TESTS/IA", DIRS["TESTS/IA"])

    rotated_historique = rotate_historique(now_dt)
    for slug in rotated_historique:
        entries.append(f"- {now} 🗄️ **history archived**: `{slug}` → `{history_archive_file().name}` "
                       f"(> {HISTORIQUE_ROTATE_MONTHS} months)")

    closed_slugs = finalize_closure(finished)

    pruned_headers = []
    if BATCH_FILE.exists():
        batch_text = BATCH_FILE.read_text(encoding="utf-8")
        pruned_text, pruned_headers = prune_closed_batches(batch_text)
        if pruned_headers:
            BATCH_FILE.write_text(pruned_text, encoding="utf-8")
            for h in pruned_headers:
                entries.append(f"- {now} 🧹 **closed batch removed from CLAUDE_BATCH.md**: `{h}` "
                               f"(history already in {history_file().name})")

    # Live locks per batch (multi-Claude anti-collision). Only the
    # read-modify-write section of crew_lock.json (load -> mutate -> save) is
    # protected by the file mutex (LocksMutex), to prevent a concurrent
    # write (two sessions finishing their turn in the same second)
    # from silently overwriting another, without holding the mutex longer
    # than necessary (check_zone_overlaps is pure computation, not part of the
    # critical section — it runs after release, on the already up-to-date `locks`).
    sections = load_sections()
    active = active_task_slugs()
    collision_reason = None

    with LocksMutex():
        locks = load_locks()
        held = json.loads(json.dumps(locks["sessions"]))  # as they were before the purges below
        for sid in purge_stale_locks(locks, now_dt):
            entries.append(f"- {now} ⚠️ **expired lock (>6h) purged (session `{sid}`)**")
        closed_elsewhere = purge_closed_task_locks(locks)
        for slug in closed_elsewhere:
            entries.append(f"- {now} 🧹 **lock of a task closed outside the main checkout purged**: `{slug}`")

        # Finished task: leaves the `tasks` of ALL the sessions that held it
        # (normally just one). If a session ends up with no task at all,
        # its whole entry (batch/worktree/branch) is purged immediately —
        # no implicit chaining onto another task of the same batch (that
        # caused stale batch/worktree assignments when the session
        # later restarted on a different batch, see bug reported by
        # other sessions). Restarting a task re-registers a fresh entry
        # via _register_task_lock.
        if finished:
            sessions = locks.get("sessions", {})
            for sid, info in list(sessions.items()):
                info["tasks"] = [t for t in info.get("tasks", []) if t not in finished]
                if not info["tasks"]:
                    del sessions[sid]

        paused = set(paused_now) if prev else set()
        opened = []
        if hook_event == "SessionEnd":
            if session_id:
                left = locks.get("sessions", {}).pop(session_id, None) or {}
                paused |= set(left.get("tasks") or [])
        else:
            # `started_for_collision` is the subset of `started` that THIS
            # session really owns (or that nobody owns yet) —
            # computed once and shared by ALL the consumers that
            # attribute an action to `session_id` (registration loop +
            # check_batch_collisions just below). Needed because `SNAP`
            # (.task_state.json) is a SINGLE file shared by all the sessions
            # of the same checkout (no dedicated worktree): the first
            # Stop turn of a session B with `prev` still empty sees EVERY
            # task already in CURRENT_TASKS/ as "started", including
            # a task already locked by a different session A.
            # Without this upstream filtering, B would wrongly claim it at registration
            # time AND trigger a false batch collision
            # if a neighbour of that task is locked by a 3rd
            # session (reported bug: false "multi-session collisions"
            # that were actually this silent mis-attribution).
            started_for_collision = started
            if session_id:
                slug_sessions = _slug_session_map(locks)
                started_for_collision = {
                    f for f in started
                    if not slug_sessions.get(f) or slug_sessions.get(f) == session_id
                }
                for f in started - started_for_collision:
                    sys.stderr.write(
                        f"[crew_lock] `{f}` detected as started by session "
                        f"`{session_id}` but already locked by `{slug_sessions[f]}` — "
                        "lock NOT stolen, existing owner kept.\n"
                    )
                # Fallback kept deliberately (not redundant): covers the
                # `git mv` done directly in the main checkout WITHOUT going
                # through gate_pretooluse (e.g. PreToolUse hook disabled/
                # bypassed, or mutex not acquired in best-effort). For the normal
                # worktree flow, `_claim_git_mv_lock` has already registered the
                # lock upstream — `_register_task_lock` is idempotent (slug
                # not duplicated, batch/worktree/branch already set not overwritten),
                # so this replay only refreshes `since`.
                for f in started_for_collision:
                    _register_task_lock(f, session_id, locks, now_dt, sections)
                # A task already held was recorded when its lock was taken, unless paused since; without `prev`, every
                # task looks started.
                opened = [f for f in started_for_collision
                          if prev and (f in resumed or slug_sessions.get(f) != session_id)]
                # Also refreshes the lock already held by THIS session if it
                # still has active tasks (Case A resume via _claim_resume_lock,
                # or simply a long session): without this, purge_stale_locks
                # would end up releasing the lock of a session still at work.
                info = locks.get("sessions", {}).get(session_id)
                if info and any(f in cur_c for f in info.get("tasks", [])):
                    info["since"] = now_dt.isoformat()
            collision_reason = check_batch_collisions(started_for_collision, sections, locks, session_id)

        if not save_locks(locks):  # as above: without the snapshot, the next turn finds the same changes
            sys.stderr.write(f"[crew_lock] {LOCKS_UNAVAILABLE}\n")
            return
        regen_batch_locks_md(sections, locks, active)

    def turn_events():
        wt_paused, wt_closed = _ended_in_worktree(held.get(session_id) or {})
        still_open = (paused | set(wt_paused)) - set(wt_closed) | (finished & cur_t)  # cur_t: back to the backlog
        ended = {**dict.fromkeys(closed_elsewhere),
                 **dict.fromkeys(sorted({*finished, *wt_closed, *still_open}), session_id)}
        return _ending_events(held, ended, still_open, closed_slugs) + [
            ("resume" if f in resumed else "start", f, session_id, _batch_of(f, sections)) for f in sorted(opened)]
    _record_events(turn_events)

    zone_warnings, zone_blocking = check_zone_overlaps(
        sections, in_progress_task_slugs(locks, now_dt), locks, session_id=session_id)

    # Throttling of non-blocking warnings (see _throttle_warnings): mutates
    # locks["warned"], hence saved again behind the mutex like any other
    # mutation of crew_lock.json. Best-effort if two sessions finish their
    # turn in the same second (worst case: a line re-emitted once too many,
    # not a lock inconsistency) — no need to hold the mutex any
    # longer for that.
    due_batch_warnings = _throttle_warnings("batch", check_batches(), locks, now_dt)
    due_zone_warnings = _throttle_warnings("zone", zone_warnings, locks, now_dt)
    due_claims_warnings = _throttle_warnings("claims", _safe(check_claims_optin, []), locks, now_dt)
    # Context alert: step per session in locks["warned"]["context"]
    # (persisted with the rest of `warned` below, no new file).
    # Without session_id: no memory (key shared between sessions otherwise).
    # SessionEnd: no alert, the session's entry is purged.
    ctx_state = locks.setdefault("warned", {}).setdefault("context", {})
    ctx_key = str(session_id)
    if hook_event == "SessionEnd":
        ctx_state.pop(ctx_key, None)
        context_warnings = []
    else:
        context_warnings = check_context_budget(payload, ctx_state if session_id else None)
    with LocksMutex():
        # Reload: only `warned` is to be persisted here. Re-saving the `locks` object
        # loaded above would overwrite a session registered in the meantime (and
        # wrongly disarm the .gate_armed marker).
        fresh = load_locks()
        fresh_ctx = (fresh.get("warned") or {}).get("context") or {}
        fresh["warned"] = locks.get("warned", {})
        # `context`: only carry over THIS session's entry (those of
        # concurrent sessions, re-read under mutex, are kept).
        merged_ctx = dict(fresh_ctx)
        if session_id:
            if ctx_key in ctx_state:
                merged_ctx[ctx_key] = ctx_state[ctx_key]
            else:
                merged_ctx.pop(ctx_key, None)
        fresh["warned"]["context"] = merged_ctx
        save_locks(fresh)

    if entries and prev:  # do not log the first reference snapshot
        head = ""
        if not changelog_file().exists():
            head = ("# Task changelog\n\n"
                    "> Fed automatically by the Stop hook (`crew/crew_hook.py`).\n\n")
        with changelog_file().open("a", encoding="utf-8") as fh:
            fh.write(head + "\n".join(entries) + "\n")

    auto_commit_closure(finished, now_dt, closed_slugs)

    SNAP.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")

    # Batching: non-blocking warnings (stderr) — does not interfere with the
    # decision JSON emitted on stdout. Throttled (see _throttle_warnings) so as
    # not to re-print the same line every turn as long as nothing has changed.
    # The context alert (context_warnings) goes instead into the stdout JSON under
    # "systemMessage" (50k step per session, see check_context_budget).
    for w in due_batch_warnings:
        sys.stderr.write(w + "\n")
    for w in due_zone_warnings:
        sys.stderr.write(w + "\n")
    for w in due_claims_warnings:
        sys.stderr.write(w + "\n")

    # Blocking invariants (combined into a single decision if several fire)
    reasons = []

    t_stems, c_stems, p_stems = ({f[:-3] for f in s} for s in (cur_t, cur_c, cur_p))

    dup = t_stems & c_stems
    if dup:
        reasons.append("Lifecycle inconsistency: task(s) present in both "
                        "crew/TODO/ and crew/CURRENT_TASKS/: " + ", ".join(sorted(dup)) +
                        ". Remove them from crew/TODO/ (a started task does not stay in the backlog).")

    dup_p = p_stems & (t_stems | c_stems)
    if dup_p:
        reasons.append("Lifecycle inconsistency: task(s) present in both "
                        "crew/PAUSED/ and crew/TODO/ or crew/CURRENT_TASKS/: " + ", ".join(sorted(dup_p)) +
                        ". A task is never in two folders at once.")

    if collision_reason:
        reasons.append(collision_reason)

    if zone_blocking:
        reasons.append("Live zone lock — overlap between active batches locked by "
                        "different sessions: " + " ; ".join(zone_blocking) +
                        " Wait for the other session to finish before continuing.")

    out = {}
    if reasons:
        out["decision"] = "block"
        out["reason"] = "\n\n".join(reasons)
    if context_warnings:
        out["systemMessage"] = "\n".join(context_warnings)
    if out:
        print(json.dumps(out))


if __name__ == "__main__":
    try:
        main()
    except Exception:
        pass
    if threading.active_count() > 1:  # left by `_within`: Python would wait for the threads of its pools
        _safe(sys.stdout.flush, None)
        os._exit(0)
