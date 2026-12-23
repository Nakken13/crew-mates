# -*- coding: utf-8 -*-
"""Compact checkpoint of a task, for the session that takes it over (docs/v2/V2_TARGET_ARCHITECTURE.md, § 1).

`<main checkout>/crew/.local/checkpoints/<task>.json` holds the last 3, newest first. Each has an
automatic part (task, checkout, changed files with their blob ids, evidence) and `notes`, the few
lines only the model can give. File contents and transcripts are never copied: a checkpoint lists
files, it does not back them up.
Command: `checkpoint save <task> [--notes <file|->] | show <task> | prune`.
"""
import argparse
import concurrent.futures
import contextlib
import datetime
import hashlib
import json
import os
import pathlib
import re
import sqlite3
import sys
import time

import crewlib
from crewlib import gitstate, store

KEPT = 3
CLOSED_DAYS = 14
SHOW_CHARS = 2500
ITEM_CHARS = 300
NOTE_ITEMS = 10
MAX_ITEMS = 50  # per automatic list
MAX_FILES = 200  # above, only the first ones are shown
FIRST_FILES = 20
UNREADABLE = "unreadable"  # instead of a blob id: submodule, modified symlink, file Git cannot hash
SHOWN_ITEM = 160
WAIT_SEC = 5.0
NOTE_KEYS = ("decisions", "constraints", "failed_approaches", "next_action", "open_questions")
NOT_BACKED_UP = "files are listed, not backed up: commit what must survive"

TASK_DIRS = ("CURRENT_TASKS", "PAUSED", "TODO", "PROBLEMS")
# Never listed, by name (common rule 7), and what the crew commands rewrite by themselves.
_SENSITIVE_RE = re.compile(r"(^|/)\.env[^/]*$|\.(pem|key)$|[^/]*(secret|credential)[^/]*$", re.IGNORECASE)
_BOOKKEEPING_RE = re.compile(
    r"^crew/(CLAUDE_BATCH\.md$|\.local/|(CURRENT_TASKS|PAUSED|TODO|PROBLEMS|ICEBOX|TESTS)/"
    r"|CLAUDE_CONTEXT/(\.|crew_|BATCH_LOCKS|HISTOR|TASK_CHANGELOG|CHANGELOG_TACHES|TESTS_DONE/))")
_ACTION_RE = re.compile(r"^\s*[-*] \[([ xX])\]\s+(.+)$")
_COMMIT_RE = re.compile(r"[0-9a-f]{40}([0-9a-f]{24})?")
_FENCE_RE = re.compile(r"^\s*(```|~~~)")
_SECRETS = [(name, re.compile(pattern)) for name, pattern in (
    ("private-key", r"-----BEGIN [A-Z ]*PRIVATE KEY"),
    ("aws-key", r"\b(AKIA|ASIA)[A-Z0-9]{16}\b"),
    ("github-token", r"\b(gh[pousr]_[A-Za-z0-9]{30,}|github_pat_\w{30,})"),
    ("api-key", r"\b[sr]k[-_](?=[\w-]*\d)[\w-]{20,}"),
    ("slack-token", r"\bxox[a-z]-[\w-]{10,}"),
    ("google-key", r"\bAIza[\w-]{35}"),
    ("jwt", r"\beyJ[\w-]{8,}\.eyJ[\w-]{8,}\."),
    ("url-credentials", r"://[^\s/:@]*:[^\s/@]+@"),
    ("gitlab-token", r"\bglpat-[\w-]{16,}"),
    ("npm-token", r"\bnpm_[A-Za-z0-9]{30,}"),
    ("bearer-token", r"(?i)\bbearer\s+(?=\S*\d)[\w.~+/-]{16,}"),
)]
_ASSIGNED_RE = re.compile(
    r"(?i)(?P<word>password|passwd|pwd|secret|token|(?:api|private|access)[_-]?key)(?:[_-]?(?:key|id|value))?\d{0,3}[\"']?"
    r"\s*(?P<sign>=|:(?!:))\s*[\"']?(?P<value>[^\s\"',;)]+)")
# Values that are code, a path or a placeholder: `settings.API_KEY`, `f(x`, `src/auth2.py`, `$VAR`, `<your-key>`.
_NAME = r"[A-Za-z]*\d{0,3}(?:_[A-Za-z]*\d{0,3})*"  # digits only at the end of a word, unlike a random token
_NOT_A_VALUE_RE = re.compile(rf"{_NAME}(?:\.{_NAME})+|{_NAME}(?:\.{_NAME})*[(\[].*|[\w.\\/-]*[\\/][\w.-]*\.\w{{1,5}}|\$\{{?[A-Z_][A-Z0-9_]*\}}?|<.*")


