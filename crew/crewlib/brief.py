# -*- coding: utf-8 -*-
"""What a session needs right after a task has started, in one block (docs/v2/V2_TARGET_ARCHITECTURE.md, D6 and D12).

The last checkpoint, then at most 3 knowledge entries by reference: id, first line, state. No list of
suggested files: the measure of docs/v2/context-recall.md ended in a no-go, `context <task>` gives it by hand.
These are leads, never limits. Nothing to say: nothing printed. A part that fails is named in `skipped`.
Command: `brief <task>`.
"""
import argparse
import contextlib

import crewlib
from crewlib import checkpoint, context, knowledge

MAX_CHARS = 6000
CHECKPOINT_CHARS = 3000  # more than `checkpoint.SHOW_CHARS`: only a file changed by hand gets there
ENTRIES = 3
TITLE_WORDS = 2  # one word in common says nothing: the title has "add", "engine", "report"...
LINE_CHARS = 300
PATH_CHARS = 200
SKIPPED_CHARS = 190


@contextlib.contextmanager
def _in_checkout(root):
    """The engine as if started in this checkout: /crew-start runs in the main one, while the entries
    and the files to compare them with are those of the batch worktree."""
    hook = crewlib._hook()
    before, hook.ROOT = hook.ROOT, root
    try:
        yield
    finally:
        hook.ROOT = before


def _checkpoint(slug):
    shown = checkpoint.show(slug)
    if not shown["ok"]:
        raise ValueError(shown["error"])
    if checkpoint._length(shown) > CHECKPOINT_CHARS:
        raise ValueError("too long, the file is damaged")
    return {} if shown["freshness"] == "none" else {"checkpoint": shown}


def _title_words(path):
    """Words of the title, without the short and common ones."""
    return {word for word in knowledge._words(crewlib._hook().title_of(path)) if context._words(word)}


def _knowledge(slug):
    """Entries about a file of the task's zone, then those that share enough words with its title."""
    root = checkpoint._checkout(slug)
    path = checkpoint._task_file(slug, [root, *checkpoint._roots()])
    # Nearly always no entry: Git is not even asked whether it ignores the folder.
    if path is None or not any((r / "crew" / "KNOWLEDGE").is_dir() for r in (root, crewlib.main_root())):
        return {}
    with _in_checkout(root):
        folder = knowledge._folder()
        entries = knowledge._load(folder)[0]
        found = _matching(path, entries)
    # The folder is given: when Git ignores it, the entries are not in the worktree.
    return {"knowledge": found, "folder": str(folder), "note": knowledge.NOTE} if found else {}


def _matching(path, entries):
    hook = crewlib._hook()
    zone = [z for raw in hook._task_zone(path.name, hook._read_task(path)) for z in context._expanded(raw)]
    # Both readings of a pattern: `a/crew-*` also covers what is in the folders it matches, `a/**` any depth.
    files = {s["path"] for e in entries.values() for s in e["sources"] if s["path"] != "."
             and any(context._is_inside(s["path"], z) or hook._path_matches_zone(s["path"], z) for z in zone)}
    words = _title_words(path)
    if not files and not words:
        return []
    about_files = {name for name, e in entries.items() if any(s["path"] in files for s in e["sources"])}
    # No limit here: `find` puts any decision that shares one word before the entries about the files.
    found = [e for e in knowledge.find(sorted(files), sorted(words), len(entries))["entries"] if e["id"] in about_files
             or e["id"] in entries and len(words & knowledge._words(entries[e["id"]]["body"])) >= TITLE_WORDS]
    found.sort(key=lambda e: e["id"] not in about_files)  # stable: best first
    return [_reference(e) for e in found[:ENTRIES]]


def _reference(entry):
    out = {key: entry[key] for key in ("id", "category", "state")}
    if entry.get("changed"):
        out["changed"] = [checkpoint._short(p, PATH_CHARS) for p in entry["changed"][:ENTRIES]]
    if entry.get("conflict"):
        out["conflict"] = entry["conflict"][:ENTRIES]
    return {**out, "line": checkpoint._short(entry["data"].split("\n")[0], LINE_CHARS)}


def brief(slug):
    out, skipped = {"ok": True}, []
    for name, part in (("checkpoint", _checkpoint), ("knowledge", _knowledge)):
        try:
            out.update(part(slug))
        except Exception as exc:
            message = " ".join(f"{name}: {type(exc).__name__}: {exc}".split())
            skipped.append(checkpoint._short(message, SKIPPED_CHARS))
    if skipped:
        out["skipped"] = "; ".join(skipped)
    while "knowledge" in out and checkpoint._length(out) > MAX_CHARS:
        out["knowledge"].pop()
        if not out["knowledge"]:
            del out["knowledge"], out["folder"], out["note"]
    return out if len(out) > 1 else {"exit_code": 0}  # crew_tools.py then prints nothing


def cli(argv):
    parser = argparse.ArgumentParser(prog="crew_tools.py brief")
    parser.add_argument("task", help="task that has just started: my-task or my-task.md")
    slug = parser.parse_args(argv).task.removesuffix(".md")
    if not crewlib._hook()._claims_valid_slug(f"{slug}.md"):
        return {"ok": False, "error": f"invalid task name: {slug[:100]!r}"}
    return brief(slug)
