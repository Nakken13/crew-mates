# -*- coding: utf-8 -*-
"""What a session has just reached, as one signal: `/crew-auto` decides what to do from it alone.

Read-only and deterministic. The facts come from the task events (`events.py`), the crew folders, Git and
`crew_hook.py next-task`; nothing is stored. In doubt, the answer is a signal on which nobody acts.
Command: `signals next --session ID`.
"""
import argparse

import crewlib
from crewlib import events, store

SIGNALS = {
    "NO_TASK": "the session never opened a task",
    "TASK_OPEN": "a task it opened is still open: question, blocker, background work",
    "TASK_PAUSED": "its last task was paused or given up",
    "TASK_NOT_MERGED": "a task it closed is not in the main checkout",
    "QUEUE_EMPTY": "its last task is closed and nothing can be started",
    "TASK_DONE": "its last task is closed and another one can be started",
}
OPEN_FOLDERS = ("TODO", "CURRENT_TASKS", "PAUSED")
IN_PROGRESS = ("CURRENT_TASKS", "PAUSED")
REASONS_SHOWN = 3


def _signal(name, **facts):
    return {"ok": True, "signal": name, **{key: value for key, value in facts.items() if value}}


def _shown(worktree=None, folders=OPEN_FOLDERS):
    """Tasks in these folders of the main checkout, and of a worktree if there is one."""
    main = crewlib.main_root()
    roots = [main, main / worktree] if worktree else [main]
    return crewlib._hook()._task_slugs(*(root / "crew" / folder for root in roots for folder in folders))


def _closed_unrecorded(task):
    """An event may be lost (busy store): the closed task is then in the history and in no folder."""
    return f"{task}.md" not in _shown() and f"{task}.md" in crewlib._hook()._history_slugs()


def _open_unrecorded(session, recorded):
    """Tasks locked by the session, still open, that the event log missed when they were started."""
    info = crewlib._hook().load_locks()["sessions"].get(session) or {}
    shown = _shown(info.get("worktree"))
    return [t.removesuffix(".md") for t in info.get("tasks") or [] if t in shown and t.removesuffix(".md") not in recorded]


def _batch_goes_on(batch, worktree):
    """Another task of the batch is in progress or paused: its branch is merged with the last one only."""
    hook = crewlib._hook()
    slugs = next((s["slugs"] for s in hook.load_sections() if hook._batch_key(s["header"]) == batch), set())
    return bool(slugs & _shown(worktree, IN_PROGRESS))


def _not_merged(task, batch):
    """Why the work of a closed task is not in the main checkout, None if it is."""
    hook = crewlib._hook()
    if f"{task}.md" in _shown():
        return "the main checkout still shows it as open"
    if not batch:
        return None
    _, branch = hook._worktree_paths_for(batch)
    code, _, error = hook._git_run(hook.MAIN_ROOT, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}")
    if code and not error:
        return None  # no such branch: merged then deleted, or never used
    if not code:
        code, ahead, error = hook._git_run(hook.MAIN_ROOT, "rev-list", "--count", f"HEAD..refs/heads/{branch}")
    if code:
        return f"cannot tell if {branch} is merged: {error[:200]}"
    worktree = hook._worktree_for_branch(branch)
    if _batch_goes_on(batch, worktree):
        return None
    if ahead != "0":
        return f"{ahead} commit(s) of {branch} are not in the main checkout"
    if worktree and hook._git_run(worktree, "status", "--porcelain")[:2] != (0, ""):
        return f"uncommitted files in {worktree}"
    return None


def _why_nothing(choice):
    skipped = [f"{s['slug']}: {s['reason']}" for s in choice["skipped"]]
    more = len(skipped) - REASONS_SHOWN
    return "; ".join(skipped[:REASONS_SHOWN]) + (f"; {more} more" if more > 0 else "") or "TODO is empty"


def next_signal(session):
    """{ok, signal, task?, next?, reason?} for a session; {ok: false, error} if the event log cannot be read."""
    with store.open(events.tables, timeout=events.WAIT_SEC) as st:
        rows = st.read("SELECT task, event, batch FROM task_event WHERE session = ? ORDER BY id", (session,))
        if rows is None:
            return {"ok": False, "error": st.reason}
    last = {}
    for task, event, batch in rows:
        last.pop(task, None)  # the order of the dict is the order of the last events
        last[task] = event, batch
    still_open = [task for task, (event, _) in last.items() if event in events.OPENING and not _closed_unrecorded(task)]
    still_open += _open_unrecorded(session, last)
    if still_open:
        return _signal("TASK_OPEN", task=still_open[0])
    if not last:
        return _signal("NO_TASK")
    task = next(reversed(last))
    if last[task][0] == "pause":
        return _signal("TASK_PAUSED", task=task)
    for closed, (event, batch) in last.items():
        reason = event != "pause" and _not_merged(closed, batch)
        if reason:
            return _signal("TASK_NOT_MERGED", task=closed, reason=reason)
    choice = crewlib._hook().next_task(session)
    if choice["action"] == "none":
        return _signal("QUEUE_EMPTY", task=task, reason=_why_nothing(choice))
    return _signal("TASK_DONE", task=task, next=(choice.get("task") or "").removesuffix(".md"))


def _session_id(text):
    if not text.strip():
        raise argparse.ArgumentTypeError("empty session id")
    return text


def cli(argv):
    parser = argparse.ArgumentParser(prog="crew_tools.py signals")
    action = parser.add_subparsers(dest="action", required=True).add_parser("next", help="signal of a session, now")
    action.add_argument("--session", required=True, type=_session_id)
    return next_signal(parser.parse_args(argv).session)