class _Refused(ValueError):
    """Invalid input, told to the caller."""

    def __init__(self, message, **details):
        super().__init__(message)
        self.details = details


def _is_assigned_secret(match):
    word, sign, value = match.group("word", "sign", "value")
    if value.lower().endswith(word.lower()) or _NOT_A_VALUE_RE.fullmatch(value):  # `password=db_password`
        return False
    if len(value) >= 8 and re.search(r"\d", value) and re.search(r"[A-Za-z]", value):
        return True
    return sign == "=" and word.lower() in ("password", "passwd", "pwd") and len(value) >= 6


def secret_in(text):
    """Name of the first secret pattern found in `text`, None if none."""
    for name, pattern in _SECRETS:
        if pattern.search(text):
            return name
    return "assigned-secret" if any(map(_is_assigned_secret, _ASSIGNED_RE.finditer(text))) else None


# --- automatic part ---------------------------------------------------------

def _clean(text):
    """One line of a crew file, bounded, without anything that looks like a secret."""
    text = " ".join(text.split())[:2 * ITEM_CHARS]
    secret = secret_in(text)
    if secret:
        return f"(hidden: looks like a secret, {secret})"
    return text if len(text) <= ITEM_CHARS else text[:ITEM_CHARS - 1] + "…"


def _task_file(slug, roots):
    """The task's file in the first of these checkouts that has it, None if closed or unknown."""
    paths = (root / "crew" / folder / f"{slug}.md" for root in roots for folder in TASK_DIRS)
    return next((p for p in paths if p.is_file()), None)


def _task_part(text):
    """What the task file says, code blocks left out."""
    part = {"title": None, "done": [], "remaining": [], "test": None, "evidence": []}
    fenced, section = False, ""
    for line in text.splitlines():
        if _FENCE_RE.match(line):
            fenced = not fenced
        elif fenced:
            continue
        elif line.startswith("#"):
            section = line.lstrip("#").strip().lower()
            if part["title"] is None and line.startswith("# "):
                part["title"] = _clean(line[2:])
        elif action := _ACTION_RE.match(line):
            part["remaining" if action[1] == " " else "done"].append(_clean(action[2]))
        elif section == "evidence" and line.startswith("- "):
            part["evidence"].append(_clean(line[2:]))
        elif line.startswith("Verification:") and line[13:].strip():
            part["test"] = {"command": _clean(line[13:].strip().strip("`")), "status": None}
    if part["test"]:  # the last evidence line that quotes the command
        for line in part["evidence"]:
            status = re.match(r"[^:]+:\s*([A-Z][A-Z ]+[A-Z])\b", line)
            if status and part["test"]["command"] in line:
                part["test"]["status"] = status[1]
    for key in ("done", "remaining", "evidence"):
        part[key] = part[key][:MAX_ITEMS]
    return part


def _knowledge_ids(slug, roots):
    """Ids of the knowledge entries whose front matter names this task."""
    ids = set()
    for folder in {root / "crew" / "KNOWLEDGE" for root in roots}:
        for path in folder.glob("*.md"):
            with contextlib.suppress(OSError):
                head = re.match(r"---\s*\n(.*?)\n---", path.read_text(encoding="utf-8-sig", errors="replace"), re.DOTALL)
                task = head and re.search(r"^task:\s*(.+)$", head[1], re.MULTILINE)
                if task and task[1].strip(" `\"'").removesuffix(".md") == slug:
                    ids.add(path.stem)
    return sorted(ids)[:MAX_ITEMS]


def _roots():
    return list(dict.fromkeys(pathlib.Path(r).resolve() for r in (crewlib.project_root(), crewlib.main_root())))


def _worktrees():
    """[(tasks, existing worktree)] of the running sessions, from the locks."""
    main = pathlib.Path(crewlib.main_root()).resolve()
    found = [(s.get("tasks") or [], _own_checkout(main / s["worktree"]))
             for s in crewlib._hook().load_locks()["sessions"].values() if isinstance(s.get("worktree"), str)]
    return [(tasks, path) for tasks, path in found if path and path.is_dir()]


def _checkout(slug):
    """Checkout where the task is worked on: the worktree of its batch, wherever this session was
    started, else the current project."""
    return next((path for tasks, path in _worktrees() if f"{slug}.md" in tasks), _roots()[0])


def _kind(path):
    """`listed`, `sensitive` (never named), or None for the files of the crew commands."""
    return None if _BOOKKEEPING_RE.match(path) else "sensitive" if _SENSITIVE_RE.search(path) else "listed"


def _read_checkout(root):
    """(snapshot, blob ids or None) of a checkout, read at the same time: Git is slow to start on Windows."""
    with concurrent.futures.ThreadPoolExecutor(1) as pool:
        state = pool.submit(gitstate.snapshot, root)
        blobs = gitstate.blobs(root)
        return state.result(), blobs if state.result()["ok"] else None


def _sensitive_digest(blobs):
    """One digest for all the files that must not be named, committed or not."""
    files = {p: b for p, b in blobs.items() if _kind(p) == "sensitive"}
    return hashlib.sha256(json.dumps(files, sort_keys=True).encode("ascii")).hexdigest()


def _blob(root, blobs, path):
    """Blob id of a file, None if it does not exist, UNREADABLE if Git gives none."""
    return blobs.get(path) or (UNREADABLE if os.path.lexists(root / path) else None)


def _git_part(root):
    state, blobs = _read_checkout(root)
    part = {"worktree": str(root), "branch": state.get("branch"), "head": state.get("head"), "files": None, "file_count": None}
    if blobs is None:
        return {**part, "git_error": state.get("reason") or "git could not list the files"}
    files = {p: _blob(root, blobs, p) for p in state["dirty"] if _kind(p) == "listed"}
    return {**part, "files": files, "file_count": len(files), "sensitive": _sensitive_digest(blobs)}


# --- notes ------------------------------------------------------------------

def read_object(source, keys, what):
    """JSON object given by the model in a file, or stdin for `-`, with no other key than `keys`.
    Raises `_Refused`, with a message that never quotes the content."""
    try:
        data = sys.stdin.buffer.read() if source == "-" else pathlib.Path(source).read_bytes()
        given = json.loads(data.decode("utf-8-sig"))
    except (OSError, ValueError, RecursionError) as exc:
        raise _Refused(f"{what} unreadable: {type(exc).__name__}") from None
    if not isinstance(given, dict):
        raise _Refused(f"{what} must be a JSON object")
    unknown = sorted(set(given) - set(keys))
    if unknown:
        name = "(hidden)" if secret_in(unknown[0]) else unknown[0][:40]
        raise _Refused(f"unknown key in {what}: {name} (known: {', '.join(keys)})")
    return given


def _read_notes(source):
    """{key: [items]} of the notes. Raises `_Refused`."""
    notes, clean = read_object(source, NOTE_KEYS, "notes"), {}
    for key, value in notes.items():
        items = [value] if isinstance(value, str) else value
        if not isinstance(items, list) or not all(isinstance(i, str) for i in items):
            raise _Refused(f"`{key}` must be a text or a list of texts")
        if len(items) > NOTE_ITEMS or any(len(i) > ITEM_CHARS for i in items):
            raise _Refused(f"`{key}`: at most {NOTE_ITEMS} items of {ITEM_CHARS} characters")
        for item in items:
            if secret := secret_in(item):
                raise _Refused(f"`{key}` looks like it contains a secret ({secret}): notes refused")
        clean[key] = [i.strip() for i in items if i.strip()]
    return clean


# --- storage ----------------------------------------------------------------

def _folder():
    return store.local_dir() / "checkpoints"


def _is_inside(name):
    """A plain relative path: joined to a checkout, it stays there."""
    path = pathlib.PurePath(name)
    return not path.drive and not path.root and ".." not in path.parts


def _load(slug):
    """Saved checkpoints, newest first. Raises OSError, or `_Refused` when the file is damaged."""
    try:
        data = json.loads((_folder() / f"{slug}.json").read_bytes().decode("utf-8"))
        entries = data["checkpoints"]
        if all(isinstance(e["notes"], dict) and isinstance(e["at"], (int, float)) and isinstance(e["worktree"], str)
               and (e.get("head") is None or _COMMIT_RE.fullmatch(e["head"]))
               and all(map(_is_inside, e.get("files") or {})) for e in entries):
            return entries
    except FileNotFoundError:
        return []
    except (ValueError, KeyError, TypeError, RecursionError):
        pass
    raise _Refused(f"checkpoint of {slug} unreadable")


def replace_file(path, data):
    """Atomic write of `data` (bytes)."""
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        tmp.write_bytes(data)
        store._retry(lambda: os.replace(tmp, path), store.IN_USE_WAIT_SEC)
    finally:
        with contextlib.suppress(OSError):
            tmp.unlink(missing_ok=True)


def _write(slug, entries):
    path = _folder() / f"{slug}.json"
    replace_file(path, json.dumps({"version": 1, "checkpoints": entries}, indent=1).encode("utf-8"))
    return path


def _prepare_folder():
    local = store.local_dir()
    local.mkdir(exist_ok=True)  # no `parents`: never create a phantom crew/
    ignore = local / ".gitignore"
    if not ignore.exists() or not ignore.stat().st_size:
        ignore.write_text("*\n", encoding="utf-8")
    _folder().mkdir(exist_ok=True)


def save(slug, notes_source=None):
    """Write a checkpoint. A missing task file or refused notes are reported (`ok: False`) but do
    not prevent the rest from being saved (`saved: True`)."""
    errors, notes = [], {}
    root = _checkout(slug)
    roots = list(dict.fromkeys([root, *_roots()]))
    if notes_source is not None:
        try:
            notes = _read_notes(notes_source)
        except _Refused as exc:
            errors.append(str(exc))
    text, path = "", _task_file(slug, roots)
    if path is None:
        errors.append(f"task file not found: {slug}.md")
    else:
        try:
            text = path.read_text(encoding="utf-8-sig", errors="replace")
        except OSError as exc:
            errors.append(f"task file unreadable: {exc}")
    entry = {"at": time.time(), "task": slug, **_task_part(text), **_git_part(root),
             "knowledge": _knowledge_ids(slug, roots)}
    out = {"ok": not errors, "saved": True, "task": slug}
    try:
        _prepare_folder()
        with store._setup_lock(_folder(), WAIT_SEC):  # two sessions: neither loses the other's notes
            try:
                previous = _load(slug)
            except _Refused as exc:
                previous, out["warning"] = [], f"{exc}: replaced"
            merged = {**(previous[0]["notes"] if previous else {}), **notes}
            entry["notes"] = {k: v for k, v in merged.items() if v}
            out["path"] = str(_write(slug, [entry, *previous][:KEPT]))
    except (OSError, sqlite3.Error) as exc:
        return {"ok": False, "saved": False, "task": slug, "error": "; ".join([*errors, f"not saved: {exc}"])}
    out.update(files=entry["file_count"], note=NOT_BACKED_UP)
    if errors:
        out["error"] = "; ".join(errors)
    with contextlib.suppress(Exception):  # housekeeping: the checkpoint is saved
        prune(keep=slug)
    return out


# --- freshness --------------------------------------------------------------

def _own_checkout(root):
    """The checkout of this project that `root` names, None if it is not one. Git runs programs named in a repository's configuration:
    never start it in a folder just because a file says so. `root` is compared as text: on Windows,
    looking at a network path is enough to send credentials there. Use the result, not `root`: `link/..` is another folder as text."""
    roots = _roots()
    top = next((p for p in (roots[-1], *roots[-1].parents) if (p / ".git").exists()), roots[-1])
    known = set(roots)
    for link in (top / ".git" / "worktrees").glob("*/gitdir"):
        with contextlib.suppress(OSError, ValueError):
            worktree = (link.parent / link.read_text(encoding="utf-8").strip()).resolve().parent
            known |= {worktree, worktree / roots[-1].relative_to(top)}
    return {os.path.normcase(path): path for path in known}.get(os.path.normcase(os.path.abspath(root)))


def _committed_since(root, head):
    """{path: blob id at `head`, None if absent} of the files that differ between it and HEAD, None
    when that commit is gone."""
    raw = gitstate._out(root, "diff", "--raw", "--no-abbrev", "--no-renames", "--no-ext-diff", "--relative", "-z", head, "HEAD", "--")
    if raw is None:
        return None
    fields = os.fsdecode(raw).split("\0")
    olds = (meta.split()[2] for meta in fields[:-1:2])
    return {path: old if old.strip("0") else None for old, path in zip(olds, fields[1::2])}


def _committed(root):
    """{path: blob id} of the files of HEAD."""
    entries = os.fsdecode(gitstate._out(root, "ls-tree", "-r", "-z", "HEAD") or b"").split("\0")
    return {path: meta.split()[2] for meta, path in (e.split("\t", 1) for e in entries if e)}


def freshness(entry):
    """{freshness, reason?, changed?}: is the code still what this checkpoint describes?"""
    if entry.get("files") is None:
        return {"freshness": "unknown", "reason": entry.get("git_error") or "no Git state saved"}
    root = _own_checkout(entry["worktree"])
    if root is None:  # removed, or never was one
        return {"freshness": "worktree missing", "reason": f"{entry['worktree']} is not a checkout of this project (any more)"}
    if not root.is_dir():
        return {"freshness": "worktree missing", "reason": f"{root} no longer exists"}
    state, blobs = _read_checkout(root)
    if blobs is None:
        return {"freshness": "unknown", "reason": state.get("reason") or f"Git cannot read {root}"}
    if state["branch"] != entry["branch"]:
        return {"freshness": "branch mismatch",
                "reason": f"saved on {entry['branch'] or 'a detached HEAD'}, now on {state['branch'] or 'a detached HEAD'}"}
    head, reasons = entry["head"], []
    # What each file was when saved: listed, else as in the commit of that time.
    before = {}
    if head is None:
        before = dict.fromkeys(blobs)
    elif head != state["head"]:
        before = _committed_since(root, head)
        if before is None:
            before = {}
            reasons.append(f"commit {head[:7]} no longer exists here")
    before.update(entry["files"])
    others = [p for p in state["dirty"] if p not in before]
    if others:  # Git also lists files whose content is the same (line endings, staged then restored)
        committed = _committed(root)
        before.update((p, committed.get(p)) for p in others)
    before = {p: blob for p, blob in before.items() if _kind(p) == "listed"}
    now = {p: _blob(root, blobs, p) for p in before}
    changed = sorted(p for p in before if now[p] != before[p])
    if changed:
        reasons.append("files changed since")
    if entry.get("sensitive") != _sensitive_digest(blobs):
        reasons.append("files with sensitive names changed (not named)")
    if reasons:
        return {"freshness": "stale", "changed": changed, "reason": "; ".join(reasons)}
    unchecked = [p for p in before if now[p] == UNREADABLE]
    return {"freshness": "fresh", **({"reason": "not checked: " + ", ".join(unchecked)} if unchecked else {})}


# --- output -----------------------------------------------------------------

def _length(value):
    """Characters of `value` once printed by crew_tools.py."""
    return len(json.dumps(value, ensure_ascii=False).encode("utf-8", "backslashreplace").decode("utf-8"))


def _short(text, limit):
    """`text`, cut so that it prints in `limit` characters."""
    if text is None or _length(text) <= limit:
        return text
    while _length(text) > limit - 1:
        text = text[:-max(1, (_length(text) - limit) // 6)]
    return text + "…"


def _age(seconds):
    minutes = max(0, int(seconds // 60))
    return f"{minutes} min" if minutes < 120 else f"{minutes // 60} h" if minutes < 2880 else f"{minutes // 1440} d"


def show(slug):
    """The last checkpoint, freshness first, in at most SHOW_CHARS characters of JSON. Lists are
    filled in turn, one item each, so that a long one does not hide the others."""
    try:
        entries = _load(slug)
    except (OSError, _Refused) as exc:
        return {"ok": False, "task": slug, "error": _short(str(exc), 600)}
    if not entries:
        return {"ok": True, "freshness": "none", "task": slug, "reason": "no checkpoint saved"}
    entry = entries[0]
    fresh = freshness(entry)
    changed = fresh.get("changed") or []
    out = {"ok": True, "freshness": fresh["freshness"]}
    if fresh.get("reason"):
        out["reason"] = _short(fresh["reason"], 250)
    if changed:
        out["changed_count"] = len(changed)
    out.update(task=_short(slug, 120), title=_short(entry.get("title"), 120), age=_age(time.time() - entry["at"]),
               branch=_short(entry.get("branch"), 120), head=(entry.get("head") or "")[:10] or None,
               worktree=_short(entry["worktree"], 250), file_count=entry.get("file_count"), note=NOT_BACKED_UP)
    if entry.get("test"):
        out["test"] = {"command": _short(entry["test"]["command"], 160), "status": entry["test"]["status"] or "unknown"}
    notes, files = entry["notes"], list(entry.get("files") or ())
    if len(files) > MAX_FILES:
        files = files[:FIRST_FILES]
    lists = {"changed": changed, "next_action": notes.get("next_action"), "remaining": entry.get("remaining"),
             "failed_approaches": notes.get("failed_approaches"), "constraints": notes.get("constraints"),
             "decisions": notes.get("decisions"), "open_questions": notes.get("open_questions"),
             "evidence": entry.get("evidence"), "files": files,
             "knowledge": entry.get("knowledge"), "done": entry.get("done")}
    lists = {key: items for key, items in lists.items() if items}
    # Room for `omitted`, as if every list were cut.
    used = _length(out) + _length({"omitted": {k: len(v) for k, v in lists.items()}})
    shown, full = {}, set()
    for rank in range(max(map(len, lists.values()), default=0)):
        for key, items in lists.items():
            if key in full or rank >= len(items):
                continue
            item = items[rank] if key in ("changed", "files") else _short(items[rank], SHOWN_ITEM)  # a cut path is misleading
            cost = _length(item) + 2 + (0 if key in shown else len(key) + 8)
            if used + cost > SHOW_CHARS:
                full.add(key)
                continue
            shown.setdefault(key, []).append(item)
            used += cost
    out.update((key, shown[key]) for key in lists if key in shown)
    omitted = {key: len(items) - len(shown.get(key, ())) for key, items in lists.items() if len(items) > len(shown.get(key, ()))}
    if omitted:
        out["omitted"] = omitted
    return out


# --- retention --------------------------------------------------------------

def _closing_dates():
    """{task: date of its last history entry}."""
    hook, dates = crewlib._hook(), {}
    for path in (hook.history_file(), hook.history_archive_file()):
        text = hook._HISTORIQUE_COMMENT_RE.sub("", hook._read_task(path))
        for header in hook._HISTORIQUE_HEADER_RE.finditer(text):
            entry = hook._HISTORIQUE_DATE_RE.match(header["rest"].strip())
            with contextlib.suppress(ValueError):
                if entry:
                    slug = entry["title"].split()[0].strip("`*").removesuffix(".md")
                    dates[slug] = max(dates.get(slug, datetime.date.min), datetime.date.fromisoformat(entry["date"]))
    return dates


def prune(keep=None):
    """Delete the checkpoints of the tasks closed more than CLOSED_DAYS ago, except `keep`."""
    old, deleted = [], []
    for path, info in store._files(_folder()):
        age = (time.time() - info.st_mtime) / store.DAY_SEC
        if path.suffix == ".tmp" and age > 1:  # left by a killed process
            with contextlib.suppress(OSError):
                path.unlink()
        elif path.suffix == ".json" and path.stem != keep and age > CLOSED_DAYS:
            old.append(path)
    if not old:  # nearly always: the history is not read
        return {"ok": True, "deleted": deleted}
    dates, roots = _closing_dates(), [*_roots(), *(path for _, path in _worktrees())]
    limit = datetime.date.today() - datetime.timedelta(days=CLOSED_DAYS)
    for path in old:
        if dates.get(path.stem, limit) < limit and not _task_file(path.stem, roots):
            with contextlib.suppress(OSError):  # open elsewhere on Windows: next time
                path.unlink()
                deleted.append(path.stem)
    return {"ok": True, "deleted": sorted(deleted)}


def cli(argv):
    parser = argparse.ArgumentParser(prog="crew_tools.py checkpoint")
    actions = parser.add_subparsers(dest="action", required=True)
    saving = actions.add_parser("save", help=f"save the state of a task ({NOT_BACKED_UP})")
    saving.add_argument("task")
    saving.add_argument("--notes", metavar="FILE", help=f"JSON object, `-` for stdin; keys: {', '.join(NOTE_KEYS)}")
    actions.add_parser("show", help="last checkpoint of a task, freshness first").add_argument("task")
    actions.add_parser("prune", help=f"delete those of tasks closed more than {CLOSED_DAYS} days ago")
    args = parser.parse_args(argv)
    if args.action == "prune":
        return prune()
    slug = args.task.removesuffix(".md")
    if not crewlib._hook()._claims_valid_slug(f"{slug}.md"):
        return {"ok": False, "error": f"invalid task name: {args.task[:100]!r}"}
    return save(slug, args.notes) if args.action == "save" else show(slug)
